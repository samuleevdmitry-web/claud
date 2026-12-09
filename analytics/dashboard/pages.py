"""Страницы дашборда: что показать в каждом разделе и какие выводы сделать.

Каждая функция раздела получает соединение с базой, настройки и выбранные фильтры (сайт, месяц, аудиторию)
и возвращает контекст для своего шаблона. Сводки строит analytics.insights по тем же цифрам, что в таблицах.
"""

from __future__ import annotations

import csv
import io
import tomllib
from collections import defaultdict
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from urllib.parse import urlencode, urlsplit
from zoneinfo import ZoneInfo

import psycopg

from analytics import competitors, crm_raw, dev, seo, serp, smm, strategy, uploads
from analytics import insights as ins
from analytics.config import Settings
from analytics.dashboard import queries as q
from analytics.dashboard.guard import safe
from analytics.format import (
    MONTHS_SHORT,
    Tile,
    delta,
    fmt_dec,
    fmt_duration,
    fmt_int,
    fmt_pct,
    month_name,
    month_short,
    plural,
)
from analytics.guide import GUIDE
from analytics.keywords import load_keywords

STALE_DAYS = 5  # с какого отставания данных Вебмастера показывать предупреждение
FULL_MONTH = 0.9  # месяц, где данные есть меньше чем за 90% дней, на графиках не показывается
AUDIENCES = {"humans": "Только люди", "all": "Весь трафик"}
STREAM_NAMES = {"search": "статистика запросов", "query_analytics": "аналитика запросов",
                "pages_in_search": "страницы в поиске", "crawl": "обход роботом", "sqi": "ИКС"}
SOURCE_NAMES = {"metrika": "Метрика: сайты", "maps": "Метрика: Карты", "webmaster": "Вебмастер",
                "wordstat": "Вордстат", "rabbit": "RabbitSeo", "report": "Отчёт за месяц",
                "metrika_backfill": "Метрика: догрузка новых отчётов", "semantics": "Семантика",
                "unisender": "UniSender", "competitors": "Конкуренты", "arsenkin": "Arsenkin: выдача", "weeek": "WEEEK: задачи", "smm": "Соцсети (SMM)"}

# Вкладки раздела «Трафик»: отчёты Метрики по группам, как в её интерфейсе.
TRAFFIC_TABS = {
    "summary": ("Сводка", []),
    "sources": ("Источники", [
        ("source", "Каналы"), ("search_engine", "Поисковые системы"), ("adv_engine", "Рекламные системы"),
        ("referrer", "Сайты"), ("social", "Социальные сети"), ("recommendation", "Рекомендательные системы"),
        ("messenger", "Мессенджеры"), ("utm", "UTM-метки"), ("search_phrase", "Поисковые фразы"),
        ("direct_campaign", "Директ: кампании"), ("direct_phrase", "Директ: фразы и условия показа"),
    ]),
    "geo": ("География", [("country", "Страны"), ("region", "Регионы"), ("city", "Города")]),
    "audience": ("Аудитория", [("gender", "Пол"), ("age", "Возраст"), ("new_user", "Новые и вернувшиеся"),
                               ("visit_number", "Какой по счёту визит"), ("days_since_first", "Дней с первого визита"),
                               ("interest", "Интересы")]),
    "tech": ("Технологии", [("device", "Устройства"), ("os", "Операционные системы"), ("browser", "Браузеры"),
                            ("phone_brand", "Производители телефонов"), ("screen", "Разрешение экрана")]),
    "content": ("Содержание", [("landing_section", "Разделы входа"), ("landing", "Страницы входа"),
                               ("exit", "Страницы выхода"), ("depth", "Глубина просмотра"),
                               ("duration", "Время на сайте")]),
    "time": ("Время", [("hour", "По часам"), ("weekday", "По дням недели")]),
}
# Отчёты, где порядок строк задан самим значением (часы, дни недели, интервалы), а не числом визитов.
ORDERED = {"hour", "weekday", "age", "depth", "duration", "visit_number", "days_since_first"}
CHARTED = {"hour", "weekday", "age"}  # к этим отчётам — столбики визитов
# С фильтром роботности Метрика отдаёт эти отчёты не целиком: теряет мелкие строки и большую часть целей.
# В месяцы без роботов сборщик берёт их из всего трафика, в месяцы с роботами — помечаем.
FILTER_GAPS = {"city", "landing", "os"}
# Отчёты по видам источников: строка «Не определено» в них — визиты не из этого источника, её не показываем.
SUBSOURCE = {"search_engine", "adv_engine", "referrer", "social", "recommendation", "messenger", "utm",
             "search_phrase", "direct_campaign", "direct_phrase"}


@dataclass
class Filters:
    sites: list[dict]
    site: dict
    audience: str
    months: list[date]
    month: date
    today: date

    @property
    def prev(self) -> date:
        return shift_month(self.month, -1)

    @property
    def year_ago(self) -> date:
        return shift_month(self.month, -12)

    @property
    def counter_id(self) -> int:
        return self.site["counter_id"]

    def query(self, **override) -> str:
        """Строка запроса с текущими фильтрами — чтобы переход по меню их не сбрасывал."""
        params = {"site": self.counter_id, "month": self.month.strftime("%Y-%m"), "aud": self.audience, **override}
        return "?" + urlencode({k: v for k, v in params.items() if v is not None})


def shift_month(d: date, months: int) -> date:
    index = d.year * 12 + d.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def parse_month(value: str | None) -> date | None:
    try:
        return date.fromisoformat(f"{value}-01") if value else None
    except ValueError:
        return None


def resolve_filters(conn: psycopg.Connection, settings: Settings, site_id: int | None, month: str | None,
                    audience: str | None, today: date) -> Filters | None:
    """Фильтры из адреса страницы; None — если данных Метрики ещё нет (идёт первая загрузка)."""
    sites = q.counters(conn, "site", settings.metrika_counters)
    if not sites:
        return None
    site = next((s for s in sites if s["counter_id"] == site_id), sites[0])
    last_full = shift_month(today.replace(day=1), -1)
    if audience not in AUDIENCES:
        # «Только люди» по умолчанию — если их история уже загружена; иначе весь трафик
        humans, everyone = q.months(conn, site["counter_id"], "humans"), q.months(conn, site["counter_id"], "all")
        audience = "humans" if humans and (last_full in humans or not everyone or humans[0] >= everyone[0]) else "all"
    available = q.months(conn, site["counter_id"], audience)
    if not available:
        return None
    chosen = parse_month(month)
    if chosen not in available:
        chosen = last_full if last_full in available else available[0]
    return Filters(sites, site, audience, available, chosen, today)


def chart(kind: str, labels: list[str], series: list[tuple[str, list]], fmt=fmt_int, selected: str | None = None) -> dict:
    """Данные графика для страницы и та же таблица для тех, кому нужны точные значения."""
    return {
        "kind": kind,
        "labels": labels,
        "series": [{"name": name, "data": [None if v is None else float(v) for v in values]} for name, values in series],
        "selected": selected if selected in labels else None,
        "table": {
            "columns": [name for name, _ in series],
            "rows": [[label, *[fmt(values[i]) for _, values in series]] for i, label in enumerate(labels)],
        },
    }


def trend_months(rows: list[dict], current: date, coverage: bool) -> tuple[list[dict], list[str]]:
    """Месяцы для графика тренда подряд, без пропусков на оси, и подписи пропущенных месяцев.

    Текущий месяц ещё не закончился и на графике выглядел бы обвалом. С coverage пропускаются месяцы,
    где данные есть меньше чем за 90% дней (провалы счётчика, Вебмастера). Пропущенный месяц остаётся
    на оси пустым местом: если склеить соседей, разрыв в данных станет незаметен.
    """
    by_month, skipped = {}, []
    for r in rows:
        if r["month"] >= current:
            continue
        if coverage and r["days_with_data"] < r["days_in_month"] * FULL_MONTH:
            skipped.append(f"{month_short(r['month'])} ({r['days_with_data']} из {r['days_in_month']} дн.)")
            continue
        by_month[r["month"]] = r
    if not by_month:
        return [], skipped
    months, m = [], min(by_month)
    while m <= max(by_month):
        months.append(by_month.get(m, {"month": m}))
        m = shift_month(m, 1)
    return months, skipped


def seasonality(series: dict[date, int]) -> str:
    """Пик и спад спроса: месяц с самой большой и самой маленькой средней долей в году по полным годам."""
    years: dict[int, dict[int, int]] = defaultdict(dict)
    for month, value in series.items():
        years[month.year][month.month] = value
    full = [months for months in years.values() if len(months) == 12 and sum(months.values()) > 0]
    if not full:
        return "—"
    share = {m: sum(year[m] / sum(year.values()) for year in full) / len(full) for m in range(1, 13)}
    peak, low = max(share, key=share.get), min(share, key=share.get)
    return f"{MONTHS_SHORT[peak - 1]} · {MONTHS_SHORT[low - 1]}"


def _note(f: Filters, prev_value, yoy_value=None, fmt=fmt_int, yoy_partial: bool = False) -> str:
    parts = []
    if prev_value is not None:
        parts.append(f"{month_short(f.prev)}: {fmt(prev_value)}")
    if yoy_value is not None:
        parts.append(f"{month_short(f.year_ago)}: {fmt(yoy_value)}" + (" (неполные данные)" if yoy_partial else ""))
    return " · ".join(parts)


def _site_basics(conn: psycopg.Connection, f: Filters) -> tuple[dict, bool]:
    m = q.site_month(conn, f.counter_id, f.audience, f.month) or {}
    m["contact_kinds"] = q.contact_kinds(conn, f.counter_id)
    days_year_ago = (shift_month(f.year_ago, 1) - f.year_ago).days
    yoy_partial = m.get("visits_yoy") is not None and (m.get("yoy_days_with_data") or 0) < days_year_ago * FULL_MONTH
    return m, yoy_partial


def _traffic_tiles(f: Filters, m: dict, yoy_partial: bool) -> list[Tile]:
    return [
        Tile("Визиты", fmt_int(m.get("visits")), delta(m.get("visits"), m.get("visits_prev"), "pct"),
             _note(f, m.get("visits_prev"), m.get("visits_yoy"), yoy_partial=yoy_partial)),
        Tile("Посетители", fmt_int(m.get("users")), delta(m.get("users"), m.get("users_prev"), "pct"),
             _note(f, m.get("users_prev"), m.get("users_yoy"), yoy_partial=yoy_partial)),
        Tile("Отказы", fmt_pct(m.get("bounce_rate")),
             delta(m.get("bounce_rate"), m.get("bounce_rate_prev"), "pp", good="down"),
             _note(f, m.get("bounce_rate_prev"), fmt=fmt_pct)),
        Tile("Глубина просмотра", f"{fmt_dec(m.get('page_depth'))} стр.",
             delta(m.get("page_depth"), m.get("page_depth_prev"), "abs"), _note(f, m.get("page_depth_prev"), fmt=fmt_dec)),
        Tile("Время на сайте", fmt_duration(m.get("avg_duration_sec")),
             delta(m.get("avg_duration_sec"), m.get("avg_duration_sec_prev"), "pct"),
             _note(f, m.get("avg_duration_sec_prev"), fmt=fmt_duration)),
    ]


CONTACT_KINDS = {"phone": "клики по телефону", "email": "клики по почте", "messenger": "переходы в мессенджеры"}


def _lead_tiles(f: Filters, m: dict, yoy_partial: bool) -> list[Tile]:
    """Заявки — визиты с хоть одной целью-заявкой; контакты — клики по контактам, которые заявками не считаются."""
    tiles = [
        Tile("Визиты с заявкой", fmt_int(m.get("leads")), delta(m.get("leads"), m.get("leads_prev"), "pct"),
             _note(f, m.get("leads_prev"), m.get("leads_yoy"), yoy_partial=yoy_partial)),
        Tile("Конверсия в заявку", fmt_pct(m.get("conversion_pct"), 2),
             delta(m.get("conversion_pct"), m.get("conversion_pct_prev"), "pp"),
             _note(f, m.get("conversion_pct_prev"), fmt=lambda v: fmt_pct(v, 2))),
    ]
    kinds = [CONTACT_KINDS[k] for k in CONTACT_KINDS if k in m.get("contact_kinds", ())]
    if kinds:
        tiles.append(Tile("Контакты", fmt_int(m.get("contacts")), delta(m.get("contacts"), m.get("contacts_prev"), "pct"),
                          ", ".join(kinds)))
    return tiles


def _robots(conn: psycopg.Connection, f: Filters) -> tuple[float | None, float | None]:
    robots = q.robots_by_month(conn, f.counter_id)
    cur, prev = robots.get(f.month), robots.get(f.prev)
    return (cur and float(cur["robots_pct"] or 0)), (prev and float(prev["robots_pct"] or 0))


