"""«Преза для совещания»: итоги месяца файлом PowerPoint — только плюсы, с графиками и сравнением.

Два шага, чтобы данные можно было проверить без PowerPoint:
- deck_data — цифры: основные показатели за месяц, прошлый месяц и тот же месяц прошлого года (одни и те же
  формулы strategy.METRICS для всех трёх периодов), ряды по месяцам для графиков, плюсы из разделов отчёта;
- build_deck — файл .pptx: графики — родные диаграммы PowerPoint (их можно править), без картинок.

Минусов, вопросов и «что проверить» в презентации нет — только «Плюсы» отчёта. Показатель, который снизился,
на слайдах сравнения остаётся (без него сравнение было бы неполным), но серым, без оценок.
"""
from __future__ import annotations

import dataclasses
import io
import math
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import psycopg
from pptx import Presentation
from pptx.chart.data import CategoryChartData
from pptx.dml.color import RGBColor
from pptx.enum.chart import XL_CHART_TYPE, XL_LABEL_POSITION, XL_LEGEND_POSITION
from pptx.enum.shapes import MSO_SHAPE
from pptx.enum.text import MSO_ANCHOR, PP_ALIGN
from pptx.oxml.ns import qn
from pptx.util import Inches, Pt

from analytics import crm_raw, smm, strategy
from analytics.config import Settings
from analytics.dashboard import pages
from analytics.dashboard.guard import safe
from analytics.format import MONTHS, MONTHS_FROM, MONTHS_SHORT, NBSP, fmt_dec, fmt_int, month_name, plural

# ----- данные -----

# Основные показатели: ключ, название, источник и где эту же цифру видно в дашборде (слайд «Откуда цифры»).
# Ключи strategy.METRICS считаются его формулами; crm_* и email_open — теми же расчётами, что разделы
# «Продажи» и «E-mail», чтобы цифры в презентации совпадали с дашбордом.
@dataclass(frozen=True)
class Spec:
    key: str
    title: str
    source: str
    where: str


SPECS = [
    Spec("visits", "Визиты на сайт", "Метрика", "«Отчёт за месяц» → «Визиты»"),
    Spec("crm_forms", "Заявки с сайта", "Битрикс24", "«Продажи» → «Лиды в Битрикс24»: с сайта"),
    Spec("crm_calls", "Звонки", "Битрикс24", "«Продажи» → «Лиды в Битрикс24»: звонков"),
    Spec("leads", "Визиты с заявкой", "Метрика", "«Отчёт за месяц» → «Визиты с заявкой»; цели — «Заявки и цели»"),
    Spec("conversion", "Конверсия визита в заявку", "Метрика", "«Отчёт за месяц» → «Конверсия в заявку»"),
    Spec("organic", "Визиты из поиска", "Метрика", "«Трафик» → «Источники»: поисковые системы"),
    Spec("search_clicks", "Клики из поиска Яндекса", "Вебмастер", "«Поиск Яндекса» → «Клики»"),
    Spec("brand_demand", "Брендовый спрос", "Вордстат", "«Спрос»"),
    Spec("orders", "Заказы", "1С", "«Загрузка файлов» → чек-лист месяца: заказы 1С"),
    Spec("revenue", "Выручка по заказам", "1С", "«Загрузка файлов» → чек-лист месяца: сумма"),
    Spec("clients", "Клиенты с заказом", "1С", "заказы 1С месяца; в «Стратегии» «Активные клиенты» — то же за квартал"),
    Spec("email_visits", "Визиты из рассылок", "Метрика", "«E-mail» → «Визиты с рассылок»"),
    Spec("email_open", "Открываемость писем", "UniSender", "«E-mail» → «Открываемость»"),
    Spec("maps_actions", "Действия на Картах", "Яндекс Бизнес", "«Карты»"),
    Spec("smm_followers", "Подписчики в соцсетях", "соцсети", "«SMM» → подписчики"),
    Spec("smm_views", "Просмотры публикаций", "соцсети", "«SMM» → публикации месяца"),
    Spec("smm_visits", "Переходы из соцсетей", "Метрика", "«SMM» → «Переходы на сайт»"),
]
# у этих показателей месяц сравнивается, только если данные есть почти за все его дни — как на графиках дашборда
COVERAGE = {"visits": "metrika", "leads": "metrika", "conversion": "metrika", "organic": "metrika",
            "email_visits": "metrika", "smm_visits": "metrika", "search_clicks": "webmaster"}
FULL_MONTH = 0.9
TREND_MONTHS = 13  # графики по месяцам: выбранный месяц и год до него
MONTHS_TO = ["январю", "февралю", "марту", "апрелю", "маю", "июню",
             "июлю", "августу", "сентябрю", "октябрю", "ноябрю", "декабрю"]


@dataclass
class Kpi:
    key: str
    title: str
    unit: str  # «%» — доля (изменение в п.п.), «₽» — деньги, иначе — штуки
    direction: str  # up — больше лучше, down — меньше лучше
    cur: float | None
    prev: float | None
    yoy: float | None
    source: str = ""
    where: str = ""
    partial: str = ""  # данные за месяц неполные: «Вебмастер: по 25.11» — тогда ни ростом, ни падением не считается

    @property
    def label(self) -> str:
        return f"{self.title} · {self.source}" if self.source else self.title

    def change(self, base: float | None) -> float | None:
        """Изменение к базе: для долей — в процентных пунктах, для остального — в процентах."""
        if self.cur is None or base is None:
            return None
        if self.unit == "%":
            return self.cur - base
        return (self.cur - base) / base * 100 if base else None

    def better(self, base: float | None) -> bool | None:
        """True — изменение в хорошую сторону, False — в плохую, None — не изменилось, не с чем сравнить
        или месяц неполный."""
        c = self.change(base)
        if self.partial or c is None or round(c, 1) == 0:
            return None
        return (c > 0) == (self.direction == "up")


@dataclass
class DeckData:
    site: str
    month: date
    prev: date
    year_ago: date
    partial_until: date | None  # месяц ещё идёт: цифры по этот день
    generated: datetime
    kpis: list[Kpi]
    trends: dict[str, list[tuple[date, float | None]]]
    sources: list[dict]  # источники трафика: name, cur, prev
    sales: dict | None  # воронка новых клиентов: шаги за месяц и прошлый месяц, суммы
    email: dict | None
    social: dict | None
    pluses: list[tuple[str, str]]  # (раздел, текст)
    notes: list[str] = field(default_factory=list)  # оговорки — в заметки докладчика

    def kpi(self, key: str) -> Kpi | None:
        return next((k for k in self.kpis if k.key == key), None)