def _traffic_charts(conn: psycopg.Connection, f: Filters) -> tuple[dict, list[str], list[dict]]:
    trend, skipped = trend_months(q.site_trend(conn, f.counter_id, f.audience), f.today.replace(day=1), coverage=True)
    labels = [month_short(r["month"]) for r in trend]
    daily = q.site_daily(conn, f.counter_id, f.audience, f.month)
    charts = {
        "site_trend": chart("line", labels, [("Визиты", [r.get("visits") for r in trend]),
                                             ("Посетители", [r.get("users") for r in trend])], selected=month_short(f.month)),
        "site_daily": chart("bar", [r["day"].strftime("%d.%m") for r in daily], [("Визиты", [r["visits"] for r in daily])]),
        "leads_trend": chart("line", labels, [("Заявки", [r.get("leads") for r in trend]),
                                              ("Контакты", [r.get("contacts") for r in trend])], selected=month_short(f.month)),
    }
    return charts, skipped, daily


def _slice_report(conn: psycopg.Connection, f: Filters, slice_: str, title: str, total: int, site_conv: float,
                  site_bounce: float) -> tuple[dict, list[ins.Finding]]:
    rows = q.slice_rows(conn, f.counter_id, f.audience, slice_, f.month)
    if slice_ in SUBSOURCE:
        rows = [r for r in rows if not ins.is_undefined(r)]
    if slice_ in ORDERED:
        rows.sort(key=lambda r: (not r["dim_key"].isdigit(), int(r["dim_key"]) if r["dim_key"].isdigit() else 0,
                                 r["dim_label"]))
    findings = ins.slice_findings(slice_, title, rows, total, site_conv, site_bounce, f.prev)
    for r in rows:
        r["share"] = r["visits"] / total * 100 if total else None
        if r["dim_label"].startswith("http"):
            r["dim_label"] = "/" + r["dim_label"].split("://", 1)[1].partition("/")[2]
    report = {"slice": slice_, "title": title, "rows": rows, "chart": None, "note": None, "hint": GUIDE.get(slice_)}
    if f.audience == "humans" and slice_ in FILTER_GAPS and (_robots(conn, f)[0] or 0) > 0:
        report["note"] = ("В этом месяце были роботы, а с фильтром «только люди» Метрика отдаёт этот отчёт "
                          "не целиком: мелкие строки и часть заявок по ним потеряны. Для полной картины "
                          "переключитесь на «Весь трафик».")
    if slice_ in CHARTED and rows:
        report["chart"] = chart("bar", [r["dim_label"] for r in rows], [("Визиты", [r["visits"] for r in rows])])
    return report, findings


# ----- Разделы -----

# Что подставить вместо раздела, который не построился (safe): ровно те ключи, что читают обзор, отчёт и рекомендации.
NO_MAPS = {"cards": [], "findings": [], "summary": None}
NO_SALES = {"stats": None, "primary": False, "tiles": [], "summary": None, "funnel": None, "summary_rows": None}
NO_EMAIL = {"stats": {"campaigns": 0}, "tiles": [], "summary": None, "campaigns": [], "mail": None}


def overview(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    m, yoy_partial = _site_basics(conn, f)
    robots, robots_prev = _robots(conn, f)
    charts, skipped, daily = _traffic_charts(conn, f)
    findings = ins.traffic_summary(m, robots, robots_prev, daily, f.prev, yoy_partial, f.audience)
    total, conv, bounce = m.get("visits") or 0, float(m.get("conversion_pct") or 0), float(m.get("bounce_rate") or 0)
    for slice_, title in (("source", "Каналы"), ("country", "Страны"), ("device", "Устройства")):
        findings += safe(title, lambda s=slice_, t=title: _slice_report(conn, f, s, t, total, conv, bounce)[1], [])
    search = safe("Поиск Яндекса", lambda: search_page(conn, settings, f), {})
    demand = safe("Спрос (Вордстат)", lambda: demand_page(conn, settings, f))
    maps = safe("Карты", lambda: maps_page(conn, settings, f), NO_MAPS)
    findings += search.get("findings", []) + (demand or {}).get("findings", []) + maps.get("findings", [])
    pf = safe("ПФ и риски", lambda: pf_page(conn, settings, f))  # итог — отдельной плашкой над сводкой
    todo = safe("Рекомендации", lambda: recommendations(conn, settings, f, pf), [])
    tiles = [_traffic_tiles(f, m, yoy_partial)[0]] + _lead_tiles(f, m, yoy_partial)[:2]
    if search.get("tiles"):
        tiles += search["tiles"][:2]
    if demand:
        tiles.append(demand["tiles"][0])
    return {"tiles": tiles, "summary": ins.summarize(findings, limit=5),
            "pf_alert": pf["verdict"] if pf and pf["status"] != "ok" else None, "pf_status": pf and pf["status"],
            "todo": todo[:3], "todo_total": len(todo), "priorities": ins.PRIORITIES,
            "charts": {"site_trend": charts["site_trend"], "leads_trend": charts["leads_trend"]}, "skipped": skipped}


ROBOT_FILTER_2 = ("В счётчике включено «Фильтровать роботов по поведению»: Метрика сама удаляет роботов из данных, поэтому "
                  "все цифры — без роботов, переключатель «Только люди / Весь трафик» не нужен. За месяцы до включения "
                  "роботы отделены по отметке Метрики — ряд сопоставим.")


def robots_filtered(conn: psycopg.Connection, f: Filters) -> bool:
    """В счётчике включено «Фильтровать роботов по поведению»: «весь трафик» = «только люди»."""
    return q.robot_filter(conn, f.counter_id) == 2


def robots_break(conn: psycopg.Connection, f: Filters) -> dict | None:
    """Отрезок, когда Метрика не отделяла роботов (insights.robot_breaks), — если выбранный месяц в нём."""
    rows = sorted(q.robots_by_month(conn, f.counter_id).values(), key=lambda r: r["month"])
    for b in ins.robot_breaks([r for r in rows if r["month"] < f.today.replace(day=1)]):  # текущий месяц неполный
        if b["since"] <= f.month and (f.month <= b["until"] or b["ongoing"]):
            return b
    return None


def robots_note(conn: psycopg.Connection, f: Filters) -> str:
    """Почему «Весь трафик» и «Только люди» отличаются или совпадают в выбранном месяце."""
    row = q.robots_by_month(conn, f.counter_id).get(f.month)
    setting = q.robot_filter(conn, f.counter_id)
    month = month_name(f.month).lower()
    broken = robots_break(conn, f)
    if setting == 2:
        # месяцы, когда фильтр уже работал, а весь трафик не упал, — всё равно предупредить
        return ROBOT_FILTER_2 + (" " + ins.robot_break_text(broken) if broken else "")
    if broken:
        return ins.robot_break_text(broken)
    if row is None:
        return f"Данных «только люди» за {month} нет — показан весь трафик."
    robots = (row["all_visits"] or 0) - (row["human_visits"] or 0)
    if robots <= 0:
        text = (f"За {month} Метрика не отметила ни одного визита робота, поэтому «Весь трафик» и «Только люди» "
                "совпадают — так считает сама Метрика, это не ошибка дашборда.")
        if setting is None:
            text += (" Настройку фильтрации роботов в счётчике дашборд узнает при следующей загрузке Метрики; сразу "
                     "её показывает команда check.")
        return text
    return (f"Роботы за {month}: {fmt_int(robots)} визитов из {fmt_int(row['all_visits'])} "
            f"({fmt_pct(row['robots_pct'])}) — на столько «Весь трафик» больше, чем «Только люди».")


def traffic(conn: psycopg.Connection, settings: Settings, f: Filters, tab: str) -> dict:
    tab = tab if tab in TRAFFIC_TABS else "summary"
    m, yoy_partial = _site_basics(conn, f)
    total, conv, bounce = m.get("visits") or 0, float(m.get("conversion_pct") or 0), float(m.get("bounce_rate") or 0)
    context = {"tab": tab, "tabs": {k: v[0] for k, v in TRAFFIC_TABS.items()}, "reports": [], "charts": {},
               "robots_note": safe("Роботы в трафике", lambda: robots_note(conn, f), "")}
    if tab == "summary":
        robots, robots_prev = _robots(conn, f)
        charts, skipped, daily = _traffic_charts(conn, f)
        findings = ins.traffic_summary(m, robots, robots_prev, daily, f.prev, yoy_partial, f.audience,
                                       safe("Роботы в трафике", lambda: robots_break(conn, f)))
        report, more = _slice_report(conn, f, "source", "Каналы", total, conv, bounce)
        context.update(tiles=_traffic_tiles(f, m, yoy_partial), skipped=skipped, reports=[report],
                       charts={k: charts[k] for k in ("site_trend", "site_daily")})
        findings += more
    else:
        findings = []
        for slice_, title in TRAFFIC_TABS[tab][1]:
            report, more = _slice_report(conn, f, slice_, title, total, conv, bounce)
            context["reports"].append(report)
            findings += more
            if report["chart"]:
                context["charts"][f"slice_{slice_}"] = report["chart"]
        rows = {r["slice"]: r["rows"] for r in context["reports"]}
        if tab == "sources":
            findings += ins.direct_findings(rows["direct_campaign"], rows["direct_phrase"], conv)
        elif tab == "audience":
            findings += ins.loyalty_findings(rows["visit_number"])
        elif tab == "content":
            context["pages"] = safe("Содержание сайта", lambda: content_pages(conn, f, total))
            findings = (context["pages"] or {}).get("findings", []) + findings
    context["summary"] = ins.summarize(findings)
    context["site_conv"], context["site_bounce"] = conv, bounce
    return context


def content_pages(conn: psycopg.Connection, f: Filters, total_visits: int) -> dict:
    """Отчёты по просмотрам страниц за месяц: 404 и откуда на них приходят, поиск по сайту, популярное, заголовки."""
    nf = q.not_found_visits(conn, f.counter_id, f.month)
    urls = q.pages(conn, f.counter_id, f.month, "not_found", 15)
    refs = q.pages(conn, f.counter_id, f.month, "not_found_from", 10)
    search = [r for r in q.pages(conn, f.counter_id, f.month, "site_search", 31) if r["key"].strip()][:30]
    domain = (f.site.get("site") or "").removeprefix("www.")
    for r in urls:
        r["label"] = ins.short_url(r["key"])
    for r in refs:
        host = urlsplit(r["key"]).netloc.removeprefix("www.")
        own = host.endswith(domain) if domain else True
        r["label"] = "(без источника)" if not r["key"] else ins.short_url(r["key"]) if own else r["key"].split("://")[-1]
    return {
        "available": q.has_pages(conn, f.counter_id, f.month),
        "nf": nf, "nf_share": (nf["visits"] or 0) / total_visits * 100 if total_visits else None,
        "not_found": urls, "not_found_from": refs, "site_search": search,
        "popular": q.pages(conn, f.counter_id, f.month, "page", 20),
        "titles": q.pages(conn, f.counter_id, f.month, "title", 15),
        "hints": GUIDE,
        "findings": ins.not_found_findings(nf, total_visits, urls, refs, (f.site.get("site") or "").removeprefix("www."))
                    + ins.site_search_findings(search),
    }


def shop(conn: psycopg.Connection, f: Filters, goals: list[dict]) -> dict:
    """Электронная коммерция: путь «корзина → заказ» по целям и товары."""
    def visits(kind: str) -> int | None:
        found = [g["visits"] for g in goals if g["type"] == kind]
        return sum(found) if found else None

    products = q.products(conn, f.counter_id, f.month, 25)
    totals = q.products_total(conn, f.counter_id, f.month)
    cart, purchase = visits("e_cart"), visits("e_purchase")
    return {"products": products, "totals": totals, "cart_visits": cart, "purchase_visits": purchase,
            "findings": ins.products_findings(products, totals, cart, purchase), "hint": GUIDE["products"]}


def leads(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    m, yoy_partial = _site_basics(conn, f)
    total, conv, bounce = m.get("visits") or 0, float(m.get("conversion_pct") or 0), float(m.get("bounce_rate") or 0)
    charts, _, _ = _traffic_charts(conn, f)
    goals = q.goals(conn, f.counter_id, f.audience, f.month)
    findings = ins.goals_findings(goals, f.prev)
    cross = []
    for slice_, title, short in (("source", "Заявки по каналам", "Каналы"),
                                 ("device", "Заявки по устройствам", "Устройства"),
                                 ("city", "Заявки по городам", "Города"),
                                 ("landing", "Заявки по страницам входа", "Страницы входа")):
        report, more = _slice_report(conn, f, slice_, short, total, conv, bounce)
        report["title"] = title
        report["rows"] = sorted((r for r in report["rows"] if r["leads"] or r["contacts"]),
                                key=lambda r: -(r["leads"] or 0))[:15]
        cross.append(report)
        findings += [x for x in more if "конверт" in x.text or "заяв" in x.text]
    store = safe("Интернет-магазин", lambda: shop(conn, f, goals))
    findings += (store or {}).get("findings", [])
    return {"tiles": _lead_tiles(f, m, yoy_partial), "goals": goals, "cross": cross, "shop": store,
            "charts": {"leads_trend": charts["leads_trend"]}, "summary": ins.summarize(findings)}


def search_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    host_id = q.host_for_site(conn, f.counter_id)
    if not host_id:
        return {}
    sm = q.search_month(conn, host_id, f.month)
    partial = bool(sm) and sm["days_with_data"] < sm["days_in_month"]
    freshness = q.search_freshness(conn, host_id)
    stale = [x for x in freshness if x["stream"] != "sqi" and (x["days_stale"] or 0) > STALE_DAYS]
    stale_days = max((x["days_stale"] for x in stale), default=None)

    def cmp(*args, **kwargs):
        # за неполный месяц сумма заведомо меньше полного прошлого — сравнение не показываем
        return None if partial else delta(*args, **kwargs)

    tiles = []
    if sm:
        tiles = [
            Tile("Показы в поиске", fmt_int(sm["shows"]), cmp(sm["shows"], sm["shows_prev"], "pct"), _note(f, sm["shows_prev"])),
            Tile("Клики из поиска", fmt_int(sm["clicks"]), cmp(sm["clicks"], sm["clicks_prev"], "pct"), _note(f, sm["clicks_prev"])),
            Tile("CTR", fmt_pct(sm["ctr_pct"], 2), cmp(sm["ctr_pct"], sm["ctr_pct_prev"], "pp"),
                 _note(f, sm["ctr_pct_prev"], fmt=lambda v: fmt_pct(v, 2))),
            Tile("Средняя позиция показа", fmt_dec(sm["avg_show_position"], 2),
                 cmp(sm["avg_show_position"], sm["avg_show_position_prev"], "abs", good="down"),
                 _note(f, sm["avg_show_position_prev"], fmt=lambda v: fmt_dec(v, 2))),
            Tile("Средняя позиция клика", fmt_dec(sm["avg_click_position"], 2),
                 cmp(sm["avg_click_position"], sm["avg_click_position_prev"], "abs", good="down"),
                 _note(f, sm["avg_click_position_prev"], fmt=lambda v: fmt_dec(v, 2))),
        ]
    trend, skipped = trend_months(q.search_trend(conn, host_id), f.today.replace(day=1), coverage=True)
    labels = [month_short(r["month"]) for r in trend]
    buckets = q.position_buckets(conn, host_id, f.month)
    if buckets:
        total = sum(b["impressions"] for b in buckets["ranges"]) or 1
        for b in buckets["ranges"]:
            b["share"] = b["impressions"] / total * 100
    movers = q.position_movers(conn, host_id, f.month)
    problems = q.search_problems(conn, host_id)
    findings = ins.search_findings(sm, partial, movers, stale_days, problems, f.prev)
    rabbit = safe("Позиции RabbitSeo", lambda: rabbit_block(conn, f.site.get("site") or ""))
    if rabbit:
        findings += rabbit["findings"]
    alerts = []
    if stale:
        alerts.append(f"Вебмастер не обновлял данные {stale_days} дн. ("
                      + ", ".join(f"{STREAM_NAMES.get(x['stream'], x['stream'])} — по {x['last_date']:%d.%m}" for x in stale)
                      + "). Цифры поиска за последние недели неполные.")
    return {
        "host": host_id.split(":")[1],
        "tiles": tiles,
        "partial": partial and f"данные за {sm['days_with_data']} из {sm['days_in_month']} дней, "
                               "поэтому сравнения с прошлым месяцем нет",
        "skipped": skipped,
        "queries": q.top_queries(conn, host_id, f.month),
        "movers": {k: v[:20] for k, v in movers.items()},
        "movers_count": {k: len(v) for k, v in movers.items()},
        "buckets": buckets,
        "problems": problems,
        "summary_info": q.search_summary(conn, host_id),
        "alerts": alerts,
        "findings": findings,
        "summary": ins.summarize(findings),
        "rabbit": rabbit,
        "charts": {
            "search_shows": chart("bar", labels, [("Показы", [r.get("shows") for r in trend])], selected=month_short(f.month)),
            "search_clicks": chart("bar", labels, [("Клики", [r.get("clicks") for r in trend])], selected=month_short(f.month)),
            **({"search_daily": chart("bar", [d["day"].strftime("%d.%m") for d in days],
                                      [("Показы", [d["shows"] for d in days]), ("Клики", [d["clicks"] for d in days])])}
               if (days := q.search_daily(conn, host_id, f.month)) else {}),
            **({"rabbit_daily": rabbit["chart"]} if rabbit else {}),
        },
    }


def rabbit_block(conn: psycopg.Connection, project: str, compare_days: int = 7) -> dict | None:
    """Позиции RabbitSeo: последний съём против съёма неделей раньше (или самого раннего, если истории меньше)."""
    daily = q.rabbit_daily(conn, project)
    if not daily:
        return None
    now = daily[-1]
    target = now["date"] - timedelta(days=compare_days)
    then = next((d for d in reversed(daily) if d["date"] <= target), daily[0])
    compare = q.rabbit_compare(conn, project, now["date"], then["date"])
    tiles = [
        Tile("В ТОП-3", fmt_int(now["top3"]), delta(now["top3"], then["top3"], "pct"), f"{then['date']:%d.%m}: {then['top3']}"),
        Tile("В ТОП-10", fmt_int(now["top10"]), delta(now["top10"], then["top10"], "pct"), f"{then['date']:%d.%m}: {then['top10']}"),
        Tile("Найдено в выдаче", f"{now['found']} из {now['queries']}", delta(now["found"], then["found"], "pct"),
             f"{then['date']:%d.%m}: {then['found']}"),
    ]
    labels = [d["date"].strftime("%d.%m") for d in daily]
    return {
        "now": now["date"], "then": then["date"], "tiles": tiles,
        "lists": {k: v[:25] for k, v in compare.items()},
        "counts": {k: len(v) for k, v in compare.items()},
        "findings": ins.rabbit_findings(compare, now, then),
        "chart": chart("line", labels, [("ТОП-3", [d["top3"] for d in daily]), ("ТОП-10", [d["top10"] for d in daily]),
                                        ("Найдено", [d["found"] for d in daily])]),
    }


def demand_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict | None:
    """Вордстат по региону сайта. None — если Вордстат не настроен или данных нет."""
    try:
        region = load_keywords(settings.wordstat_keywords_path).regions.get(f.site.get("site") or "")
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        return None
    latest = region and q.wordstat_latest_month(conn, region.id)
    if not latest:
        return None
    wmonth = min(f.month, latest)  # Вордстат публикует месяц с задержкой
    prev, year_ago = shift_month(wmonth, -1), shift_month(wmonth, -12)

    def tile(label: str, series: dict[date, int]) -> Tile:
        cur, before, yoy = series.get(wmonth), series.get(prev), series.get(year_ago)
        note = " · ".join(p for p in (
            before is not None and f"{month_short(prev)}: {fmt_int(before)}",
            yoy is not None and f"{month_short(year_ago)}: {fmt_int(yoy)}",
        ) if p)
        return Tile(label, fmt_int(cur), delta(cur, before, "pct"), note)

    groups = q.wordstat_group_series(conn, region.id)
    brand = {r["month"]: r["demand"] for r in groups if r["kind"] == "brand"}
    by_category: dict[tuple[str, str], dict[date, int]] = defaultdict(dict)
    for r in groups:
        if r["kind"] == "category":
            by_category[r["direction"], r["category"]][r["month"]] = r["demand"]
    market: dict[str, dict[date, int]] = defaultdict(dict)
    for r in q.wordstat_market(conn, region.id):
        market[r["phrase"]][r["month"]] = r["count"]

    directions: dict[str, dict] = {}
    totals: dict[str, dict[date, int]] = defaultdict(dict)
    for r in q.wordstat_direction_series(conn, region.id):
        totals[r["direction"]][r["month"]] = r["demand"]
    category_rows = []
    for c in q.wordstat_categories(conn):
        series = by_category.get((c["direction"], c["category"]), {})
        row = {"category": c["category"], "phrases": c["phrases"], "demand": series.get(wmonth),
               "prev": series.get(prev), "yoy": series.get(year_ago), "season": seasonality(series)}
        directions.setdefault(c["direction"], {"name": c["direction"], "rows": []})["rows"].append(row)
        category_rows.append(row)
    for name, d in directions.items():
        t = totals.get(name, {})
        d.update(demand=t.get(wmonth), prev=t.get(prev), yoy=t.get(year_ago), season=seasonality(t))

    findings = ins.demand_findings(
        {"cur": brand.get(wmonth), "yoy": brand.get(year_ago)},
        [{"phrase": p, "cur": s.get(wmonth), "yoy": s.get(year_ago)} for p, s in market.items()],
        category_rows, year_ago,
    )
    months_axis = sorted(m for m in brand if m <= latest)
    labels = [month_short(m) for m in months_axis]
    main = [name for name in ("Ткани", "ПВХ", "Фурнитура") if name in totals]
    return {
        "region": region.name,
        "month": wmonth,
        "prev": prev,
        "year_ago": year_ago,
        "lagging": wmonth < f.month,
        "tiles": [tile("Брендовый спрос (B2B)", brand)] + [tile(f"«{p}»", s) for p, s in market.items()],
        "directions": list(directions.values()),
        "brand_queries": q.wordstat_brand_queries(conn, region.id),
        "findings": findings,
        "summary": ins.summarize(findings),
        "charts": {
            "demand_brand": chart("bar", labels, [("Брендовые запросы", [brand.get(m) for m in months_axis])],
                                  selected=month_short(wmonth)),
            "demand_directions": chart("line", labels, [(n, [totals[n].get(m) for m in months_axis]) for n in main],
                                       selected=month_short(wmonth)),
        },
    }


def maps_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    cards, charts = [], {}
    for card in q.counters(conn, "maps", settings.metrika_maps_counters):
        mm = q.maps_month(conn, card["counter_id"], f.audience, f.month)
        if not mm:
            continue
        tiles = [
            Tile(label, fmt_int(mm[key]), delta(mm[key], mm[f"{key}_prev"], "pct"), _note(f, mm[f"{key}_prev"]))
            for label, key in (("Визиты карточки", "card_visits"), ("Звонки", "calls"),
                               ("Маршруты", "routes"), ("Переходы на сайт", "site"))
        ]
        m_trend, _ = trend_months(q.maps_trend(conn, card["counter_id"], f.audience), f.today.replace(day=1), coverage=False)
        chart_id = f"maps_{card['counter_id']}"
        if any(r.get("calls") or r.get("routes") or r.get("site") for r in m_trend):
            charts[chart_id] = chart("line", [month_short(r["month"]) for r in m_trend], [
                ("Звонки", [r.get("calls") for r in m_trend]),
                ("Маршруты", [r.get("routes") for r in m_trend]),
                ("Переходы на сайт", [r.get("site") for r in m_trend]),
            ], selected=month_short(f.month))
        days = q.maps_daily(conn, card["counter_id"], f.audience, f.month)
        daily_id = f"maps_daily_{card['counter_id']}"
        if days:
            charts[daily_id] = chart("bar", [d["day"].strftime("%d.%m") for d in days], [
                ("Звонки", [d["calls"] for d in days]), ("Маршруты", [d["routes"] for d in days]),
                ("Переходы на сайт", [d["site"] for d in days])])
        cards.append({"name": card["name"], "tiles": tiles, "chart": chart_id if chart_id in charts else None,
                      "daily": daily_id if daily_id in charts else None, "data": mm})
    findings = ins.maps_findings(cards, f.prev)
    return {"cards": cards, "charts": charts, "findings": findings, "summary": ins.summarize(findings)}


def status_page(conn: psycopg.Connection, settings: Settings, f: Filters | None) -> dict:
    status = [{**row, "name": SOURCE_NAMES.get(row["source"], row["source"])} for row in q.sync_status(conn)]
    robots, robots_warning = [], None
    if f:
        robots = safe("Роботы в трафике", lambda: [r for r in q.robots_by_month(conn, f.counter_id).values()
                                                  if r["month"] < f.today.replace(day=1)], [])
        breaks = ins.robot_breaks(sorted(robots, key=lambda r: r["month"])) if robots else []
        if breaks:
            robots_warning = " ".join(ins.robot_break_text(b) for b in breaks)
            if breaks[-1]["ongoing"] and q.robot_filter(conn, f.counter_id) == 2:
                robots_warning += " " + ROBOT_FILTER_2
    return {"status": status, "robots": robots, "robots_warning": robots_warning,
            "imports": safe("Файлы из папки imports", lambda: q.import_files(conn), []), "imports_dir": settings.imports_dir}


# ----- ПФ и риски -----

def _brand_words(settings: Settings, domain: str) -> set[str]:
    """Слова бренда: имя домена и первые слова брендовых фраз Вордстата («олдос», «oldos»)."""
    return seo.brand_words(settings.wordstat_keywords_path, domain)


def pf_page(conn: psycopg.Connection, settings: Settings, f: Filters, benefit_days: int = 21) -> dict:
    """Следы накрутки ПФ и признаки санкций — по последним данным, независимо от выбранного месяца."""
    domain = (f.site.get("site") or "").removeprefix("www.")
    host_id = q.host_for_site(conn, f.counter_id)
    window = q.pf_window(conn, host_id, domain) if host_id else None
    brand = _brand_words(settings, domain)
    domain_rows = [r for r in (q.pf_domain_queries(conn, host_id, domain, domain) if host_id and domain else [])
                   if ins.brand_free(r["query"], domain, brand)]
    weeks = q.engine_weekly(conn, f.counter_id, f.audience)

    daily = q.rabbit_daily(conn, domain)
    now = daily[-1] if daily else None
    week_ago = now and next((d for d in reversed(daily) if d["date"] <= now["date"] - timedelta(days=7)), daily[0])
    start = now and next((d for d in reversed(daily) if d["date"] <= now["date"] - timedelta(days=benefit_days)),
                         daily[0])
    week_rows = q.rabbit_pairs(conn, domain, now["date"], week_ago["date"]) if now and week_ago is not now else []
    pairs = q.rabbit_pairs(conn, domain, now["date"], start["date"]) if now else []

    signals = [
        ins.pf_far_ctr(window), ins.pf_full_ctr(window), ins.pf_domain(domain_rows, domain),
        ins.pf_engine_share(weeks),
        ins.pf_rabbit_drop(week_rows, now, week_ago),
        ins.pf_benefit(pairs, start if start is not now else None),
    ]
    status, verdict = ins.pf_verdict(signals)

    charts = {}
    if weeks:
        labels = [w["week"].strftime("%d.%m") for w in weeks[-26:]]
        charts["pf_engines"] = chart("line", labels, [("Яндекс", [w["yandex"] for w in weeks[-26:]]),
                                                      ("Google", [w["google"] for w in weeks[-26:]])])
        charts["pf_share"] = chart("line", labels, [("Доля Яндекса, %", [
            round(ins.ratio_pct(w["yandex"], w["yandex"] + w["google"]), 1) for w in weeks[-26:]])], fmt=fmt_pct)
    clicks = q.pf_daily(conn, host_id, domain, domain) if host_id and domain else []
    if clicks:
        charts["pf_clicks"] = chart("bar", [d["date"].strftime("%d.%m") for d in clicks], [
            ("Запросы проекта RabbitSeo", [d["boosted"] for d in clicks]),
            (f"«запрос + {domain}»", [d["domain"] for d in clicks]),
        ])
    return {
        "status": status, "verdict": verdict, "signals": signals, "signal_names": ins.SIGNAL_NAMES,
        "window": window, "domain": domain, "domain_rows": domain_rows[:30], "domain_total": len(domain_rows),
        # частотные запросы, которые хоть раз были в выдаче; не найденные — только числом
        "frequent": [r for r in pairs if r["frequency"] >= ins.FREQUENT
                     and (r["position"] is not None or r["position_prev"] is not None)],
        "frequent_absent": sum(1 for r in pairs if r["frequency"] >= ins.FREQUENT
                               and r["position"] is None and r["position_prev"] is None),
        "benefit_from": start and start["date"],
        "weeks": weeks, "charts": charts, "findings": ins.pf_findings(signals),
    }


# ----- Отчёт за месяц -----

def report_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    """Отчёт за месяц: показатели, главное, что сделать, выводы каждого раздела и оговорки о данных.

    Собирается из тех же построителей, что разделы дашборда, — цифры и выводы совпадают с ними.
    """
    with request_memo():
        return _report_page(conn, settings, f)


def _report_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    m, yoy_partial = _site_basics(conn, f)
    # полный E-mail — первым: «Главное» и рекомендации возьмут его из расчёта запроса, а не посчитают свой, лёгкий
    email = safe("E-mail", lambda: email_page(conn, settings, f), NO_EMAIL)
    main = safe("Главное за месяц", lambda: overview(conn, settings, f), {"summary": ins.Summary([]), "skipped": []})
    search = safe("Поиск Яндекса", lambda: search_page(conn, settings, f), {})
    demand = safe("Спрос (Вордстат)", lambda: demand_page(conn, settings, f))
    maps = safe("Карты", lambda: maps_page(conn, settings, f), NO_MAPS)
    pf = safe("ПФ и риски", lambda: pf_page(conn, settings, f))

    kpi = [("Сайт", _traffic_tiles(f, m, yoy_partial) + _lead_tiles(f, m, yoy_partial))]
    if search.get("tiles"):
        kpi.append(("Поиск Яндекса", search["tiles"]))
    if demand:
        kpi.append((f"Спрос, Вордстат ({demand['region']}, {month_name(demand['month']).lower()})", demand["tiles"]))
    for card in maps["cards"]:
        kpi.append((f"Карты: {card['name']}", card["tiles"]))

    sections = []
    for tab, (title, _) in TRAFFIC_TABS.items():
        name = "Трафик" if tab == "summary" else f"Трафик: {title.lower()}"
        sections.append((name, safe(name, lambda t=tab: traffic(conn, settings, f, t)["summary"])))
    sales = safe("Продажи (Битрикс24 и 1С)", lambda: sales_page(conn, settings, f), NO_SALES)
    if sales["stats"]:
        kpi.insert(1, ("Продажи: новые клиенты (Битрикс24 и 1С)", sales["tiles"]))
    if email["stats"]["campaigns"]:
        kpi.append(("E-mail (UniSender и Метрика)", email["tiles"]))
    sections += [("Продажи (Битрикс24 и 1С)", sales.get("summary")), ("E-mail", email.get("summary")),
                 ("Заявки и цели", safe("Заявки и цели", lambda: leads(conn, settings, f)["summary"])),
                 ("Поиск Яндекса", search.get("summary")),
                 ("Спрос", demand and demand["summary"]), ("Карты", maps["summary"])]
    sections = [(title, s) for title, s in sections if s]

    def collect(kind: str) -> list[str]:
        out: list[str] = []
        for _, summary in sections:
            for k, _, texts in summary.groups:
                out += [t for t in texts if k == kind and t not in out]
        return out

    todo = collect("check")
    recs = safe("Рекомендации", lambda: recommendations(conn, settings, f, pf), [])
    caveats = list(search.get("alerts", []))
    if f.month >= f.today.replace(day=1):
        caveats.insert(0, f"{month_name(f.month)} ещё не закончился: цифры за неполный месяц, сравнение с прошлым "
                          "месяцем занижено.")
    if main["skipped"]:
        caveats.append("На графиках по месяцам нет неполных месяцев: " + ", ".join(main["skipped"]) + ".")
    if demand and demand["lagging"]:
        caveats.append(f"Вордстат публикует месяц с задержкой: спрос — за {month_name(demand['month']).lower()}.")
    if not sales["stats"] and sales["primary"]:
        caveats.append("Выгрузок из Битрикс24 и 1С за этот месяц нет — продажи в отчёт не вошли. Файлы кладутся в папку "
                       f"{settings.imports_dir}, отчёт пересоберётся сам.")
    caveats.append(f"Метрика — в варианте «{AUDIENCES[f.audience].lower()}».")
    return {
        # в «Главном» без «что проверить»: эти пункты собраны в «Что сделать»
        "kpi": kpi, "main": ins.Summary([g for g in main["summary"].groups if g[0] != "check"]),
        "pf": pf, "sections": sections, "recs": recs, "priorities": ins.PRIORITIES, "funnel": sales.get("funnel"),
        "sales_stats": sales.get("stats"), "sales_rows": sales.get("summary_rows"),
        "todo": todo[:12], "questions": collect("question")[:10], "caveats": caveats,
        "generated": datetime.now(ZoneInfo("Europe/Moscow")),
    }


# ----- Рекомендации -----

def recommendations(conn: psycopg.Connection, settings: Settings, f: Filters, pf: dict | None = None) -> list:
    """Что сделать, чтобы росли трафик и заявки, — по данным месяца (правила — insights.recommend)."""
    m, _ = _site_basics(conn, f)
    total, conv = m.get("visits") or 0, float(m.get("conversion_pct") or 0)

    def rows(slice_: str) -> list[dict]:
        return q.slice_rows(conn, f.counter_id, f.audience, slice_, f.month)

    goals = q.goals(conn, f.counter_id, f.audience, f.month)
    content = safe("Содержание сайта (404, поиск по сайту)", lambda: content_pages(conn, f, total), {})
    data = {
        "total": total, "conv": conv, "leads": m.get("leads") or 0,
        "pf": pf or safe("ПФ и риски", lambda: pf_page(conn, settings, f)),
        "domain": (f.site.get("site") or "").removeprefix("www."),
        "nf": content.get("nf"), "not_found": content.get("not_found", []),
        "not_found_from": content.get("not_found_from", []), "site_search": content.get("site_search", []),
        "shop": safe("Интернет-магазин", lambda: shop(conn, f, goals)),
        **{s: [r for r in rows(s) if not ins.is_undefined(r)] if s in SUBSOURCE else rows(s)
           for s in ("source", "direct_campaign", "direct_phrase", "landing_section", "device", "visit_number",
                     "country")},
    }
    sales = safe("Продажи (Битрикс24 и 1С)", lambda: sales_page(conn, settings, f), NO_SALES)  # по основному сайту
    email = safe("E-mail", lambda: email_data(conn, settings, f, light=True), NO_EMAIL)
    recs = ins.recommend(data) + ins.crm_recommend(sales["stats"]) + ins.email_recommend(
        email["stats"], email.get("campaigns", []), email.get("mail"))
    return sorted(recs, key=lambda r: r.priority)


def recommendations_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    return {"items": recommendations(conn, settings, f), "priorities": ins.PRIORITIES}


# ----- Продажи: Битрикс24 и 1С -----

def crm_stats(conn: psycopg.Connection, month: date) -> dict | None:
    forms, calls = q.crm_form_leads(conn, month), q.crm_call_leads(conn, month)
    if not forms and not calls:
        return None
    return ins.crm_stats(forms, calls, q.crm_call_orders(conn, month))


def _crm_tiles(f: Filters, s: dict, prev: dict | None) -> list[Tile]:
    """Только новые клиенты: заказы действующих в продажи не входят."""
    def tile(label, value, key, note=""):
        was = prev.get(key) if prev else None
        return Tile(label, value, delta(s[key], was, "pct") if was else None, note)

    unprocessed = s["forms_unprocessed"] + s["calls_unprocessed"]
    return [
        tile("Лиды в Битрикс24", fmt_int(s["leads_total"]), "leads_total",
             f"с сайта {fmt_int(s['forms'])}, звонков {fmt_int(s['calls'])}; целевых {fmt_int(s['target_total'])}"),
        tile("Новые клиенты с заказом", fmt_int(s["clients_total"]), "clients_total",
             f"с сайта {s['forms_in_1c']}, со звонков {s['clients_total'] - s['forms_in_1c']}"),
        tile("Заказы новых клиентов, ₽", fmt_int(s["amount_total"]), "amount_total",
             f"{plural(s['orders_total'], ins.ORDERS)}, закрыто на {fmt_int(s['closed_total'])} ₽"),
        tile("Пропущенные звонки", fmt_int(s["calls_missed"]), "calls_missed",
             f"{fmt_pct(ins._share(s['calls_missed'], s['calls']))} входящих"),
        Tile("Не разобрано лидов", fmt_int(unprocessed), None,
             f"звонков {s['calls_unprocessed']}, с сайта {s['forms_unprocessed']}"),
    ]


def sales_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    """Продажи по выгрузкам Битрикс24 и 1С за месяц: от заявки до заказа, звонки по менеджерам и линиям.
    За один запрос считается один раз."""
    return _memoized(("sales", f.counter_id, f.audience, f.month), lambda: _sales_page(conn, settings, f))


def _sales_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    primary = not settings.metrika_counters or f.counter_id == settings.metrika_counters[0]
    s = crm_stats(conn, f.month) if primary else None
    if s is None:
        return {"stats": None, "folder": settings.imports_dir, "primary": primary,
                "shipments": safe("Отгрузки 1С", lambda: crm_raw.shipments(conn, f.month)) if primary else None}
    prev = crm_stats(conn, f.prev)
    m, _ = _site_basics(conn, f)
    calls = q.crm_call_leads(conn, f.month)

    def group(key: str) -> list[dict]:
        out: dict[str, dict] = {}
        for r in calls:
            g = out.setdefault(r[key] or "—", {"name": r[key] or "—", "leads": 0, "missed": 0, "unprocessed": 0,
                                               "to_deal": 0, "nontarget": 0})
            g["leads"] += 1
            g["missed"] += r["call_type"] == ins.MISSED
            g["unprocessed"] += r["stage"] in ins.UNPROCESSED_STAGES
            g["to_deal"] += r["stage"] in ins.TO_DEAL_STAGES
            g["nontarget"] += r["stage"] in ins.NONTARGET_STAGES
        return sorted(out.values(), key=lambda g: -g["leads"])

    funnel = ins.crm_funnel(s, m.get("visits"), m.get("leads"))
    summary_rows = ins.crm_summary_rows(s)
    findings = ins.crm_findings(s, prev, m.get("leads"))
    return {
        "raw": crm_raw.is_raw(conn, f.month), "window": crm_raw.WINDOW_DAYS,
        "shipments": safe("Отгрузки 1С", lambda: crm_raw.shipments(conn, f.month)),
        "stats": s, "tiles": _crm_tiles(f, s, prev), "funnel": funnel, "summary_rows": summary_rows,
        "managers": group("responsible")[:25], "lines": group("line")[:15],
        "orders": [o for o in q.crm_call_orders(conn, f.month) if o["category"] == "new"],
        "form_orders": {no for r in q.crm_form_leads(conn, f.month) for no in (r["order_nos"] or [])},
        "files": q.crm_files(conn, f.month),
        "summary": ins.summarize(findings), "findings": findings, "folder": settings.imports_dir,
    }


# ----- Ключи -----

KEYWORD_PAGE = 100


def _int_or_none(v) -> int | None:
    try:
        return int(str(v).replace(" ", "")) if v not in (None, "") else None
    except ValueError:
        return None


def _float_or_none(v) -> float | None:
    try:
        return float(str(v).replace(",", ".")) if v not in (None, "") else None
    except ValueError:
        return None


def keyword_filters(params: dict, days: dict | None) -> dict:
    """Фильтры таблицы ключей из адреса страницы; период по умолчанию — последние 14 дней с данными."""
    last = days["last"] if days and days["last"] else date.today()
    first = days["first"] if days and days["first"] else last
    d2 = parse_day(params.get("d2")) or last
    d1 = parse_day(params.get("d1")) or max(first, d2 - timedelta(days=13))
    if d1 > d2:
        d1, d2 = d2, d1
    sort = params.get("sort") if params.get("sort") in q.KEYWORD_SORTS else "frequency"
    return {
        "d1": d1, "d2": d2, "search": (params.get("search") or "").strip(),
        "scope": "all" if params.get("scope") == "all" else "keys",
        "rabbit": params.get("rabbit") if params.get("rabbit") in ("yes", "no") else "",
        "min_freq": _int_or_none(params.get("min_freq")), "max_freq": _int_or_none(params.get("max_freq")),
        "min_shows": _int_or_none(params.get("min_shows")),
        "ctr_min": _float_or_none(params.get("ctr_min")), "ctr_max": _float_or_none(params.get("ctr_max")),
        "sort": sort, "dir": "asc" if params.get("dir") == "asc" else "desc",
        "page": max(1, _int_or_none(params.get("page")) or 1),
    }


def parse_day(value: str | None) -> date | None:
    try:
        return date.fromisoformat(value) if value else None
    except ValueError:
        return None


def _keyword_rows(conn: psycopg.Connection, f: Filters, kf: dict, limit: int | None, offset: int = 0):
    host_id = q.host_for_site(conn, f.counter_id)
    project = (f.site.get("site") or "").removeprefix("www.")
    return q.keywords(conn, host_id, project, kf["d1"], kf["d2"], search=kf["search"],
                      scope="all" if kf["scope"] == "all" else "semantics", min_freq=kf["min_freq"],
                      max_freq=kf["max_freq"], min_shows=kf["min_shows"], ctr_min=kf["ctr_min"], ctr_max=kf["ctr_max"],
                      rabbit=kf["rabbit"], sort=kf["sort"], desc=kf["dir"] == "desc", limit=limit, offset=offset)


def keywords_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    host_id = q.host_for_site(conn, f.counter_id)
    if not host_id:
        return {"host": None}
    days = q.query_days(conn, host_id)
    kf = keyword_filters(params or {}, days)
    rows, total = _keyword_rows(conn, f, kf, KEYWORD_PAGE, (kf["page"] - 1) * KEYWORD_PAGE)
    project = (f.site.get("site") or "").removeprefix("www.")
    base = {k: v for k, v in kf.items() if k not in ("page",) and v not in (None, "")}
    base["site"] = f.counter_id
    return {
        "host": host_id, "kf": kf, "rows": rows, "total": total, "days": days,
        "pages": (total + KEYWORD_PAGE - 1) // KEYWORD_PAGE, "base": base,
        "coverage": q.keyword_coverage(conn, host_id, project, kf["d1"], kf["d2"]),
        "sheet_dates": q.semantic_dates(conn), "sorts": q.KEYWORD_SORTS,
    }


def keywords_csv(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict) -> str:
    """Таблица ключей с текущими фильтрами целиком — CSV для Excel (точка с запятой, BOM)."""
    host_id = q.host_for_site(conn, f.counter_id)
    kf = keyword_filters(params, q.query_days(conn, host_id) if host_id else None)
    rows, _ = _keyword_rows(conn, f, kf, None) if host_id else ([], 0)
    buf = io.StringIO()
    out = csv.writer(buf, delimiter=";")
    out.writerow(["Фраза", "Частотность (год)", "В семантике", "Показы", "Клики", "CTR, %", "Средняя позиция",
                  "Дней с показами", "Спрос (Вебмастер)", "Позиция Яндекс (таблица)", "Позиция Google (таблица)",
                  "В проекте RabbitSeo", "Позиция RabbitSeo", f"Период: {kf['d1']:%d.%m.%Y}–{kf['d2']:%d.%m.%Y}"])
    for r in rows:
        out.writerow([r["phrase"], r["frequency"], "да" if r["in_semantics"] else "", r["shows"], r["clicks"],
                      str(r["ctr"]).replace(".", ",") if r["ctr"] is not None else "",
                      str(r["position"]).replace(".", ",") if r["position"] is not None else "", r["days"], r["demand"],
                      r["pos_yandex"], r["pos_google"], "да" if r["in_rabbit"] else "", r["rabbit_position"]])
    return "\ufeff" + buf.getvalue()


def keyword_detail(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    from analytics.sources.semantics import normalize

    params = params or {}
    host_id = q.host_for_site(conn, f.counter_id)
    norm = normalize(params.get("k") or "")
    days = q.query_days(conn, host_id) if host_id else None
    kf = keyword_filters(params, days)
    project = (f.site.get("site") or "").removeprefix("www.")
    daily = q.keyword_days(conn, host_id, norm, kf["d1"], kf["d2"]) if host_id and norm else []
    for d in daily:
        d["ctr"] = round(100.0 * d["clicks"] / d["shows"], 1) if d["shows"] else None
    charts = {}
    if daily:
        charts["kw_daily"] = chart("bar", [d["date"].strftime("%d.%m") for d in daily],
                                   [("Показы", [d["shows"] for d in daily]), ("Клики", [d["clicks"] for d in daily])])
    return {"norm": norm, "kf": kf, "daily": daily, "charts": charts,
            "positions": q.keyword_positions(conn, norm, project), "days": days,
            "back": {k: v for k, v in params.items() if k != "k"}}


# ----- Ассистент SEO -----

SEO_ROWS = 100
SEO_SORTS = {"demand": "Спрос", "imp": "Показы", "pos": "Позиция", "phrase": "Фраза"}
SEO_MESSAGES = {
    "added": "Взято в продвижение: {n}. План по ним — в «Продвигаемые ключи» и в рекомендациях «Сейчас».",
    "removed": "Снято с продвижения: {n}. История по ключу сохранена.",
    "done": "Отмечено как внедрённое. Результат ассистент оценит через 3 недели (неделя на переиндексацию + 2 недели данных).",
    "dismissed": "Рекомендация отложена — решение владельца. Она в архиве с датой.",
    "reopened": "Рекомендация снова в работе.",
    "busy": "Такая рекомендация уже открыта новым отчётом.",
    "run": "Отчёт пересчитан по последним данным.",
    "nothing": "Ничего не выбрано.",
    "serp_requested": "Запрос отправлен: сборщик выполнит его в течение 15 минут (сама задача в Arsenkin — от минут до часа).",
    "serp_busy": "Такой запрос уже ждёт выполнения.",
}


def _seo_primary(settings: Settings, f: Filters) -> bool:
    """Таблица семантики — общая, она про основной сайт (первый счётчик в настройках)."""
    return not settings.metrika_counters or f.counter_id == settings.metrika_counters[0]


def seo_run(conn: psycopg.Connection, settings: Settings, f: Filters, host_id: str, reason: str) -> int:
    return seo.run(conn, host_id, _brand_words(settings, seo.project_of(host_id)), _seo_primary(settings, f), reason)


def seo_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    """Ассистент SEO: ситуация, продвигаемые ключи с планом, рекомендации (датированные), результаты внедрённого,
    выбор ключей и архив. По последним данным, независимо от выбранного месяца."""
    params = params or {}
    host_id = q.host_for_site(conn, f.counter_id)
    if not host_id:
        return {"host": None}
    project = seo.project_of(host_id)
    words = _brand_words(settings, project)
    if not seo.reports(conn, host_id, 1) and q.query_days(conn, host_id).get("last"):
        safe("Первый отчёт ассистента", lambda: seo_run(conn, settings, f, host_id, "первое открытие раздела"))
    snap = safe("Данные по ключам", lambda: seo.collect(conn, host_id, _seo_primary(settings, f)))
    live = safe("Разбор ключей", lambda: seo.analyze(snap, words)[0], []) if snap else []
    lanes: dict[str, list[str]] = defaultdict(list)
    for r in live:
        if seo.LANES[r.lane] not in lanes[r.norm]:
            lanes[r.norm].append(seo.LANES[r.lane])
    history = seo.reports(conn, host_id)
    open_recs = seo.recs(conn, host_id, ("open",))
    done = seo.recs(conn, host_id, ("done",))
    for r in done:
        r["impact"] = safe(f"Результат: {r['title']}", lambda r=r: seo.impact(
            conn, host_id, r["norm"], r["page"], r["done_on"] or r["status_at"].date(), project))
    focus = []
    for x in seo.focus_keys(conn, host_id):
        k = snap.keys.get(x["norm"]) if snap else None
        focus.append({**x, "key": k, "lanes": lanes.get(x["norm"], []),
                      "plan": [r for r in open_recs if r["norm"] == x["norm"]],
                      "progress": safe(f"Продвижение «{x['phrase']}»", lambda x=x: seo.progress(
                          conn, host_id, x["norm"], x["added_at"], project))})
    groups = [(key, title, [r for r in open_recs if r["priority"] == key]) for key, title in seo.PRIORITIES.items()]
    pick = _seo_candidates(snap, lanes, params) if snap else {"rows": [], "total": 0, "pages": 0}
    message = SEO_MESSAGES.get(params.get("msg") or "", "")
    return {
        "host": host_id, "project": project, "snap": snap, "report": history[0] if history else None,
        "history": history, "groups": groups, "open_count": len(open_recs), "done": done, "focus": focus,
        "archive": seo.recs(conn, host_id, ("stale", "dismissed")), "pick": pick, "lane_names": seo.LANES,
        "tracks": seo.TRACKS, "sorts": SEO_SORTS, "today": f.today,
        "removed": [x for x in seo.focus_keys(conn, host_id, with_removed=True) if x["removed_at"]],
        "message": message.format(n=params.get("n") or "") if message else "",
        "serp": safe("Выдача (Arsenkin)", lambda: serp_block(conn, settings, f, project), None),
    }


def serp_block(conn: psycopg.Connection, settings: Settings, f: Filters, project: str) -> dict:
    """Выдача по ключам (Arsenkin): итог последнего съёма, кто чаще всего в ТОП-10, запросы по кнопкам."""
    primary = _seo_primary(settings, f)
    clusters = conn.execute("SELECT created_at, queries, clusters FROM serp_cluster_runs ORDER BY created_at DESC "
                            "LIMIT 1").fetchone()
    return {"configured": bool(settings.arsenkin_token), "primary": primary,
            "status": serp.status(conn, project) if primary else {},
            "domains": serp.top_domains(conn, "yandex", 15) if primary else [],
            "requests": serp.requests_log(conn, 6), "kinds": serp.REQUEST_KINDS, "kind_names": serp.KIND_NAMES,
            "clusters": clusters, "keys_limit": settings.arsenkin_keys, "depth": settings.arsenkin_depth,
            "schedule": settings.arsenkin_schedule, "scopes": serp.SCOPES,
            "google_region": settings.arsenkin_region_google,
            "preview": {scope: len(serp.choose_keys(conn, q.host_for_site(conn, f.counter_id), settings.arsenkin_keys, scope))
                        for scope in serp.SCOPES} if primary else {},
            "known": {seo_domain(c["site"]) for c in competitors.active(conn) if c["site"]}, "project": project}


def seo_domain(site: str) -> str:
    from analytics.sources.arsenkin import domain
    return domain(site)


def _seo_candidates(snap: seo.Snapshot, lanes: dict[str, list[str]], params: dict) -> dict:
    """Ключи для выбора: запросы Вебмастера с показами, семантика, RabbitSeo — с фильтрами и листанием."""
    search = seo.normalize(params.get("q") or "")
    lane = params.get("lane") or ""
    src = params.get("src") or "tracked"
    sort = params.get("sort") if params.get("sort") in SEO_SORTS else "demand"
    rows = []
    for k in snap.keys.values():
        if k.imp == 0 and k.imp_prev == 0 and not k.tracked:
            continue
        if src == "tracked" and not (k.tracked or k.imp >= seo.MIN_IMP):
            continue
        if search and search not in k.norm:
            continue
        mine = lanes.get(k.norm, [])
        if lane and seo.LANES.get(lane) not in mine:
            continue
        demand, source = k.demand
        rows.append({"phrase": k.phrase, "norm": k.norm, "demand": demand, "source": source, "imp": k.imp,
                     "clicks": k.clicks, "ctr": k.ctr, "pos": k.pos, "rabbit": k.rabbit_pos, "page": k.page,
                     "path": seo._path(k.page) if k.page else "", "lanes": mine, "focus": k.focus,
                     "position": k.position,
                     "serp_yandex": (k.serp.get("yandex") or {}), "serp_google": (k.serp.get("google") or {})})
    keyfunc = {"demand": lambda r: (-(r["demand"] or 0), -r["imp"]), "imp": lambda r: (-r["imp"], r["phrase"]),
               "pos": lambda r: (r["position"] if r["position"] is not None else 999, r["phrase"]),
               "phrase": lambda r: r["phrase"]}[sort]
    rows.sort(key=keyfunc)
    try:
        page = max(int(params.get("p") or 1), 1)
    except ValueError:
        page = 1
    total = len(rows)
    return {"rows": rows[(page - 1) * SEO_ROWS: page * SEO_ROWS], "total": total, "page": page,
            "pages": (total + SEO_ROWS - 1) // SEO_ROWS, "q": params.get("q") or "", "lane": lane, "src": src,
            "sort": sort}


def seo_action(conn: psycopg.Connection, settings: Settings, f: Filters, form: dict[str, list[str]]) -> tuple[str, int, str]:
    """Кнопки страницы ассистента. Возвращает код сообщения, число и якорь, куда вернуться."""
    host_id = q.host_for_site(conn, f.counter_id)
    if not host_id:
        return "nothing", 0, ""

    def first(name: str) -> str:
        return (form.get(name) or [""])[0].strip()

    action = first("action")
    if action in ("focus_add", "focus_remove"):
        phrases = [x for x in form.get("k", []) if x.strip()]
        if not phrases:
            return "nothing", 0, "pick"
        target = int(first("target")) if first("target") in ("1", "3", "5", "10") else 3
        n = seo.set_focus(conn, host_id, phrases, action == "focus_add", target)
        seo_run(conn, settings, f, host_id, "выбор продвигаемых ключей")  # план по новым ключам — сразу
        return ("added" if action == "focus_add" else "removed"), n, "focus"
    if action in ("rec_done", "rec_dismiss", "rec_reopen"):
        try:
            rec_id = int(first("rec"))
        except ValueError:
            return "nothing", 0, "recs"
        try:
            done_on = date.fromisoformat(first("done_on")) if first("done_on") else f.today
        except ValueError:
            done_on = f.today
        status = {"rec_done": "done", "rec_dismiss": "dismissed", "rec_reopen": "open"}[action]
        ok = seo.set_status(conn, host_id, rec_id, status, min(done_on, f.today), first("note"))
        code = {"done": "done", "dismissed": "dismissed", "open": "reopened"}[status] if ok else "busy"
        return code, 1, "results" if status == "done" else "recs"
    if action == "run":
        seo_run(conn, settings, f, host_id, "пересчёт вручную")
        return "run", 0, "report"
    if action in ("serp_top", "serp_highlights", "serp_clustering"):
        kind = action.removeprefix("serp_")
        params = serp.top_params({k: first(k) for k in ("keys", "depth", "google", "scope")}, settings.arsenkin_keys,
                                 settings.arsenkin_depth) if kind == "top" else None
        return ("serp_requested" if serp.request(conn, kind, params) else "serp_busy"), 0, "serp"
    return "nothing", 0, ""


# ----- Стратегия -----

STRATEGY_YEAR = 2027
STRATEGY_MESSAGES = {
    "added": "Добавлено.", "saved": "Сохранено.", "deleted": "Удалено — вернуть можно внизу страницы, в «Удалённое».",
    "restored": "Возвращено.", "copied": "KPI скопированы: {n} пунктов.", "nothing": "Ничего не изменилось.",
}


def _strategy_year(conn: psycopg.Connection, params: dict) -> tuple[int, list[int]]:
    years = sorted({STRATEGY_YEAR} | {y for (y,) in conn.execute("SELECT DISTINCT year FROM strategy_items")})
    y = params.get("y") or ""
    return (int(y) if y.isdigit() and int(y) in years else STRATEGY_YEAR), years


def _lines(text: str | None) -> list[str]:
    return [x.strip() for x in (text or "").splitlines() if x.strip()]


def metric_context(conn: psycopg.Connection, settings: Settings, f: Filters, audience: str = "humans") -> dict:
    """Что нужно показателям strategy.METRICS: счётчик сайта, хост Вебмастера, проект позиций, регион Вордстата, Карты."""
    host = q.host_for_site(conn, f.counter_id)
    try:
        region = load_keywords(settings.wordstat_keywords_path).regions.get(f.site.get("site") or "")
    except (FileNotFoundError, tomllib.TOMLDecodeError):
        region = None
    return {"counter_id": f.counter_id, "audience": audience, "host_id": host,
            "project": seo.project_of(host) if host else None, "region_id": region.id if region else None,
            "maps": settings.metrika_maps_counters}


def strategy_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    """Стратегия на год: цели, каналы с числовыми целями по кварталам (факт — из данных), KPI на квартал и год."""
    params = params or {}
    year, years = _strategy_year(conn, params)
    strategy.seed(conn, year)
    strategy.seed_addons(conn, year)
    all_items = strategy.items(conn, year)
    children: dict[int | None, list[dict]] = defaultdict(list)
    for it in all_items:
        children[it["parent_id"]].append(it)
    ctx = metric_context(conn, settings, f)
    channels = []
    for ch in (i for i in all_items if i["kind"] == "channel"):
        kids = children[ch["item_id"]]
        channels.append({
            **ch, "fields": [x for x in kids if x["kind"] == "field"],
            "metrics": safe(f"Цели канала «{ch['title']}»", lambda kids=kids: strategy.metric_rows(
                conn, year, [x for x in kids if x["kind"] == "metric"], ctx, f.today), []),
            "goal_lines": _lines(ch["body"].get("goal")), "action_lines": _lines(ch["body"].get("actions")),
            "how_lines": _lines(ch["body"].get("how")),
        })
    current = f"q{(f.today.month - 1) // 3 + 1}" if f.today.year == year else "q1"
    period = params.get("period") if params.get("period") in strategy.PERIODS else current
    blocks = [{**b, "rows": children[b["item_id"]]} for b in all_items
              if b["kind"] == "kpi_block" and b["body"].get("period") == period]
    counts = defaultdict(int)
    for b in all_items:
        if b["kind"] == "kpi_block":
            counts[b["body"].get("period")] += 1
    deleted = strategy.items(conn, year, deleted=True)
    message = STRATEGY_MESSAGES.get(params.get("msg") or "", "")
    return {
        "year": year, "years": years, "goals": [i for i in all_items if i["kind"] == "goal"], "channels": channels,
        "period": period, "periods": strategy.PERIODS, "period_counts": counts, "blocks": blocks,
        "kpi_total": strategy.kpi_summary(blocks), "metrics_catalog": strategy.METRICS, "quarters": strategy.QUARTERS,
        "deleted": [d for d in deleted if d["parent_id"] is None or d["parent_id"] not in {x["item_id"] for x in deleted}],
        "message": message.format(n=params.get("n") or "") if message else "",
    }


def strategy_action(conn: psycopg.Connection, settings: Settings, f: Filters,
                    form: dict[str, list[str]]) -> tuple[str, int, str, dict]:
    """Кнопки страницы «Стратегия». Возвращает код сообщения, число, якорь и параметры адреса."""
    def first(name: str) -> str:
        return (form.get(name) or [""])[0]

    year, _ = _strategy_year(conn, {"y": first("y")})
    period = first("period") if first("period") in strategy.PERIODS else ""
    back = {"y": year, "period": period or None}
    action = first("action")
    item = int(first("item")) if first("item").isdigit() else None
    values = {k: v[0] for k, v in form.items() if k not in ("action", "item", "site", "y", "kind", "parent")}
    if action == "add":
        kind = first("kind")
        if kind not in strategy.KINDS or not (first("title").strip() or kind in ("field", "metric", "kpi_item")):
            return "nothing", 0, "", back
        parent = int(first("parent")) if first("parent").isdigit() else None
        body = {k: v.strip() for k, v in values.items() if k in strategy.FIELDS[kind]}
        if kind == "kpi_block":
            body["period"] = period or "q1"
        if kind == "metric" and body.get("metric") in strategy.METRICS:
            spec = strategy.METRICS[body["metric"]]
            body.setdefault("unit", spec.unit)
            body["unit"] = body["unit"] or spec.unit
            body.setdefault("direction", spec.direction)
        title = first("title").strip() or (strategy.METRICS[body["metric"]].title if kind == "metric"
                                           and body.get("metric") in strategy.METRICS else "Без названия")
        try:
            new_id = strategy.add(conn, year, kind, title, parent, body)
        except ValueError:
            return "nothing", 0, "", back
        return "added", 1, f"item-{parent or new_id}", back
    if action == "save" and item:
        return ("saved" if strategy.save(conn, item, values) else "nothing"), 1, f"item-{item}", back
    if action in ("delete", "restore") and item:
        strategy.delete(conn, item, restore=action == "restore")
        return ("restored" if action == "restore" else "deleted"), 1, "", back
    if action == "copy" and period and first("source") in strategy.PERIODS and first("source") != period:
        n = strategy.copy_period(conn, year, first("source"), period)
        return "copied", n, "kpi", back
    return "nothing", 0, "", back


# ----- Конкуренты -----

COMPETITOR_MESSAGES = {
    "added": "Конкурент добавлен. Первую проверку сборщик сделает в течение 15 минут.",
    "saved": "Сохранено.", "removed": "Конкурент снят с отслеживания — история осталась, вернуть можно внизу.",
    "restored": "Конкурент снова отслеживается.", "page_added": "Страница добавлена — её снимут при следующей проверке.",
    "page_removed": "Страница больше не отслеживается.",
    "requested": "Проверка запрошена: сборщик выполнит её в течение 15 минут, обновите страницу позже.",
    "nothing": "Ничего не изменилось.",
}
MENTION_SOURCES = {"yandex": "Яндекс", "google_news": "Google Новости", "bing": "Bing"}


def competitors_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    """Конкуренты: лента изменений их сайтов, новые страницы, упоминания, спрос на бренд. По последним данным."""
    params = params or {}
    rows = competitors.overview(conn, f.today)
    for c in rows:
        if c["removed_at"] is None:
            cid = c["competitor_id"]
            c["pages_list"] = safe(f"Страницы «{c['name']}»", lambda cid=cid: competitors.pages(conn, cid), [])
            c["changes_list"] = safe(f"Изменения «{c['name']}»", lambda cid=cid: competitors.changes(conn, cid, 40), [])
            c["mentions_list"] = safe(f"Упоминания «{c['name']}»", lambda cid=cid: competitors.mentions(conn, cid), [])
            c["new_urls"] = safe(f"Новые страницы «{c['name']}»", lambda cid=cid: competitors.new_urls(conn, cid, f.today), [])
    message = COMPETITOR_MESSAGES.get(params.get("msg") or "", "")
    active = [c for c in rows if c["removed_at"] is None]
    vis = safe("Видимость в выдаче", lambda: serp.visibility(conn, [seo_domain(c["site"]) for c in active if c["site"]]), {})
    for c in active:
        c["serp"] = vis.get(seo_domain(c["site"])) if c["site"] else None
    return {"competitors": active,
            "removed": [c for c in rows if c["removed_at"] is not None],
            "feed": safe("Лента изменений", lambda: competitors.changes(conn, None, 60), []),
            "sources": MENTION_SOURCES, "wordstat": bool(settings.wordstat_folder_id), "message": message,
            "source_status": safe("Источники упоминаний", lambda: competitors.sources_status(conn), [])}


def competitors_action(conn: psycopg.Connection, settings: Settings, f: Filters,
                       form: dict[str, list[str]]) -> tuple[str, int, str, dict]:
    def first(name: str) -> str:
        return (form.get(name) or [""])[0].strip()

    action = first("action")
    cid = int(first("competitor")) if first("competitor").isdigit() else None
    if action == "add" and first("name"):
        new = competitors.add(conn, first("name"), first("domain"), first("aliases"), first("note"))
        return "added", 1, f"c-{new}", {}
    if action == "save" and cid and first("name"):
        competitors.update(conn, cid, first("name"), first("domain"), first("aliases"), first("note"))
        return "saved", 1, f"c-{cid}", {}
    if action in ("remove", "restore") and cid:
        competitors.remove(conn, cid, restore=action == "restore")
        return ("restored" if action == "restore" else "removed"), 1, "", {}
    if action == "page_add" and cid and first("url"):
        competitors.add_page(conn, cid, first("url"))
        competitors.request_check(conn, cid)
        return "page_added", 1, f"c-{cid}", {}
    if action == "page_remove" and first("page").isdigit():
        competitors.remove_page(conn, int(first("page")))
        return "page_removed", 1, f"c-{cid}" if cid else "", {}
    if action == "check":
        competitors.request_check(conn, cid)
        return "requested", 1, f"c-{cid}" if cid else "", {}
    return "nothing", 0, "", {}


# ----- Разработка (WEEEK) -----

DEV_MESSAGES = {"requested": "Обновление запрошено: сборщик заберёт задачи из WEEEK в течение 15 минут.",
                "busy": "Обновление уже ждёт сборщика."}


def dev_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    """Задачи разработчика по сайтам: сейчас по этапам, за выбранный месяц, динамика по месяцам."""
    params = params or {}
    st = dev.status(conn)
    charts = {}
    trend = safe("Динамика по месяцам", lambda: dev.trend(conn, f.month), []) if st else []
    while len(trend) > 3 and not (trend[0]["created"] or trend[0]["done"] or trend[0]["open_end"]):
        trend = trend[1:]  # месяцы до первой задачи на доске
    if trend:
        labels = [month_short(r["month"]) for r in trend]
        charts["dev_trend"] = chart("bar", labels, [("Поставлено", [r["created"] for r in trend]),
                                                    ("Закрыто", [r["done"] for r in trend])], selected=month_short(f.month))
        charts["dev_open"] = chart("line", labels, [("Открыто на конец месяца", [r["open_end"] for r in trend])],
                                   selected=month_short(f.month))
    message = DEV_MESSAGES.get(params.get("msg") or "", "")
    return {"configured": bool(settings.weeek_token), "status": st, "project": settings.weeek_project,
            "board": settings.weeek_board, "stages": dev.STAGES, "open_stages": dev.OPEN_STAGES,
            "now": safe("Сейчас на доске", lambda: dev.board_now(conn, f.today), None) if st else None,
            "month": safe("За месяц", lambda: dev.month_report(conn, f.month), None) if st else None,
            "charts": charts, "last_run": dev.last_request(conn), "pending": dev.pending(conn), "message": message}


# ----- Загрузка файлов -----

UPLOAD_MESSAGES = {"empty": "Файлы не выбраны — нажмите «Выбрать файлы» и отметьте один или несколько."}


def upload_page(conn: psycopg.Connection, settings: Settings, f: Filters | None, params: dict | None = None) -> dict:
    """Загрузка выгрузок: форма, итог последней загрузки по каждому файлу и чек-лист месяца — чего хватает."""
    params = params or {}
    today = f.today if f else date.today()
    month = f.month if f else shift_month(today.replace(day=1), -1)
    run_id = params.get("run") or ""
    run = safe("Итог загрузки", lambda: uploads.run_result(conn, int(run_id)), None) if run_id.isdigit() else None
    return {"targets": uploads.TARGETS, "run": run, "check_month": month,
            "checklist": safe("Чек-лист месяца", lambda: month_checklist(conn, month), []),
            "folder": settings.imports_dir, "max_mb": uploads.MAX_FILE // 1024 // 1024, "max_files": uploads.MAX_FILES,
            "message": UPLOAD_MESSAGES.get(params.get("msg") or "", ""), "kind_names": KIND_LABELS}


KIND_LABELS = {"orders": "заказы 1С", "b24_leads": "лиды Битрикс24", "companies": "компании Битрикс24",
               "forms": "сводка: лиды с сайта → 1С", "calls": "сводка: входящие звонки", "mailing_items": "позиции рассылок",
               "staff": "сотрудники", "staff_hidden": "сотрудники", "semantics": "таблица семантики", "serp": "Arsenkin",
               "dzen": "Дзен Студия", "unknown": "не распознан"}


def month_checklist(conn: psycopg.Connection, month: date) -> list[dict]:
    """Что есть за месяц после загрузок: заказы и отгрузки 1С, лиды сайта и звонков, воронка, компании, рассылки."""
    nxt = shift_month(month, 1)

    def one(sql: str, args=()):
        return conn.execute(sql, args).fetchone()

    def item(title, ok, value, hint, optional=False):
        return {"title": title, "ok": bool(ok), "value": value, "hint": hint, "optional": optional}

    n_orders, amount = one("SELECT count(*), coalesce(sum(amount), 0) FROM orders_1c WHERE order_date >= %s "
                           "AND order_date < %s AND coalesce(status, '') !~* '(отмен|аннул)'", (month, nxt))
    ship = crm_raw.shipments(conn, month)
    form_n, call_n = one("SELECT count(*) FILTER (WHERE channel = 'form'), count(*) FILTER (WHERE channel = 'call') "
                         "FROM b24_leads WHERE month = %s", (month,))
    leads = {"form": form_n, "call": call_n}
    forms_sum = one("SELECT count(*) FROM crm_form_leads WHERE month = %s AND origin = 'summary'", (month,))[0]
    calls_sum = one("SELECT count(*) FROM crm_call_leads WHERE month = %s AND origin = 'summary'", (month,))[0]
    s = crm_stats(conn, month)
    companies, comp_at = one("SELECT count(*), (SELECT max(imported_at) FROM crm_imports WHERE kind = 'companies') "
                             "FROM companies")
    mailings, items, possible = one("SELECT count(DISTINCT mailing), count(DISTINCT item_norm), count(DISTINCT item_norm) "
                                    "FILTER (WHERE possible) FROM mailing_items WHERE mailing_date >= %s "
                                    "AND mailing_date < %s", (month, nxt))
    staff = one("SELECT count(*) FROM staff")[0]
    full = n_orders >= crm_raw.MIN_MONTH_ORDERS
    if s:
        funnel_value = (f"новых клиентов с заказом {fmt_int(s['clients_total'])}, их заказы — {fmt_int(s['amount_total'])} ₽; "
                        + ("собрана дашбордом из выгрузок" if crm_raw.is_raw(conn, month) else "из готовой сводки"))
    elif leads.get("form") or leads.get("call"):
        funnel_value = (f"не построена: заказов 1С за месяц {fmt_int(n_orders)} — нужна выгрузка заказов месяца целиком "
                        f"(от {crm_raw.MIN_MONTH_ORDERS})" if not full else "не построена — проверьте «Данные»")
    else:
        funnel_value = "нет лидов за месяц"
    return [
        item("Заказы 1С за месяц", n_orders, f"{fmt_int(n_orders)} заказов на {fmt_int(amount)} ₽"
             + ("" if full or not n_orders else " — похоже, не все заказы месяца"),
             "Выгрузка заказов 1С за месяц: номер, дата, сумма, статус, клиент, почта, телефон, номенклатура. С колонками "
             "«Сумма отгрузки», «% отгрузки» — отгрузки; «Рассылка», «Возможная рассылка» — товары из рассылок."),
        item("Отгрузки 1С", ship, f"{fmt_int(ship['amount'])} ₽, из них по заказам прошлых месяцев "
             f"{fmt_int(ship['prev_amount'])} ₽" if ship else "нет",
             "Колонка «Сумма отгрузки» в выгрузке заказов: отгружено в этом месяце, в том числе по заказам прошлых."),
        item("Лиды с сайта (Битрикс24)", leads.get("form") or forms_sum,
             f"{fmt_int(leads.get('form') or forms_sum)} лидов" + (" (сводка)" if forms_sum and not leads.get("form") else ""),
             "Выгрузка лидов Битрикс24 за месяц с источником «Веб-сайт» — со всеми колонками (ID, стадия, источник, дата "
             "создания, телефоны, почта, компания)."),
        item("Звонки (Битрикс24)", leads.get("call") or calls_sum,
             f"{fmt_int(leads.get('call') or calls_sum)} звонков" + (" (сводка)" if calls_sum and not leads.get("call") else ""),
             "Выгрузка лидов Битрикс24 за месяц с источником «Звонок» — со всеми колонками."),
        item("Воронка «лиды → заказы 1С»", s, funnel_value,
             "Строится сама по лидам и заказам месяца; заказ считается, если сделан в течение "
             f"{crm_raw.WINDOW_DAYS} дней после лида."),
        item("Компании Битрикс24", companies, f"{fmt_int(companies)} в справочнике"
             + (f", последний файл {comp_at.astimezone(ZoneInfo('Europe/Moscow')):%d.%m.%Y}" if comp_at else ""),
             "Выгрузка компаний Б24 (новые за месяц или все) со всеми колонками — с реквизитами (ИНН): по ним клиент 1С "
             "сводится с лидами и базой рассылок."),
        item("Позиции рассылок", mailings, f"{fmt_int(mailings)} рассылок, {fmt_int(items)} позиций"
             + (f" (из них «возможных» {fmt_int(possible)})" if possible else "") if mailings else "нет",
             "Колонки «Рассылка» и «Возможная рассылка (проверить цвет)» в выгрузке заказов; дата — в названии рассылки "
             "(«Рассылка 12.11 …») или по первому заказу с отметкой."),
        item("Сотрудники", staff, f"{fmt_int(staff)} в списке" if staff else "нет",
             "Список пользователей Битрикс24 (сотрудник, e-mail): письма сотрудникам не считаются откликом клиентов.",
             optional=True),
    ]


SMM_MESSAGES = {"requested": "Обновление запрошено: сборщик заберёт данные соцсетей в течение 15 минут.",
                "busy": "Обновление уже ждёт сборщика.", "followers": "Подписчики сохранены на сегодня.",
                "bad_followers": "Подписчики — целое число, например 1250."}


def smm_page(conn: psycopg.Connection, settings: Settings, f: Filters, params: dict | None = None) -> dict:
    """Соцсети: подписчики и прирост за месяц, публикации и просмотры, лучшие публикации, переходы на сайт, динамика."""
    params = params or {}
    d1 = f.month
    d2 = min(shift_month(d1, 1) - timedelta(days=1), f.today)
    accs = smm.accounts(conn)
    change = smm.followers_change(conn, d1, d2)
    stats = smm.month_stats(conn, d1, d2)
    traffic = safe("Переходы из соцсетей", lambda: smm.site_traffic(conn, f.counter_id, f.audience,
                                                                     shift_month(d1, -11), d1), {})
    cards, shown = [], set()
    for a in accs:
        key = (a["network"], a["account_id"])
        site = traffic.get((d1, a["network"])) if a["network"] not in shown else None
        shown.add(a["network"])
        metrika = smm.metrika_month(conn, a["network"], a["account_id"], d1) if a["network"] == "dzen" else None
        pages = smm.top_pages(conn, a["network"], a["account_id"], d1) if metrika else []
        cards.append({**a, "label": smm.NETWORKS.get(a["network"], a["network"]), "metrika": metrika, "pages": pages,
                      "f": {"end": None, "change": None, "since": None, **(change.get(key) or {})},
                      "s": {**dict.fromkeys(("posts", "views", "avg_views", "er", "reach", "visitors", "subscribed",
                                             "unsubscribed", "reach_days")), **(stats.get(key) or {})},
                      "site": site})
    month_visits = sum(v["visits"] for (m, _), v in traffic.items() if m == d1)
    month_leads = sum(v["leads"] for (m, _), v in traffic.items() if m == d1)
    totals = {
        "followers": sum(c["f"].get("end") or 0 for c in cards) if any(c["f"].get("end") for c in cards) else None,
        "change": sum(c["f"]["change"] for c in cards if c["f"].get("change") is not None)
        if any(c["f"].get("change") is not None for c in cards) else None,
        "posts": sum(c["s"].get("posts") or 0 for c in cards),
        "views": sum(c["s"].get("views") or 0 for c in cards),
        "visits": month_visits if traffic else None, "leads": month_leads if traffic else None,
    }
    charts = {}
    rows = safe("Динамика соцсетей", lambda: smm.trend(conn, f.month), []) if accs else []
    while len(rows) > 3 and not any(rows[0]["followers"].values()) and not any(rows[0]["posts"].values()):
        rows = rows[1:]
    if rows:
        labels = [month_short(r["month"]) for r in rows]
        sel = month_short(f.month)
        # один набор сетей на всех графиках — у каждой сети везде свой цвет
        nets = [n for n in smm.NETWORKS if any(r["followers"].get(n) or r["posts"][n]
                                               or (traffic.get((r["month"], n)) or {}).get("visits") for r in rows)]
        if any(any(r["followers"].values()) or any(r["posts"].values()) for r in rows):
            charts["smm_followers"] = chart("line", labels, [(smm.NETWORKS[n], [r["followers"].get(n) for r in rows])
                                                             for n in nets], selected=sel)
            charts["smm_posts"] = chart("bar", labels, [(smm.NETWORKS[n], [r["posts"][n] for r in rows]) for n in nets],
                                        selected=sel)
            charts["smm_views"] = chart("bar", labels, [(smm.NETWORKS[n], [r["views"][n] for r in rows]) for n in nets],
                                        selected=sel)
        if any((traffic.get((r["month"], n)) or {}).get("visits") for r in rows for n in nets):
            charts["smm_site"] = chart("bar", labels, [(smm.NETWORKS[n], [(traffic.get((r["month"], n)) or {})
                                                                          .get("visits", 0) for r in rows])
                                                       for n in nets], selected=sel)
    vk_days = safe("ВКонтакте по дням", lambda: smm.daily(conn, "vk", d1, d2), [])
    if vk_days:
        charts["smm_vk_daily"] = chart("bar", [d["day"].strftime("%d.%m") for d in vk_days],
                                       [("Охват", [d["reach"] for d in vk_days]),
                                        ("Посетители", [d["visitors"] for d in vk_days])])
    have = {c["network"] for c in cards}
    return {"cards": cards, "missing": {k: (smm.NETWORKS[k], v) for k, v in smm.missing(settings).items()
                                        if k not in have},
            "waiting": [smm.NETWORKS[n] for n in smm.configured(settings) if n not in have],
            "dzen_metrika_wait": bool(settings.dzen_metrika_counter and "dzen" in smm.configured(settings)),
            "totals": totals, "top": safe("Лучшие публикации", lambda: smm.top_posts(conn, d1, d2), []),
            "charts": charts, "status": smm.status(conn), "last_run": smm.last_request(conn),
            "pending": smm.pending(conn), "message": SMM_MESSAGES.get(params.get("msg") or "", ""),
            "networks": smm.NETWORKS, "has_metrika": bool(f.counter_id)}


def smm_action(conn: psycopg.Connection, settings: Settings, f: Filters,
               form: dict[str, list[str]]) -> tuple[str, int, str, dict]:
    action = (form.get("action") or [""])[0]
    if action == "refresh":
        return ("requested" if smm.request(conn) else "busy"), 0, "", {}
    if action == "followers":
        value = (form.get("followers") or [""])[0].replace(" ", "").replace("\xa0", "")
        network, account = (form.get("network") or [""])[0], (form.get("account") or [""])[0]
        if not value.isdigit() or network not in smm.NETWORKS or not account:
            return "bad_followers", 0, "", {}
        smm.set_followers(conn, network, account, int(value), f.today)
        return "followers", 0, "", {}
    return "", 0, "", {}


def dev_action(conn: psycopg.Connection, settings: Settings, f: Filters,
               form: dict[str, list[str]]) -> tuple[str, int, str, dict]:
    if (form.get("action") or [""])[0] == "refresh":
        return ("requested" if dev.request(conn) else "busy"), 0, "", {}
    return "", 0, "", {}


# ----- E-mail -----

# Тяжёлые расчёты, которые нужны нескольким частям одной страницы (отчёт за месяц: «Главное», рекомендации, E-mail),
# считаются один раз за запрос.
_memo: ContextVar[dict | None] = ContextVar("page_memo", default=None)


@contextmanager
def request_memo():
    """На время построения одной страницы: email_data и sales_page с теми же фильтрами считаются один раз."""
    if _memo.get() is not None:
        yield
        return
    token = _memo.set({})
    try:
        yield
    finally:
        _memo.reset(token)


def _memoized(key: tuple, build):
    memo = _memo.get()
    if memo is None:
        return build()
    if key not in memo:
        memo[key] = build()
    return memo[key]


def email_data(conn: psycopg.Connection, settings: Settings, f: Filters, light: bool = False) -> dict:
    """Раздел E-mail. light — только то, что нужно рекомендациям (Обзор, «Рекомендации»): без списков получателей и
    без тяжёлых расчётов «рассылка → покупка товара из неё». За один запрос считается один раз (полный годится и
    вместо лёгкого)."""
    base = ("email", f.counter_id, f.audience, f.month)
    memo = _memo.get()
    if light and memo is not None and base + (False,) in memo:
        return memo[base + (False,)]
    return _memoized(base + (light,), lambda: _email_data(conn, settings, f, light))


def _email_data(conn: psycopg.Connection, settings: Settings, f: Filters, light: bool) -> dict:
    campaigns = q.email_campaigns(conn, f.counter_id, f.audience, f.month)
    source = next((r for r in q.slice_rows(conn, f.counter_id, f.audience, "source", f.month) if r["dim_key"] == "email"),
                  None)
    prev_campaigns = q.email_campaigns(conn, f.counter_id, f.audience, f.prev)
    s = ins.email_stats(campaigns, source)
    prev = ins.email_stats(prev_campaigns, None) if prev_campaigns else None
    primary = not settings.metrika_counters or f.counter_id == settings.metrika_counters[0]
    base_info = q.email_base(conn) if primary else None
    coverage = q.orders_coverage(conn) if primary else None
    delivery_ready = bool(coverage) and q.deliveries_loaded(conn, f.month)

    def mail_part():
        orders = q.mail_orders(conn, f.month)
        lift_rows = q.mail_lift(conn, f.month)
        if not orders and not lift_rows:
            return None
        ids = sorted({t["campaign_id"] for o in orders for t in o["touches"]} | {r["campaign_id"] for r in lift_rows})
        return ins.mail_orders_stats(orders, q.mail_campaigns(conn, ids), lift_rows, coverage["first"], coverage["last"])

    mail = safe("Рассылки по базе и заказы", mail_part) if delivery_ready else None
    if mail:
        outside = next((c.get("order_nos", []) for c in mail["classes"] if c["key"] == "outside"), [])
        mail["outside_clients"] = safe("Клиенты, которых не нашли в базе рассылок",
                                       lambda: q.clients_of_orders(conn, outside))

    def items_part():
        mailings = q.mailings_with_items(conn, f.month)
        if not mailings:
            return None
        matched = ins.match_campaigns(mailings, q.campaigns_near(conn, f.month))
        mapping = [(m, d, c["campaign_id"]) for (m, d), cs in matched.items() for c in cs]
        orders = q.mail_item_orders(conn, [(m["mailing"], m["day"]) for m in mailings], mapping)
        return ins.mail_items_stats(mailings, matched, orders, q.mail_item_audience(conn, mapping),
                                    q.ITEM_WINDOW_DAYS)

    def lists_part():
        staff_campaigns = q.staff_campaigns(conn, f.month)
        ids = [c["campaign_id"] for c in staff_campaigns]
        by_campaign: dict[int, list] = {}
        for r in q.staff_recipients(conn, ids):
            by_campaign.setdefault(r["campaign_id"], []).append(r)
        for c in staff_campaigns:
            got = by_campaign.get(c["campaign_id"], [])
            c["readers"] = [x for x in got if x["level"] >= 2]
            c["silent"] = [x for x in got if x["level"] < 2]
        people = q.staff_people(conn, ids)
        return {
            "staff_campaigns": staff_campaigns,
            "staff_readers": [x for x in people if x["opened"]],
            "staff_silent": [x for x in people if x["received"] and not x["opened"]],
            "staff_missing": [x for x in people if not x["received"] and x["in_file"]],
            "base": q.base_activity_counts(conn, f.month),
            "active": q.base_activity(conn, f.month, True) if settings.email_lists else [],
            "passive": q.base_activity(conn, f.month, False) if settings.email_lists else [],
            "limit": q.LIST_LIMIT,
        }

    lists = safe("Списки получателей", lists_part) if primary and campaigns and not light else None
    items_info = safe("Позиции рассылок", lambda: q.has_mailing_items(conn)) if primary and not light else None
    items = safe("Рассылки и покупки товаров из них", items_part) if items_info else None

    def carry_part():
        """Покупки этого месяца по рассылкам прошлого (в пределах окна): письмо ушло в октябре, заказ — в ноябре."""
        start = f.month - timedelta(days=q.ITEM_WINDOW_DAYS)
        prev_mailings = [m for m in q.mailings_with_items(conn, shift_month(f.month, -1)) if m["day"] >= start]
        if not prev_mailings:
            return None
        matched = ins.match_campaigns(prev_mailings, q.campaigns_near(conn, shift_month(f.month, -1)))
        mapping = [(m, d, c["campaign_id"]) for (m, d), cs in matched.items() for c in cs]
        rows = [o for o in q.mail_item_orders(conn, [(m["mailing"], m["day"]) for m in prev_mailings], mapping)
                if o["order_date"] >= f.month]
        if not rows:
            return None
        by: dict[tuple, dict] = {}
        for o in rows:
            by.setdefault((o["mailing"], o["day"]), {"mailing": o["mailing"], "day": o["day"], "orders": set(),
                                                     "amount": 0.0})
            by[(o["mailing"], o["day"])]["orders"].add(o["order_no"])
            by[(o["mailing"], o["day"])]["amount"] += float(o["amount"] or 0)
        got = [o for o in rows if (o["level"] or 0) >= 1]
        return {"orders": len({o["order_no"] for o in rows}), "amount": sum(float(o["amount"] or 0) for o in rows),
                "received": len({o["order_no"] for o in got}), "prev_month": shift_month(f.month, -1),
                "mailings": sorted(({**v, "orders": len(v["orders"])} for v in by.values()),
                                   key=lambda x: -x["amount"])}

    carry = safe("Покупки по рассылкам прошлого месяца", carry_part) if items_info else None
    return {"stats": s, "prev": prev, "campaigns": campaigns, "base_info": base_info, "mail": mail,
            "items": items, "items_info": items_info, "item_window": q.ITEM_WINDOW_DAYS, "items_carry": carry,
            "lists": lists, "email_lists": settings.email_lists,
            "orders_coverage": coverage, "delivery_ready": delivery_ready, "window": q.WINDOW_DAYS}


CONTACT_LISTS = {"active": "открывают письма", "passive": "получают, но не открывают", "staff": "сотрудники",
                 "outside": "клиенты не из базы рассылок"}


def contacts_csv(conn: psycopg.Connection, settings: Settings, f: Filters, kind: str) -> str:
    """Список получателей целиком: открывают / не открывают (месяц из фильтра) или сотрудники. Только при EMAIL_LISTS."""
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    if not settings.email_lists or kind not in CONTACT_LISTS:
        w.writerow(["Списки получателей выключены: EMAIL_LISTS=on в .env"])
        return "\ufeff" + buf.getvalue()
    if kind == "outside":
        # по адресу в строке — так файл можно сразу загрузить в UniSender (колонки email и Name)
        mail = email_data(conn, settings, f)["mail"] or {"classes": []}
        nos = next((c.get("order_nos", []) for c in mail["classes"] if c["key"] == "outside"), [])
        w.writerow(["email", "Name", "phone", "Заказов", "Сумма заказов", "Последний заказ"])
        for x in q.clients_of_orders(conn, nos, limit=None)["rows"]:
            phone = f"+7{x['phones'][0]}" if x["phones"] else ""
            for email in x["emails"] or [""]:
                w.writerow([email, x["name"] or "", phone, x["orders"], f"{x['amount']:.0f}",
                            f"{x['last_order']:%d.%m.%Y}"])
        return "\ufeff" + buf.getvalue()
    if kind == "staff":
        ids = [c["campaign_id"] for c in q.staff_campaigns(conn, f.month)]
        w.writerow(["Сотрудник", "Адрес", "Писем получено", "Открыто", "Переходов", "Есть в файле сотрудников"])
        for x in q.staff_people(conn, ids):
            w.writerow([x["name"] or "", x["email"] or "", x["received"], x["opened"], x["clicked"],
                        "да" if x["in_file"] else "нет"])
    else:
        w.writerow(["Адрес", "Писем получено", "Открыто", "Переходов", "Последнее открытие", "Последнее письмо",
                    "Заказов в 1С", "Сумма заказов", "Последний заказ"])
        for x in q.base_activity(conn, f.month, kind == "active", limit=None):
            w.writerow([x["email"] or "", x["received"], x["opened"], x["clicked"],
                        f"{x['last_open']:%d.%m.%Y}" if x["last_open"] else "", f"{x['last_received']:%d.%m.%Y}",
                        x["orders"], f"{x['amount']:.0f}" if x["amount"] else "",
                        f"{x['last_order']:%d.%m.%Y}" if x["last_order"] else ""])
    return "\ufeff" + buf.getvalue()


def email_page(conn: psycopg.Connection, settings: Settings, f: Filters) -> dict:
    d = email_data(conn, settings, f)
    s, prev = d["stats"], d["prev"]
    trend_rows = safe("Рассылки по месяцам", lambda: q.email_trend(conn, f.counter_id, f.audience), [])
    trend, _ = trend_months([{**r, "days_with_data": 1, "days_in_month": 1} for r in trend_rows],
                            f.today.replace(day=1), coverage=False)
    labels = [month_short(r["month"]) for r in trend]
    charts = {}
    if any(r.get("delivered") for r in trend):
        charts["email_letters"] = chart("bar", labels, [("Доставлено", [r.get("delivered") for r in trend]),
                                                        ("Открыли", [r.get("opened") for r in trend]),
                                                        ("Перешли", [r.get("clicked") for r in trend])], selected=month_short(f.month))
    if any(r.get("visits") for r in trend):
        charts["email_metrika"] = chart("line", labels, [("Визиты с рассылок", [r.get("visits") for r in trend]),
                                                         ("Заявки", [r.get("leads") for r in trend])], selected=month_short(f.month))

    def tile(label, value, key, kind="pct", note=""):
        was = prev.get(key) if prev else None
        return Tile(label, value, delta(s[key], was, kind) if was is not None else None, note)

    metrika_tile = Tile("Визиты с рассылок (Метрика)", fmt_int(s["channel_visits"]), None,
                        f"заявок {fmt_int(s['channel_leads'])}" if s["channel_visits"] is not None else "")
    tiles = [metrika_tile] if not s["campaigns"] else [
        tile("Рассылок", fmt_int(s["campaigns"]), "campaigns", "pct", f"доставлено {fmt_int(s['delivered'])} писем"),
        tile("Открываемость", fmt_pct(s["open_rate"]), "open_rate", "pp", f"открыли {fmt_int(s['read_unique'])}"),
        tile("Переходы по ссылкам", fmt_pct(s["click_rate"], 2), "click_rate", "pp",
             f"{fmt_int(s['clicked_unique'])} человек, из открывших {fmt_pct(s['ctor'])}"),
        tile("Отписки", fmt_pct(s["unsub_rate"], 2), "unsub_rate", "pp", f"{fmt_int(s['unsubscribed'])} человек"),
        metrika_tile,
    ]
    findings = ins.email_findings(s, prev, d["campaigns"], d["mail"], d["items"])
    return {**d, "tiles": tiles, "charts": charts, "summary": ins.summarize(findings), "findings": findings,
            "utm": safe("Рассылки по меткам Метрики", lambda: q.email_utm_month(conn, f.counter_id, f.audience, f.month), []),
            "configured": bool(settings.unisender_api_key) or bool(d["campaigns"])}