def month_end(d: date) -> date:
    return (d.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def shift(d: date, months: int) -> date:
    i = d.year * 12 + d.month - 1 + months
    return date(i // 12, i % 12 + 1, 1)


def _value(conn: psycopg.Connection, ctx: dict, key: str, d1: date, d2: date) -> float | None:
    try:
        v = strategy.METRICS[key].compute(conn, ctx, d1, d2)
    except psycopg.Error:
        return None
    return float(v) if v is not None else None


def _trend(conn: psycopg.Connection, ctx: dict, key: str, month: date, until: date,
           full: Callable[[date], bool]) -> list[tuple[date, float | None]]:
    """Показатель по месяцам до выбранного включительно; месяцы до первых данных не показываются, месяц с провалом
    в данных — пустое место на оси (как на графиках дашборда). Выбранный месяц показывается всегда."""
    out = []
    for i in range(TREND_MONTHS - 1, -1, -1):
        m = shift(month, -i)
        out.append((m, _value(conn, ctx, key, m, min(month_end(m), until)) if i == 0 or full(m) else None))
    while out and out[0][1] is None:
        out.pop(0)
    return out


def _coverage(conn: psycopg.Connection, f, ctx: dict, until: date) -> dict[str, Callable[[date], str]]:
    """Для источников с дневными данными: функция «месяц → пусто, если данных хватает, иначе пояснение»."""
    metrika = {r[0]: r[1] for r in conn.execute(
        "SELECT month, days_with_data FROM metrika_month_coverage WHERE counter_id = %s AND audience = %s",
        (f.counter_id, f.audience)).fetchall()}
    webmaster = {r[0]: (r[1], r[2]) for r in conn.execute(
        "SELECT date_trunc('month', date)::date, count(*), max(date) FROM webmaster_search_daily WHERE host_id = %s "
        "GROUP BY 1", (ctx.get("host_id") or "",)).fetchall()}

    def days(m: date) -> int:
        return (min(month_end(m), until) - m).days + 1

    def metrika_gap(m: date) -> str:
        # нет дневных строк вовсе — дневная история не загружалась, это не провал счётчика
        n = metrika.get(m, 0)
        return f"Метрика: данные за {n} из {days(m)} дн." if 0 < n < days(m) * FULL_MONTH else ""

    def webmaster_gap(m: date) -> str:
        n, last = webmaster.get(m, (0, None))
        return f"Вебмастер: данные по {last:%d.%m}" if last and n < days(m) * FULL_MONTH else ""
    return {"metrika": metrika_gap, "webmaster": webmaster_gap}


def _kpis(conn: psycopg.Connection, settings: Settings, f, ctx: dict, until: date,
          gaps: dict[str, Callable[[date], str]]) -> list[Kpi]:
    months = (f.month, f.prev, f.year_ago)
    ends = (until, month_end(f.prev), month_end(f.year_ago))

    def crm(key: str) -> list[float | None]:
        out = []
        for m in months:
            st = pages.crm_stats(conn, m)
            out.append(float(st[key]) if st and st.get(key) is not None else None)
        return out

    def email_open() -> list[float | None]:
        d = pages.email_data(conn, settings, f)
        prev = d.get("prev") or {}
        old = pages.email_data(conn, settings, dataclasses.replace(f, month=f.year_ago), light=True)["stats"]
        return [d["stats"].get("open_rate") if d["stats"].get("campaigns") else None,
                prev.get("open_rate") if prev.get("campaigns") else None,
                old.get("open_rate") if old.get("campaigns") else None]

    kpis = []
    for spec in SPECS:
        if spec.key in ("crm_forms", "crm_calls") and not _primary(settings, f):
            continue
        if spec.key == "crm_forms":
            values, unit, direction = safe("Битрикс24: лиды с сайта", lambda: crm("forms"), [None] * 3), "", "up"
        elif spec.key == "crm_calls":
            values, unit, direction = safe("Битрикс24: звонки", lambda: crm("calls"), [None] * 3), "", "up"
        elif spec.key == "email_open":
            values, unit, direction = safe("E-mail: открываемость", email_open, [None] * 3), "%", "up"
        else:
            m = strategy.METRICS[spec.key]
            values = [_value(conn, ctx, spec.key, d1, d2) for d1, d2 in zip(months, ends, strict=True)]
            unit, direction = ("%" if m.unit == "%" else "₽" if m.unit == "₽" else ""), m.direction
        cur, prev, yoy = (None if v is None else float(v) for v in values)
        if spec.key.startswith("smm_"):  # соцсети собираются с ноября 2026: ноль до начала сбора — «нет данных»
            prev, yoy = (None if not v else v for v in (prev, yoy))
        if cur is None:
            continue
        gap = gaps[COVERAGE[spec.key]] if spec.key in COVERAGE else (lambda _m: "")
        kpis.append(Kpi(spec.key, spec.title, unit, direction, cur,
                        None if gap(f.prev) else prev, None if gap(f.year_ago) else yoy,
                        spec.source, spec.where, gap(f.month)))
    return kpis


def deck_data(conn: psycopg.Connection, settings: Settings, f) -> DeckData:
    """Всё для презентации за месяц f.month. f — pages.Filters; вызывать внутри pages.request_memo()."""
    report = pages.report_page(conn, settings, f)
    ctx = pages.metric_context(conn, settings, f, f.audience)
    until = min(month_end(f.month), f.today)
    partial = until if until < month_end(f.month) else None
    gaps = _coverage(conn, f, ctx, until)
    kpis = _kpis(conn, settings, f, ctx, until, gaps)
    present = {k.key for k in kpis}
    trends = {key: _trend(conn, ctx, key, f.month, until,
                          lambda m, key=key: not (key in COVERAGE and gaps[COVERAGE[key]](m)))
              for key in ("visits", "leads", "search_clicks", "organic", "orders", "revenue", "maps_actions", "email_visits")
              if key in present}

    sources = [{"name": r["dim_label"], "cur": float(r["visits"] or 0), "prev": float(r["visits_prev"] or 0)}
               for r in safe("Источники трафика", lambda: pages.q.slice_rows(
                   conn, f.counter_id, f.audience, "source", f.month), [])[:6]]

    pluses: list[tuple[str, str]] = []
    for kind, _, texts in report["main"].groups:
        pluses += [("Главное", t) for t in texts if kind == "plus"]
    seen = {t for _, t in pluses}
    for title, summary in report["sections"]:
        for kind, _, texts in summary.groups:
            for t in texts:
                if kind == "plus" and t not in seen:
                    seen.add(t)
                    pluses.append((title, t))

    notes = [c for c in report["caveats"]
             if not c.startswith(("Метрика — в варианте", "На графиках по месяцам"))]
    visits = strategy.METRICS["visits"]
    if visits.note and any(k.key == "visits" and k.yoy is not None for k in kpis):
        notes.append("Визиты: " + visits.note)
    return DeckData(
        site=f.site.get("site") or str(f.counter_id), month=f.month, prev=f.prev, year_ago=f.year_ago,
        partial_until=partial, generated=datetime.now(ZoneInfo("Europe/Moscow")), kpis=kpis, trends=trends,
        sources=[s for s in sources if s["cur"] or s["prev"]],
        sales=safe("Продажи", lambda: _sales(conn, settings, f)),
        email=safe("E-mail", lambda: _email(conn, settings, f)),
        social=safe("Соцсети", lambda: _social(conn, f, until)),
        pluses=pluses, notes=notes)


def _primary(settings: Settings, f) -> bool:
    """Выгрузки Битрикс24 и 1С относятся к основному сайту — как на странице «Продажи»."""
    return not settings.metrika_counters or f.counter_id == settings.metrika_counters[0]


def _sales(conn: psycopg.Connection, settings: Settings, f) -> dict | None:
    if not _primary(settings, f):
        return None
    s = pages.crm_stats(conn, f.month)
    if not s or not s.get("leads_total"):
        return None
    prev = pages.crm_stats(conn, f.prev) or {}

    def num(d: dict, key: str) -> float | None:
        return float(d[key]) if d.get(key) is not None else None

    # как на странице «Продажи»: лиды Битрикс24 с сайта (формы и почта) и звонки — отдельными строками
    steps = [("Заявки с сайта", "forms"), ("Звонки", "calls"), ("Целевые лиды (всего)", "target_total"),
             ("Новые клиенты с заказом", "clients_total"), ("Заказы новых клиентов", "orders_total")]
    return {
        "steps": [(name, num(s, key) or 0.0, num(prev, key)) for name, key in steps],
        "amount": num(s, "amount_total") or 0.0, "amount_prev": num(prev, "amount_total"),
        "orders": num(s, "orders_total") or 0.0, "orders_prev": num(prev, "orders_total"),
        "raw": crm_raw.is_raw(conn, f.month),
    }


def _email(conn: psycopg.Connection, settings: Settings, f) -> dict | None:
    d = pages.email_data(conn, settings, f)
    s, prev = d["stats"], d.get("prev")
    if not s.get("campaigns"):
        return None
    rows = {r["month"]: r for r in pages.q.email_trend(conn, f.counter_id, f.audience)}
    trend = []
    for i in range(TREND_MONTHS - 1, -1, -1):
        r = rows.get(shift(f.month, -i))
        trend.append((shift(f.month, -i), 100.0 * r["opened"] / r["delivered"] if r and r.get("delivered") else None))
    while trend and trend[0][1] is None:
        trend.pop(0)
    mail = d.get("mail") or {}
    return {
        "campaigns": s["campaigns"], "campaigns_prev": prev.get("campaigns") if prev else None,
        "delivered": s.get("delivered"), "open_rate": s.get("open_rate"),
        "open_rate_prev": prev.get("open_rate") if prev else None,
        "click_rate": s.get("click_rate"), "click_rate_prev": prev.get("click_rate") if prev else None,
        "mail_orders": mail.get("mail_orders"), "mail_amount": mail.get("mail_amount"), "open_trend": trend,
    }


def _social(conn: psycopg.Connection, f, until: date) -> dict | None:
    def by_network(day: date) -> dict[str, float]:
        out: dict[str, float] = {}
        for (network, _), v in smm.followers_on(conn, day).items():
            out[network] = out.get(network, 0) + float(v or 0)
        return out

    try:
        cur, prev = by_network(until), by_network(month_end(f.prev))
        views = smm.metric("views")(conn, {}, f.month, until)
        posts = smm.metric("posts")(conn, {}, f.month, until)
    except psycopg.Error:
        return None
    if not cur:
        return None
    rows = [(smm.NETWORKS.get(n, n), cur[n], prev.get(n)) for n in smm.NETWORKS if n in cur]
    return {"rows": rows, "total": sum(cur.values()), "total_prev": sum(prev.values()) if prev else None,
            "views": float(views) if views is not None else None, "posts": float(posts) if posts is not None else None}


# ----- оформление -----

INK = RGBColor(0x14, 0x32, 0x3A)  # тёмный: титул, заголовки, цифры
TEXT = RGBColor(0x1E, 0x2A, 0x2E)
MUTED = RGBColor(0x5B, 0x68, 0x6D)
CUR = RGBColor(0xE0, 0x70, 0x3C)  # выбранный месяц — оранжевый на всех графиках
PREV = RGBColor(0x1F, 0x7A, 0x80)  # прошлый месяц — бирюзовый
OLD = RGBColor(0xC3, 0xD7, 0xD8)  # остальные месяцы
YOY = RGBColor(0x9A, 0xA7, 0xAC)  # год назад
GOOD = RGBColor(0x17, 0x8F, 0x5E)
FLAT = RGBColor(0x7A, 0x87, 0x8C)
TINT = RGBColor(0xEE, 0xF4, 0xF4)  # фон карточек
LINE = RGBColor(0xDD, 0xE5, 0xE6)
WHITE = RGBColor(0xFF, 0xFF, 0xFF)
SOFT = RGBColor(0xB9, 0xD3, 0xD5)  # светлый текст на тёмном
FONT = "Arial"
W, H = Inches(13.333), Inches(7.5)
MARGIN = Inches(0.6)
NO_STYLE_TABLE = "{2D5ABB26-0587-4C30-8999-92F81FD0307C}"  # «Нет стиля, нет сетки»: заливку задаём сами


def fmt_value(kpi_unit: str, v: float | None, key: str = "") -> str:
    if v is None:
        return "—"
    if kpi_unit == "%":
        return f"{fmt_dec(v, 2 if key == 'conversion' else 1)}%"
    if kpi_unit == "₽":
        return money(v)
    return fmt_int(v)


def money(v: float) -> str:
    if abs(v) >= 1_000_000:
        return f"{fmt_dec(v / 1_000_000, 1)}{NBSP}млн{NBSP}₽"
    if abs(v) >= 10_000:
        return f"{fmt_dec(v / 1000, 0)}{NBSP}тыс.{NBSP}₽"
    return f"{fmt_int(v)}{NBSP}₽"


def change_text(unit: str, change: float | None) -> str:
    if change is None:
        return ""
    if round(change, 1) == 0:
        return "без изменений"
    arrow = "▲" if change > 0 else "▼"
    return f"{arrow}{NBSP}{fmt_dec(abs(change))}{NBSP}п.п." if unit == "%" else f"{arrow}{NBSP}{fmt_dec(abs(change))}%"


def to_month(d: date) -> str:
    return MONTHS_TO[d.month - 1]


def versus(unit: str, cur: float | None, prev: float | None, prev_month: date, direction: str = "up",
           key: str = "") -> tuple[str, bool]:
    """Подпись сравнения с прошлым месяцем для карточки: рост — «▲ 12% к октябрю» (зелёным), иначе — без оценки,
    просто «в октябре: 11 438» (презентация — о плюсах, а цифра прошлого месяца остаётся для сравнения)."""
    k = Kpi(key, "", unit, direction, cur, prev, None)
    if k.better(prev):
        return f"{change_text(unit, k.change(prev))} к {to_month(prev_month)}", True
    if prev is None:
        return "", False
    if k.change(prev) is not None and round(k.change(prev), 1) == 0:
        return f"на уровне {MONTHS_FROM[prev_month.month - 1]}", False
    return f"в {_in_month(prev_month)}: {fmt_value(unit, prev, key)}", False


def short(d: date) -> str:
    return f"{MONTHS_SHORT[d.month - 1]} {d:%y}"


class Deck:
    def __init__(self, data: DeckData):
        self.data = data
        self.prs = Presentation()
        self.prs.slide_width, self.prs.slide_height = W, H
        props = self.prs.core_properties
        props.title = f"Итоги {MONTHS_FROM[data.month.month - 1]} {data.month.year} — {data.site}"
        props.author, props.subject = "Дашборд маркетинга", "Совещание: итоги месяца"
        self.count = 0

    # --- примитивы ---

    def slide(self, title: str, kicker: str = "", notes: str = ""):
        """Слайд с заголовком в плейсхолдере (его видят «Структура» и экранные дикторы) и подписью под ним."""
        slide = self.prs.slides.add_slide(self.prs.slide_layouts[5])  # «Только заголовок»
        self.count += 1
        t = slide.shapes.title
        t.left, t.top, t.width, t.height = MARGIN, Inches(0.38), W - 2 * MARGIN, Inches(0.8)
        tf = t.text_frame
        tf.word_wrap, tf.vertical_anchor = True, MSO_ANCHOR.MIDDLE
        tf.margin_left = tf.margin_right = 0
        self._runs(tf.paragraphs[0], [(title, {})], 32, INK, bold=True)
        tf.paragraphs[0].alignment = PP_ALIGN.LEFT
        if kicker:
            self.text(slide, MARGIN, Inches(1.18), W - 2 * MARGIN, Inches(0.4), kicker, 15, MUTED)
        self.text(slide, MARGIN, H - Inches(0.5), Inches(6), Inches(0.3),
                  f"{self.data.site} · итоги {MONTHS_FROM[self.data.month.month - 1]} {self.data.month.year}", 10, MUTED)
        self.text(slide, W - MARGIN - Inches(1), H - Inches(0.5), Inches(1), Inches(0.3), str(self.count + 1), 10, MUTED,
                  align=PP_ALIGN.RIGHT)
        if notes:
            slide.notes_slide.notes_text_frame.text = notes
        return slide

    @staticmethod
    def _runs(paragraph, runs, size, color, bold=False):
        for text, opts in runs:
            r = paragraph.add_run()
            r.text = text
            r.font.name = FONT
            r.font.size = Pt(opts.get("size", size))
            r.font.bold = opts.get("bold", bold)
            r.font.color.rgb = opts.get("color", color)

    def text(self, slide, x, y, w, h, text, size, color, bold=False, align=PP_ALIGN.LEFT, anchor=MSO_ANCHOR.TOP,
             name: str = ""):
        """Текстовое поле без отступов; text — строка или список абзацев, абзац — строка или [(текст, опции)]."""
        box = slide.shapes.add_textbox(x, y, w, h)
        if name:
            box.name = name
        tf = box.text_frame
        tf.word_wrap, tf.vertical_anchor = True, anchor
        tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
        paragraphs = text if isinstance(text, list) else [text]
        for i, para in enumerate(paragraphs):
            p = tf.paragraphs[0] if i == 0 else tf.add_paragraph()
            p.alignment = align
            self._runs(p, para if isinstance(para, list) else [(para, {})], size, color, bold)
        return box

    @staticmethod
    def card(slide, x, y, w, h, fill=TINT, name: str = ""):
        shape = slide.shapes.add_shape(MSO_SHAPE.ROUNDED_RECTANGLE, x, y, w, h)
        shape.adjustments[0] = 0.08
        shape.fill.solid()
        shape.fill.fore_color.rgb = fill
        shape.line.fill.background()
        shape.shadow.inherit = False
        if name:
            shape.name = name
        return shape

    def badge(self, slide, x, y, d, glyph: str, fill=PREV):
        """Знак в кружке — общий мотив карточек."""
        c = slide.shapes.add_shape(MSO_SHAPE.OVAL, x, y, d, d)
        c.fill.solid()
        c.fill.fore_color.rgb = fill
        c.line.fill.background()
        c.shadow.inherit = False
        tf = c.text_frame
        tf.margin_left = tf.margin_right = tf.margin_top = tf.margin_bottom = 0
        tf.vertical_anchor = MSO_ANCHOR.MIDDLE
        p = tf.paragraphs[0]
        p.alignment = PP_ALIGN.CENTER
        self._runs(p, [(glyph, {})], max(9, int(d / 12700 * 0.45)), WHITE, bold=True)
        return c

    def stat(self, slide, x, y, w, h, value: str, label: str, delta: str = "", good: bool | None = None,
             value_size: int = 30):
        """Карточка с большой цифрой: значение, подпись, изменение (зелёное — в хорошую сторону, иначе серое)."""
        self.card(slide, x, y, w, h, name=f"Карточка: {label}")
        pad = Inches(0.25)
        self.text(slide, x + pad, y + Inches(0.2), w - 2 * pad, Inches(0.6), value, value_size, INK, bold=True)
        self.text(slide, x + pad, y + Inches(0.2) + Pt(value_size + 10), w - 2 * pad, Inches(0.5), label, 13, MUTED)
        if delta:
            self.text(slide, x + pad, y + h - Inches(0.48), w - 2 * pad, Inches(0.3), delta, 13,
                      GOOD if good else FLAT, bold=bool(good))

    def column_chart(self, slide, x, y, w, h, series: list[tuple[date, float | None]], title: str,
                     number_format: str = "#,##0", scale: float = 1.0):
        """Столбцы по месяцам: выбранный месяц — оранжевый, прошлый — бирюзовый, у обоих подписи значений."""
        data = CategoryChartData(number_format=number_format)
        data.categories = [short(m) for m, _ in series]
        data.add_series(title, [None if v is None else v / scale for _, v in series])
        chart = slide.shapes.add_chart(XL_CHART_TYPE.COLUMN_CLUSTERED, x, y, w, h, data).chart
        self._style(chart, title, legend=False)
        plot = chart.plots[0]
        plot.gap_width = 45
        s = plot.series[0]
        s.format.fill.solid()
        s.format.fill.fore_color.rgb = OLD
        n = len(series)
        for i, color in ((n - 1, CUR), (n - 2, PREV)):
            if i < 0 or series[i][1] is None:
                continue
            pt = s.points[i]
            pt.format.fill.solid()
            pt.format.fill.fore_color.rgb = color
            label = pt.data_label
            label.position = XL_LABEL_POSITION.OUTSIDE_END
            label.font.size, label.font.bold, label.font.name = Pt(12), True, FONT
            label.font.color.rgb = color if color == CUR else INK
        return chart

    def bars(self, slide, x, y, w, h, names: list[str], series: list[tuple[str, list[float | None], RGBColor]],
             title: str, number_format: str = "#,##0", point_colors: list[RGBColor] | None = None):
        """Горизонтальные полосы: категории сверху вниз в заданном порядке, у каждой полосы — значение."""
        data = CategoryChartData(number_format=number_format)
        data.categories = names
        for name, values, _ in series:
            data.add_series(name, values)
        chart = slide.shapes.add_chart(XL_CHART_TYPE.BAR_CLUSTERED, x, y, w, h, data).chart
        self._style(chart, title, legend=len(series) > 1)
        plot = chart.plots[0]
        plot.gap_width, plot.overlap = 40, -10
        plot.has_data_labels = True
        labels = plot.data_labels
        labels.number_format, labels.number_format_is_linked = number_format, False
        labels.position = XL_LABEL_POSITION.OUTSIDE_END
        labels.font.size, labels.font.name = Pt(12), FONT
        labels.font.color.rgb = TEXT
        for s, (_, _, color) in zip(plot.series, series, strict=True):
            s.format.fill.solid()
            s.format.fill.fore_color.rgb = color
        if point_colors:
            for i, color in enumerate(point_colors):
                pt = plot.series[0].points[i]
                pt.format.fill.solid()
                pt.format.fill.fore_color.rgb = color
        chart.category_axis.reverse_order = True  # первая категория — сверху
        chart.value_axis.visible = False
        chart.value_axis.has_major_gridlines = False
        return chart

    @staticmethod
    def _style(chart, title: str, legend: bool):
        chart.font.name, chart.font.size = FONT, Pt(12)
        chart.font.color.rgb = MUTED
        chart.has_title = True
        tf = chart.chart_title.text_frame
        tf.text = title
        run = tf.paragraphs[0].runs[0]
        run.font.size, run.font.bold, run.font.name = Pt(15), True, FONT
        run.font.color.rgb = INK
        chart.has_legend = legend
        if legend:
            chart.legend.position = XL_LEGEND_POSITION.TOP
            chart.legend.include_in_layout = False
            chart.legend.font.size, chart.legend.font.name = Pt(12), FONT
        ca = chart.category_axis
        ca.tick_labels.font.size, ca.tick_labels.font.name = Pt(11), FONT
        ca.format.line.color.rgb = LINE
        ca.has_major_gridlines = False
        va = chart.value_axis
        va.tick_labels.font.size, va.tick_labels.font.name = Pt(10), FONT
        va.format.line.fill.background()
        va.has_major_gridlines = True
        va.major_gridlines.format.line.color.rgb = LINE
        va.major_gridlines.format.line.width = Pt(0.75)

    def table(self, slide, x, y, w, rows: list[list[str]], widths: list[float], colors: list[RGBColor | None],
              row_h: float = 0.42, size: int = 13, right: tuple[int, ...] | None = None, name: str = "Таблица сравнения"):
        """Таблица без стиля Office: шапка — тёмная, строки — через одну с подложкой; colors — цвет последнего столбца,
        right — столбцы с выравниванием вправо (по умолчанию все, кроме первого)."""
        right = tuple(range(1, len(widths))) if right is None else right
        shape = slide.shapes.add_table(len(rows), len(widths), x, y, w, Inches(row_h * len(rows)))
        shape.name = name
        tbl = shape.table
        tbl.first_row = tbl.horz_banding = False
        style = tbl._tbl.tblPr.find(qn("a:tableStyleId"))
        if style is not None:
            style.text = NO_STYLE_TABLE
        for i, inches in enumerate(widths):
            tbl.columns[i].width = Inches(inches)
        for r, row in enumerate(rows):
            tbl.rows[r].height = Inches(row_h)
            for c, value in enumerate(row):
                cell = tbl.cell(r, c)
                cell.margin_left = cell.margin_right = Inches(0.1)
                cell.margin_top = cell.margin_bottom = Inches(0.03)
                cell.vertical_anchor = MSO_ANCHOR.MIDDLE
                cell.fill.solid()
                cell.fill.fore_color.rgb = INK if r == 0 else (TINT if r % 2 else WHITE)
                tf = cell.text_frame
                tf.word_wrap = True
                p = tf.paragraphs[0]
                p.alignment = PP_ALIGN.RIGHT if c in right else PP_ALIGN.LEFT
                color = WHITE if r == 0 else (colors[r - 1] or TEXT) if c == len(row) - 1 else TEXT
                self._runs(p, [(value, {})], size if r else size - 1, color,
                           bold=r == 0 or (c == len(row) - 1 and color == GOOD))
        return shape

    def save(self) -> bytes:
        buf = io.BytesIO()
        self.prs.save(buf)
        return buf.getvalue()


# ----- слайды -----

def build_deck(data: DeckData) -> bytes:
    deck = Deck(data)
    _title(deck)
    _highlights(deck)
    _site(deck)
    _sources(deck)
    _search(deck)
    _sales_slide(deck)
    _orders(deck)
    _email_slide(deck)
    _social_slide(deck)
    _maps(deck)
    _pluses(deck)
    _year(deck)
    _sources_of_numbers(deck)
    return deck.save()


def _vs_prev(d: DeckData) -> str:
    return f"{month_name(d.month)} к {MONTHS_TO[d.prev.month - 1]} {d.prev.year}"


def _title(deck: Deck) -> None:
    d = deck.data
    slide = deck.prs.slides.add_slide(deck.prs.slide_layouts[5])  # «Только заголовок»: название — в плейсхолдере
    bg = slide.background.fill
    bg.solid()
    bg.fore_color.rgb = INK
    deck.text(slide, MARGIN, Inches(0.7), Inches(9), Inches(0.4), f"ИТОГИ МЕСЯЦА · {d.site.upper()}", 14, SOFT, bold=True)
    t = slide.shapes.title
    t.left, t.top, t.width, t.height = MARGIN, Inches(1.25), Inches(11), Inches(1.25)
    tf = t.text_frame
    tf.margin_left = tf.margin_right = 0
    tf.vertical_anchor = MSO_ANCHOR.MIDDLE
    deck._runs(tf.paragraphs[0], [(month_name(d.month), {})], 60, WHITE, bold=True)
    tf.paragraphs[0].alignment = PP_ALIGN.LEFT
    deck.text(slide, MARGIN, Inches(2.55), Inches(11), Inches(0.5),
              "Совещание по маркетингу: что получилось за месяц", 22, SOFT)
    wins = [k for k in d.kpis if k.better(k.prev)][:3]
    x, w = MARGIN, Inches(3.85)
    for k in wins:
        deck.text(slide, x, Inches(4.15), w - Inches(0.3), Inches(0.8), fmt_value(k.unit, k.cur, k.key), 36, WHITE, bold=True)
        deck.text(slide, x, Inches(4.95), w - Inches(0.3), Inches(0.4), k.label, 14, SOFT)
        deck.text(slide, x, Inches(5.35), w - Inches(0.3), Inches(0.4),
                  f"{change_text(k.unit, k.change(k.prev))} к {to_month(d.prev)}", 14, RGBColor(0x7F, 0xD8, 0xAE), bold=True)
        x += w
    foot = f"Данные дашборда на {d.generated:%d.%m.%Y %H:%M}"
    if d.partial_until:
        foot += f" · месяц ещё идёт: цифры по {d.partial_until:%d.%m}, сравнение с прошлым месяцем занижено"
    deck.text(slide, MARGIN, H - Inches(0.8), W - 2 * MARGIN, Inches(0.4), foot, 12, SOFT)
    if d.notes:
        slide.notes_slide.notes_text_frame.text = "Оговорки к цифрам:\n" + "\n".join(f"— {n}" for n in d.notes)


def _highlights(deck: Deck) -> None:
    d = deck.data
    wins = [k for k in d.kpis if k.better(k.prev)]
    if not wins:
        return
    wins = wins[:6]
    slide = deck.slide(f"Что выросло в {_in_month(d.month)}",
                       f"Главные показатели, которые стали лучше: {_vs_prev(d).lower()}",
                       notes="Показатели, у которых изменение к прошлому месяцу в хорошую сторону. "
                             "Остальные — на слайде сравнения с прошлым годом и в отчёте за месяц.")
    cols = 3
    gap = Inches(0.3)
    cw = int((W - 2 * MARGIN - gap * (cols - 1)) / cols)
    ch = Inches(2.15)
    rows = math.ceil(len(wins) / cols)
    top = Inches(1.95) if rows == 2 else Inches(2.9)
    for i, k in enumerate(wins):
        x = MARGIN + (i % cols) * (cw + gap)
        y = top + (i // cols) * (ch + gap)
        deck.stat(slide, x, y, cw, ch, fmt_value(k.unit, k.cur, k.key), k.label,
                  f"{change_text(k.unit, k.change(k.prev))} к {to_month(d.prev)} · было {fmt_value(k.unit, k.prev, k.key)}",
                  True, value_size=36)
        deck.badge(slide, x + cw - Inches(0.75), y + Inches(0.25), Inches(0.5), "▲", GOOD)


def _trend_slide(deck: Deck, title: str, kicker: str, charts: list[tuple], notes: str) -> None:
    """Один-два графика по месяцам рядом, под каждым — карточка «месяц: значение, изменение к прошлому».

    charts — [(ключ показателя, название графика, формат подписей, делитель)]; график без двух месяцев данных
    не строится, слайд без графиков — тоже.
    """
    d = deck.data
    charts = [c for c in charts if len([v for _, v in d.trends.get(c[0], []) if v is not None]) >= 2]
    if not charts:
        return
    slide = deck.slide(title, kicker, notes)
    n = len(charts)
    gap = Inches(0.4)
    cw = int((W - 2 * MARGIN - gap * (n - 1)) / n)
    for i, (key, name, number_format, scale) in enumerate(charts):
        x = MARGIN + i * (cw + gap)
        deck.column_chart(slide, x, Inches(1.75), cw, Inches(3.75), d.trends[key], name, number_format, scale)
        k = d.kpi(key)
        if k:
            y, h, pad = Inches(5.7), Inches(0.95), Inches(0.25)
            deck.card(slide, x, y, cw, h)
            deck.text(slide, x + pad, y, int(cw * 0.5), h,
                      [[(month_name(d.month), {"size": 12, "color": MUTED})],
                       [(fmt_value(k.unit, k.cur, k.key), {"size": 22, "bold": True})]], 22, INK, anchor=MSO_ANCHOR.MIDDLE)
            text, good = (k.partial, False) if k.partial else versus(k.unit, k.cur, k.prev, d.prev, k.direction, k.key)
            deck.text(slide, x + int(cw * 0.5), y, int(cw * 0.5) - pad, h, text, 15 if good else 13,
                      GOOD if good else MUTED, bold=good, align=PP_ALIGN.RIGHT, anchor=MSO_ANCHOR.MIDDLE)


def _legend(d: DeckData) -> str:
    return f"оранжевый — {MONTHS[d.month.month - 1]}, бирюзовый — {MONTHS[d.prev.month - 1]}"


def _site(deck: Deck) -> None:
    _trend_slide(deck, "Сайт: визиты и визиты с заявкой", f"Яндекс Метрика по месяцам: {_legend(deck.data)}",
                 [("visits", "Визиты на сайт · Метрика", "#,##0", 1.0),
                  ("leads", "Визиты с заявкой · Метрика", "#,##0", 1.0)],
                 "Метрика. «Визиты с заявкой» — визиты, в которых сработала хоть одна цель-заявка из METRIKA_LEAD_GOALS "
                 "(какие это цели — раздел «Заявки и цели»). Это не лиды Битрикс24: один человек может оставить "
                 "несколько заявок, часть визитов — спам и повторы. Лиды Битрикс24 — на слайде «Продажи».")


def _search(deck: Deck) -> None:
    _trend_slide(deck, "Поиск: клики и визиты", f"Яндекс Вебмастер и Метрика по месяцам: {_legend(deck.data)}",
                 [("search_clicks", "Клики из поиска Яндекса · Вебмастер", "#,##0", 1.0),
                  ("organic", "Визиты из поиска · Метрика", "#,##0", 1.0)],
                 "Клики — Яндекс Вебмастер; визиты — Метрика, источник «Переходы из поисковых систем». Месяцы, за которые "
                 "данных меньше 90% дней, на графике пустые и с прошлым месяцем не сравниваются.")


def _orders(deck: Deck) -> None:
    _trend_slide(deck, "Заказы 1С", f"Все заказы без отменённых по выгрузкам 1С: {_legend(deck.data)}",
                 [("orders", "Заказы, шт. · 1С", "#,##0", 1.0), ("revenue", "Выручка, млн ₽ · 1С", "#,##0.0", 1_000_000.0)],
                 "Выгрузки заказов 1С из папки imports, без отменённых, по дате заказа. Все клиенты, не только новые. "
                 "Месяцы до первой выгрузки на графике не показаны.")


def _maps(deck: Deck) -> None:
    _trend_slide(deck, "Яндекс Карты", f"Звонки, маршруты и переходы с карточек организации: {_legend(deck.data)}",
                 [("maps_actions", "Действия на Картах · Яндекс Бизнес", "#,##0", 1.0)],
                 "Счётчики карточек Яндекс Бизнеса: звонки, маршруты, переходы на сайт и в мессенджеры.")


def _sources(deck: Deck) -> None:
    d = deck.data
    if not d.sources:
        return
    slide = deck.slide("Откуда пришли посетители", f"Визиты по источникам, Метрика: {_vs_prev(d).lower()}",
                       "Метрика, отчёт «Источники трафика». Шесть крупнейших источников месяца.")
    names = [s["name"] for s in d.sources]
    deck.bars(slide, MARGIN, Inches(1.7), Inches(8.2), Inches(5.1), names,
              [(month_name(d.prev), [s["prev"] for s in d.sources], PREV),
               (month_name(d.month), [s["cur"] for s in d.sources], CUR)], "Визиты")
    grew = sorted((s for s in d.sources if s["cur"] > s["prev"]), key=lambda s: s["prev"] - s["cur"])[:3]
    x, w = MARGIN + Inches(8.5), W - 2 * MARGIN - Inches(8.5)
    y = Inches(1.85)
    deck.text(slide, x, y, w, Inches(0.4), "Больше всего прибавили", 16, INK, bold=True)
    y += Inches(0.55)
    for s in grew:
        pct = f" (▲{NBSP}{fmt_dec((s['cur'] - s['prev']) / s['prev'] * 100)}%)" if s["prev"] else ""
        deck.card(slide, x, y, w, Inches(1.35))
        deck.text(slide, x + Inches(0.2), y + Inches(0.15), w - Inches(0.4), Inches(0.5),
                  "+" + plural(s["cur"] - s["prev"], ("визит", "визита", "визитов")), 22, GOOD, bold=True)
        deck.text(slide, x + Inches(0.2), y + Inches(0.6), w - Inches(0.4), Inches(0.7), s["name"] + pct, 13, MUTED)
        y += Inches(1.55)
    if not grew:
        deck.text(slide, x, y, w, Inches(1), "Доли источников — на графике слева.", 14, MUTED)


def _sales_slide(deck: Deck) -> None:
    d = deck.data
    s = d.sales
    if not s:
        return
    has_prev = any(p is not None for _, _, p in s["steps"])
    slide = deck.slide("Продажи: заявки, звонки и новые клиенты",
                       f"Лиды Битрикс24 и заказы 1С — как в разделе «Продажи»: {_vs_prev(d).lower()}",
                       "Цифры — из раздела «Продажи»: заявки с сайта (формы и почта) и звонки — лиды Битрикс24 за месяц; "
                       "новые клиенты — те, у кого до обращения не было заказов в 1С. Заказ, пришедший и с сайта, и "
                       "звонком, считается один раз." + (" Воронка собрана из выгрузок лидов и заказов." if s["raw"] else ""))
    series = []
    if has_prev:
        series.append((month_name(d.prev), [p for _, _, p in s["steps"]], PREV))
    series.append((month_name(d.month), [c for _, c, _ in s["steps"]], CUR))
    deck.bars(slide, MARGIN, Inches(1.7), Inches(8.2), Inches(5.1), [n for n, _, _ in s["steps"]], series,
              "Битрикс24 → заказы 1С")
    x, w = MARGIN + Inches(8.5), W - 2 * MARGIN - Inches(8.5)
    cards = [("Сумма заказов новых клиентов · 1С", s["amount"], s["amount_prev"])]
    if s["orders"]:
        avg_prev = s["amount_prev"] / s["orders_prev"] if s["amount_prev"] and s["orders_prev"] else None
        cards.append(("Средний заказ нового клиента · 1С", s["amount"] / s["orders"], avg_prev))
    y = Inches(1.85)
    for label, cur, prev in cards:
        deck.stat(slide, x, y, w, Inches(2.2), money(cur), label, *versus("₽", cur, prev, d.prev))
        y += Inches(2.5)


def _email_slide(deck: Deck) -> None:
    d = deck.data
    e = d.email
    if not e:
        return
    slide = deck.slide("E-mail рассылки", f"UniSender и заказы 1С: {_vs_prev(d).lower()}",
                       "UniSender: открываемость — доля доставленных писем, которые открыли. Заказы после писем — "
                       "заказы 1С от получателей рассылки в окне после письма.")
    if len(e["open_trend"]) >= 2:
        deck.column_chart(slide, MARGIN, Inches(1.75), Inches(7.2), Inches(4.9), e["open_trend"], "Открыли письмо, %",
                          "0.0")
    x = MARGIN + Inches(7.6) if len(e["open_trend"]) >= 2 else MARGIN
    w = W - x - MARGIN
    cards = [
        (fmt_int(e["campaigns"]), "Рассылок за месяц", versus("", e["campaigns"], e["campaigns_prev"], d.prev)),
        (f"{fmt_dec(e['open_rate'])}%", f"Открываемость · доставлено {fmt_int(e['delivered'])}",
         versus("%", e["open_rate"], e["open_rate_prev"], d.prev)),
    ]
    if e.get("mail_orders"):
        cards.append((money(e["mail_amount"] or 0), f"Заказы после писем: {fmt_int(e['mail_orders'])}", ("", False)))
    elif e.get("click_rate") is not None:
        cards.append((f"{fmt_dec(e['click_rate'], 2)}%", "Переходы по ссылкам",
                      versus("%", e["click_rate"], e["click_rate_prev"], d.prev)))
    y, ch = Inches(1.75), Inches(1.5)
    for value, label, (delta, good) in cards:
        deck.stat(slide, x, y, w, ch, value, label, delta, good, value_size=26)
        y += ch + Inches(0.2)


def _social_slide(deck: Deck) -> None:
    d = deck.data
    s = d.social
    if not s:
        return
    slide = deck.slide("Соцсети", f"Подписчики по сетям на конец месяца: {_vs_prev(d).lower()}",
                       "SMM: подписчики — последний снимок не позже конца месяца; просмотры — публикаций, вышедших в месяце.")
    has_prev = any(p for _, _, p in s["rows"])
    series = []
    if has_prev:
        series.append((month_name(d.prev), [p for _, _, p in s["rows"]], PREV))
    series.append((month_name(d.month), [c for _, c, _ in s["rows"]], CUR))
    deck.bars(slide, MARGIN, Inches(1.7), Inches(8.2), Inches(5.1), [n for n, _, _ in s["rows"]], series, "Подписчики")
    x, w = MARGIN + Inches(8.5), W - 2 * MARGIN - Inches(8.5)
    change = (s["total"] - s["total_prev"]) / s["total_prev"] * 100 if s["total_prev"] else None
    y = Inches(1.85)
    deck.stat(slide, x, y, w, Inches(1.55), fmt_int(s["total"]), "Подписчиков во всех сетях",
              f"+{fmt_int(s['total'] - s['total_prev'])} за месяц" if change and change > 0 else "", (change or 0) > 0,
              value_size=28)
    y += Inches(1.75)
    for value, label in ((s["views"], "Просмотров публикаций месяца"), (s["posts"], "Публикаций за месяц")):
        if value:
            deck.stat(slide, x, y, w, Inches(1.35), fmt_int(value), label, value_size=26)
            y += Inches(1.55)


def _pluses(deck: Deck) -> None:
    """Плюсы из разделов отчёта — по два столбца на слайде, сколько поместится; не больше трёх слайдов."""
    d = deck.data
    if not d.pluses:
        return
    col_w = (W - 2 * MARGIN - Inches(0.4)) / 2
    text_w = col_w - Inches(0.55)
    chars = int(text_w / 914400 * 72 / (14 * 0.52))  # примерно букв в строке при 14 pt
    top, bottom = Inches(1.75), H - Inches(0.75)
    pages: list[list[list[tuple[str, str, int]]]] = [[[], []]]
    col, y = 0, top
    for section, text in d.pluses[:24]:
        lines = sum(max(1, math.ceil(len(part) / chars)) for part in text.split("\n"))
        h = int(Inches(0.3) + Pt(17) * lines + Inches(0.22))
        if y + h > bottom:
            col, y = col + 1, top
            if col == 2:
                if len(pages) == 3:
                    break
                pages.append([[], []])
                col = 0
        pages[-1][col].append((section, text, h))
        y += h
    total = len(pages)
    for n, page in enumerate(pages, 1):
        title = "Плюсы месяца" + (f" ({n} из {total})" if total > 1 else "")
        slide = deck.slide(title, f"Что получилось в {_in_month(d.month)}: выводы из разделов отчёта",
                           "Только плюсы: выводы с пометкой «Плюсы» из разделов отчёта за месяц.")
        for c, items in enumerate(page):
            x = MARGIN + c * (col_w + Inches(0.4))
            y = top
            for section, text, h in items:
                deck.badge(slide, x, y + Inches(0.02), Inches(0.36), "✓", GOOD)
                deck.text(slide, x + Inches(0.55), y, text_w, Inches(0.28), section.upper(), 11, PREV, bold=True)
                deck.text(slide, x + Inches(0.55), y + Inches(0.3), text_w, h - Inches(0.3), text, 14, TEXT)
                y += h


def _in_month(d: date) -> str:
    name = MONTHS[d.month - 1]
    return {"май": "мае", "март": "марте", "август": "августе"}.get(name, name[:-1] + "е")


def _year(deck: Deck) -> None:
    d = deck.data
    rows = [k for k in d.kpis if k.change(k.yoy) is not None and not k.partial]
    last_year = month_name(d.year_ago)
    slide = deck.slide(f"{month_name(d.month)} и {MONTHS[d.year_ago.month - 1]} {d.year_ago.year}",
                       "Основные показатели к тому же месяцу прошлого года",
                       "Одни и те же формулы для обоих лет. Показатели, которых год назад ещё не собирали "
                       "(выгрузки 1С, соцсети и др.), в сравнение не вошли." + (
                           f" Месяц ещё идёт: цифры по {d.partial_until:%d.%m}." if d.partial_until else ""))
    if not rows:
        deck.card(slide, MARGIN, Inches(2.2), W - 2 * MARGIN, Inches(2))
        deck.text(slide, MARGIN + Inches(0.4), Inches(2.2), W - 2 * MARGIN - Inches(0.8), Inches(2),
                  f"За {last_year.lower()} в дашборде нет данных по основным показателям — сравнение появится, "
                  "когда наберётся год истории.", 18, MUTED, anchor=MSO_ANCHOR.MIDDLE)
        return
    rows = rows[:10]
    table = [["Показатель", last_year, month_name(d.month), "Изменение"]]
    colors = []
    for k in rows:
        good = k.better(k.yoy)
        table.append([k.label, fmt_value(k.unit, k.yoy, k.key), fmt_value(k.unit, k.cur, k.key),
                      change_text(k.unit, k.change(k.yoy)) or "—"])
        colors.append(GOOD if good else FLAT)
    deck.table(slide, MARGIN, Inches(1.75), Inches(7.4), table, [2.9, 1.5, 1.5, 1.5], colors)
    up = sum(1 for k in rows if k.better(k.yoy))
    if up:
        y = Inches(1.75) + Inches(0.42) * len(table) + Inches(0.35)
        if y + Inches(1.1) < H - Inches(0.7):
            deck.card(slide, MARGIN, y, Inches(7.4), Inches(1.1))
            deck.badge(slide, MARGIN + Inches(0.3), y + Inches(0.3), Inches(0.5), "▲", GOOD)
            deck.text(slide, MARGIN + Inches(1.05), y, Inches(6.1), Inches(1.1),
                      [[(f"{up} из {len(rows)}", {"size": 26, "bold": True, "color": GOOD}),
                        (f"  основных показателей выше, чем в {_in_month(d.year_ago)} {d.year_ago.year}", {"size": 15})]],
                      15, INK, anchor=MSO_ANCHOR.MIDDLE)
    pct = [k for k in rows if k.unit != "%" and k.change(k.yoy) is not None][:8]
    if pct:
        deck.bars(slide, MARGIN + Inches(7.75), Inches(1.65), W - 2 * MARGIN - Inches(7.75), Inches(5.15),
                  [k.label for k in pct], [("Изменение, %", [round(k.change(k.yoy), 1) for k in pct], PREV)],
                  f"Изменение к {to_month(d.year_ago)} {d.year_ago.year}, %", '+#,##0.0"%";-#,##0.0"%";0"%"',
                  point_colors=[GOOD if k.better(k.yoy) else YOY for k in pct])


def _sources_of_numbers(deck: Deck) -> None:
    """Справка в конце: каждая цифра презентации — источник и где та же цифра в дашборде, чтобы её проверить."""
    d = deck.data
    if not d.kpis:
        return
    slide = deck.slide("Откуда цифры", f"Справка: источник каждого показателя и где он же в дашборде за "
                                       f"{MONTHS[d.month.month - 1]} {d.month.year}",
                       "Чтобы сверить цифру, откройте указанный раздел дашборда за тот же месяц. Заявки с сайта и звонки — "
                       "лиды Битрикс24; «Визиты с заявкой» — Метрика (визиты с целью-заявкой), это другая цифра.")
    rows = [["Показатель", "Источник", month_name(d.month), month_name(d.prev), "Где в дашборде"]]
    for k in d.kpis[:17]:
        where = k.where + (f" · {k.partial}" if k.partial else "")
        rows.append([k.title, k.source, fmt_value(k.unit, k.cur, k.key), fmt_value(k.unit, k.prev, k.key), where])
    deck.table(slide, MARGIN, Inches(1.65), W - 2 * MARGIN, rows, [2.75, 1.35, 1.25, 1.25, 5.53], [None] * len(d.kpis),
               row_h=0.29, size=11, right=(2, 3), name="Источники цифр")


def deck_filename(data: DeckData) -> str:
    return f"Итоги {MONTHS_FROM[data.month.month - 1]} {data.month.year} — {data.site}.pptx"

