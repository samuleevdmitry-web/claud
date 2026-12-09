"""Стратегия на год: цели, каналы, числовые цели по кварталам с фактом из данных, KPI-блоки на квартал и год.

Всё хранится в strategy_items и редактируется на странице «Стратегия». Числовая цель канала может быть связана с
показателем из данных (METRICS) — тогда факт по кварталам и база (тот же квартал прошлого года) считаются сами;
план задаётся числом («1200») или ростом к базе («+15%»). Без связи с данными факт вносится вручную.

KPI-блоки повторяют структуру листа KPI: блок с долей, в нём пункты с долей, результатом, сроком и отметкой
«выполнено» (1/0 или процент); итог — взвешенное выполнение. Денежные суммы сюда не переносятся.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, timedelta

import psycopg

from analytics import dev, serp, smm
from analytics.strategy_seed import ADDONS, SEED

KINDS = ("goal", "channel", "field", "metric", "kpi_block", "kpi_item")
PERIODS = {"q1": "I квартал", "q2": "II квартал", "q3": "III квартал", "q4": "IV квартал", "year": "Год"}
QUARTERS = ("q1", "q2", "q3", "q4")
# Что можно менять у элемента каждого вида (кроме title — он есть у всех).
FIELDS = {
    "goal": (),
    "channel": ("goal", "actions", "how"),
    "field": ("value",),
    "metric": ("metric", "unit", "direction", "baseline", "note", *(f"t_{q}" for q in QUARTERS),
               *(f"a_{q}" for q in QUARTERS)),
    "kpi_block": ("weight",),
    "kpi_item": ("weight", "result", "deadline", "done", "comment"),
}
PARENT = {"field": "channel", "metric": "channel", "kpi_item": "kpi_block"}


# ----- показатели из данных -----

@dataclass(frozen=True)
class Metric:
    title: str
    unit: str
    direction: str  # up — больше лучше, down — меньше лучше
    compute: Callable[[psycopg.Connection, dict, date, date], float | None]
    note: str = ""


def _scalar(conn: psycopg.Connection, sql: str, params: dict) -> float | None:
    row = conn.execute(sql, params).fetchone()
    return float(row[0]) if row and row[0] is not None else None


def _metrika(column: str, slice_: str = "total", dim: str | None = None):
    def compute(conn, ctx, d1, d2):
        if not ctx.get("counter_id"):
            return None
        return _scalar(conn, f"""
            SELECT sum({column}) FROM metrika_kpi
            WHERE counter_id = %(c)s AND audience = %(a)s AND grain = 'month' AND slice = %(s)s
              AND (%(dim)s::text IS NULL OR dim_key = %(dim)s) AND period_start BETWEEN %(d1)s AND %(d2)s
        """, {"c": ctx["counter_id"], "a": ctx.get("audience", "humans"), "s": slice_, "dim": dim, "d1": d1, "d2": d2})
    return compute


def _conversion(conn, ctx, d1, d2):
    visits, leads = _metrika("visits")(conn, ctx, d1, d2), _metrika("leads")(conn, ctx, d1, d2)
    return 100.0 * leads / visits if visits and leads is not None else None


def _search_clicks(conn, ctx, d1, d2):
    if not ctx.get("host_id"):
        return None
    return _scalar(conn, "SELECT sum(clicks) FROM webmaster_search_daily WHERE host_id = %(h)s AND date BETWEEN %(d1)s AND %(d2)s",
                   {"h": ctx["host_id"], "d1": d1, "d2": d2})


def _brand_demand(conn, ctx, d1, d2):
    if not ctx.get("region_id"):
        return None
    return _scalar(conn, """
        SELECT sum(demand) FROM wordstat_groups_monthly
        WHERE kind = 'brand' AND region_id = %(r)s AND month BETWEEN %(d1)s AND %(d2)s
    """, {"r": ctx["region_id"], "d1": d1, "d2": d2})


def _top10(conn, ctx, d1, d2):
    if not ctx.get("project"):
        return None
    return _scalar(conn, """
        SELECT top10 FROM rabbit_daily WHERE project = %(p)s AND date BETWEEN %(d1)s AND %(d2)s ORDER BY date DESC LIMIT 1
    """, {"p": ctx["project"], "d1": d1, "d2": d2})


def _maps(conn, ctx, d1, d2):
    if not ctx.get("maps"):
        return None
    return _scalar(conn, """
        SELECT sum(calls + routes + site + messengers) FROM maps_monthly
        WHERE counter_id = ANY (%(m)s) AND audience = 'all' AND month BETWEEN %(d1)s AND %(d2)s
    """, {"m": list(ctx["maps"]), "d1": d1, "d2": d2})


_MAILING = "NOT coalesce(l.title, '') ~* '(сотрудник|тест)'"


def _email(column: str):
    def compute(conn, ctx, d1, d2):
        return _scalar(conn, f"""
            SELECT 100.0 * sum(s.{column}) / nullif(sum(s.delivered), 0)
            FROM unisender_campaigns c JOIN unisender_stats s USING (campaign_id)
            LEFT JOIN unisender_lists l ON l.list_id = c.list_id
            WHERE {_MAILING} AND c.start_time >= %(d1)s AND c.start_time < (%(d2)s::date + 1)
        """, {"d1": d1, "d2": d2})
    return compute


_NOT_CANCELLED = "coalesce(status, '') !~* '(отмен|аннул)'"


def _orders(expr: str):
    def compute(conn, ctx, d1, d2):
        return _scalar(conn, f"""
            SELECT {expr} FROM orders_1c WHERE order_date BETWEEN %(d1)s AND %(d2)s AND {_NOT_CANCELLED}
            HAVING count(*) > 0
        """, {"d1": d1, "d2": d2})
    return compute


def _serp(engine: str, n: int):
    def compute(conn, ctx, d1, d2):
        return serp.top10_count(conn, ctx["project"], engine, d1, d2, n) if ctx.get("project") else None
    return compute


METRICS: dict[str, Metric] = {
    "visits": Metric("Визиты на сайт (без роботов)", "визитов", "up", _metrika("visits"),
                     "Метрика, «только люди». С августа 2026 Метрика не отделяла роботов — база III–IV кв. 2026 завышена."),
    "leads": Metric("Визиты с заявкой (Метрика)", "визитов", "up", _metrika("leads"),
                    "Визиты с целью-заявкой, Метрика. Не лиды Битрикс24: те — в разделе «Продажи»."),
    "conversion": Metric("Конверсия сайта в заявку", "%", "up", _conversion),
    "organic": Metric("Визиты из поиска", "визитов", "up", _metrika("visits", "source", "organic")),
    "search_clicks": Metric("Клики из поиска Яндекса", "кликов", "up", _search_clicks, "Вебмастер."),
    "brand_demand": Metric("Брендовый спрос", "запросов", "up", _brand_demand, "Вордстат, фразы бренда из wordstat.toml."),
    "top10": Metric("Запросов в ТОП-10", "запросов", "up", _top10, "RabbitSeo, последний день квартала."),
    "serp_top10_yandex": Metric("Ключей в ТОП-10 Яндекса", "ключей", "up", _serp("yandex", 10),
                                "Arsenkin: последний съём выдачи в квартале."),
    "serp_top3_yandex": Metric("Ключей в ТОП-3 Яндекса", "ключей", "up", _serp("yandex", 3),
                               "Arsenkin: последний съём выдачи в квартале."),
    "serp_top10_google": Metric("Ключей в ТОП-10 Google", "ключей", "up", _serp("google", 10),
                                "Arsenkin: последний съём выдачи в квартале."),
    "dev_done": Metric("Задач по сайтам закрыто", "задач", "up", dev.metric("done"), "WEEEK: перешли в «Сделано»."),
    "dev_bugs_done": Metric("Багов закрыто", "задач", "up", dev.metric("bugs_done"), "WEEEK: задачи из колонки «Баги»."),
    "dev_created": Metric("Задач по сайтам поставлено", "задач", "up", dev.metric("created"), "WEEEK: созданы в квартале."),
    "dev_lead_days": Metric("Срок задачи: от постановки до «Сделано»", "дней", "down", dev.metric("lead_days"),
                            "WEEEK: в среднем по закрытым в квартале."),
    "dev_open_end": Metric("Открытых задач на конец квартала", "задач", "down", dev.metric("open_end"),
                           "WEEEK: не в «Сделано» на последний день квартала."),
    "ad": Metric("Визиты из рекламы", "визитов", "up", _metrika("visits", "source", "ad")),
    "ad_leads": Metric("Заявки из рекламы", "заявок", "up", _metrika("leads", "source", "ad")),
    "social": Metric("Визиты из соцсетей", "визитов", "up", _metrika("visits", "source", "social")),
    "smm_followers": Metric("Подписчики в соцсетях", "подписчиков", "up", smm.metric("followers"),
                            "SMM: Telegram, MAX, ВКонтакте, YouTube, Дзен — на конец квартала."),
    **{f"smm_followers_{n}": Metric(f"Подписчики: {label}", "подписчиков", "up", smm.metric("followers", n),
                                    "SMM: на конец квартала.") for n, label in smm.NETWORKS.items()},
    "smm_posts": Metric("Публикаций в соцсетях", "публикаций", "up", smm.metric("posts"), "SMM: все сети."),
    "smm_dzen_views": Metric("Дзен: просмотры", "просмотров", "up", smm.metric("dzen_pageviews"),
                             "Метрика канала Дзена: просмотры страниц канала и публикаций за квартал."),
    "smm_views": Metric("Просмотры публикаций в соцсетях", "просмотров", "up", smm.metric("views"),
                        "SMM: просмотры публикаций, вышедших в квартале."),
    "smm_visits": Metric("Переходы на сайт из соцсетей", "визитов", "up", smm.metric("visits"),
                         "Метрика: ВКонтакте, YouTube, Telegram, MAX, Дзен."),
    "smm_leads": Metric("Заявки из соцсетей", "заявок", "up", smm.metric("leads"),
                        "Метрика: визиты из соцсетей с целью-заявкой."),
    "email_visits": Metric("Визиты из рассылок", "визитов", "up", _metrika("visits", "source", "email")),
    "email_open": Metric("Открываемость рассылок", "%", "up", _email("read_unique"), "UniSender, без рассылок сотрудникам."),
    "email_click": Metric("Переходы из писем", "%", "up", _email("clicked_unique"), "UniSender: доля доставленных писем."),
    "maps_actions": Metric("Звонки, маршруты и переходы с Карт", "действий", "up", _maps, "Счётчики карточек Яндекс Бизнеса."),
    "orders": Metric("Заказы 1С", "заказов", "up", _orders("count(*)"), "Без отменённых; выгрузки 1С из папки imports."),
    "revenue": Metric("Выручка по заказам 1С", "₽", "up", _orders("sum(amount)")),
    "clients": Metric("Активные клиенты (АКБ)", "клиентов", "up",
                      _orders("count(DISTINCT coalesce(company_key, client_hash, order_no))"),
                      "Клиенты с заказом в квартале."),
}


def quarter_range(year: int, q: str) -> tuple[date, date]:
    n = QUARTERS.index(q)
    end = date(year + 1, 1, 1) if n == 3 else date(year, 3 * n + 4, 1)
    return date(year, 3 * n + 1, 1), end - timedelta(days=1)


def parse_number(text) -> float | None:
    if text is None:
        return None
    s = str(text).strip().replace(" ", "").replace(" ", "").replace(",", ".")
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def target_value(text: str | None, base: float | None) -> float | None:
    """План: число или изменение к базе («+15%», «-10%»)."""
    s = (text or "").strip().replace(" ", "").replace(",", ".")
    m = re.fullmatch(r"([+-]\d+(?:\.\d+)?)%", s)
    if m:
        return base * (1 + float(m.group(1)) / 100) if base is not None else None
    return parse_number(s)


def done_value(text) -> float | None:
    """Выполнение пункта KPI: 1/0, доля (0,5) или процент (50%)."""
    s = str(text or "").strip().replace(",", ".")
    if not s:
        return None
    if s.endswith("%"):
        v = parse_number(s[:-1])
        return None if v is None else max(0.0, min(v / 100, 1.0))
    v = parse_number(s)
    if v is None:
        return None
    return max(0.0, min(v / 100 if v > 1 else v, 1.0))


# ----- хранение -----

def _rows(conn: psycopg.Connection, sql: str, params) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def items(conn: psycopg.Connection, year: int, deleted: bool = False) -> list[dict]:
    return _rows(conn, f"SELECT * FROM strategy_items WHERE year = %s AND deleted_at IS {'NOT ' if deleted else ''}NULL "
                       "ORDER BY position, item_id", (year,))


def add(conn: psycopg.Connection, year: int, kind: str, title: str, parent_id: int | None = None,
        body: dict | None = None) -> int:
    if kind not in KINDS:
        raise ValueError(kind)
    if kind in PARENT:
        parent = conn.execute("SELECT kind FROM strategy_items WHERE item_id = %s AND year = %s AND deleted_at IS NULL",
                              (parent_id, year)).fetchone()
        if not parent or parent[0] != PARENT[kind]:
            raise ValueError("нет родителя")
    else:
        parent_id = None
    position = conn.execute("SELECT coalesce(max(position), 0) + 1 FROM strategy_items WHERE year = %s AND kind = %s "
                            "AND parent_id IS NOT DISTINCT FROM %s", (year, kind, parent_id)).fetchone()[0]
    return conn.execute("""
        INSERT INTO strategy_items (year, kind, parent_id, position, title, body) VALUES (%s, %s, %s, %s, %s, %s)
        RETURNING item_id
    """, (year, kind, parent_id, position, title.strip()[:500], json.dumps(body or {}, ensure_ascii=False))).fetchone()[0]


def save(conn: psycopg.Connection, item_id: int, values: dict[str, str]) -> bool:
    row = conn.execute("SELECT kind, body FROM strategy_items WHERE item_id = %s", (item_id,)).fetchone()
    if not row:
        return False
    kind, body = row
    body = dict(body or {})
    for key in FIELDS[kind]:
        if key in values:
            body[key] = values[key].strip()[:5000]
    if kind == "metric" and body.get("metric") and body["metric"] not in METRICS:
        body["metric"] = ""
    title = values.get("title")
    conn.execute("UPDATE strategy_items SET title = coalesce(%s, title), body = %s, updated_at = now() WHERE item_id = %s",
                 (title.strip()[:500] if title is not None else None, json.dumps(body, ensure_ascii=False), item_id))
    return True


def delete(conn: psycopg.Connection, item_id: int, restore: bool = False) -> None:
    """Удалить (или вернуть) элемент вместе с вложенными — запись остаётся, её можно вернуть."""
    conn.execute(f"""
        UPDATE strategy_items SET deleted_at = {'NULL' if restore else 'now()'}, updated_at = now()
        WHERE item_id = %(i)s OR parent_id = %(i)s
    """, {"i": item_id})


def copy_period(conn: psycopg.Connection, year: int, source: str, target: str) -> int:
    """Скопировать KPI-блоки с пунктами из одного периода в другой (отметки о выполнении — пустые)."""
    blocks = [b for b in items(conn, year) if b["kind"] == "kpi_block" and b["body"].get("period") == source]
    all_items = items(conn, year)
    n = 0
    for b in blocks:
        new_id = add(conn, year, "kpi_block", b["title"], body={**b["body"], "period": target})
        for it in all_items:
            if it["kind"] == "kpi_item" and it["parent_id"] == b["item_id"]:
                add(conn, year, "kpi_item", it["title"], new_id, {**it["body"], "done": "", "comment": ""})
                n += 1
    return n


def seed(conn: psycopg.Connection, year: int) -> bool:
    """Стартовая стратегия года — один раз; потом всё в руках владельца."""
    if year not in SEED or conn.execute("SELECT 1 FROM strategy_seeded WHERE year = %s", (year,)).fetchone():
        return False
    with conn.transaction():
        conn.execute("INSERT INTO strategy_seeded (year) VALUES (%s)", (year,))
        data = SEED[year]
        for text in data["goals"]:
            add(conn, year, "goal", text)
        for ch in data["channels"]:
            cid = add(conn, year, "channel", ch["title"], body={k: ch.get(k, "") for k in ("goal", "actions", "how")})
            for title, value in ch.get("fields", []):
                add(conn, year, "field", title, cid, {"value": value})
            for m in ch.get("metrics", []):
                _add_metric(conn, year, cid, m)
        for period, blocks in data["kpi"].items():
            for title, weight, kpis in blocks:
                bid = add(conn, year, "kpi_block", title, body={"period": period, "weight": weight})
                for t, w, result, deadline in kpis:
                    add(conn, year, "kpi_item", t, bid, {"weight": w, "result": result, "deadline": deadline})
    return True


def _add_metric(conn: psycopg.Connection, year: int, channel_id: int, m: dict) -> int:
    key = m.get("metric", "")
    spec = METRICS.get(key)
    return add(conn, year, "metric", m.get("title") or (spec.title if spec else ""), channel_id, {
        "metric": key, "unit": m.get("unit") or (spec.unit if spec else ""),
        "direction": spec.direction if spec else "up", "note": m.get("note", ""),
        **{f"t_{q}": t for q, t in zip(QUARTERS, m.get("targets", ("", "", "", "")))}})


def seed_addons(conn: psycopg.Connection, year: int) -> list[str]:
    """Дополнения к уже созданной стратегии (новые показатели в канал) — каждое один раз.

    Канал ищется по началу названия; если владелец его удалил или переименовал — дополнение пропускается.
    """
    done = []
    for name, channel, metrics in ADDONS.get(year, []):
        with conn.transaction():
            if conn.execute("INSERT INTO strategy_addons (year, addon) VALUES (%s, %s) ON CONFLICT DO NOTHING RETURNING 1",
                            (year, name)).fetchone() is None:
                continue
            row = conn.execute("SELECT item_id FROM strategy_items WHERE year = %s AND kind = 'channel' "
                               "AND deleted_at IS NULL AND title ILIKE %s ORDER BY position LIMIT 1",
                               (year, channel + "%")).fetchone()
            if row:
                for m in metrics:
                    _add_metric(conn, year, row[0], m)
                done.append(name)
    return done


# ----- страница -----

def metric_rows(conn: psycopg.Connection, year: int, metrics: list[dict], ctx: dict, today: date) -> list[dict]:
    """Числовые цели: база (тот же квартал прошлого года), план, факт и выполнение по кварталам."""
    cache: dict[tuple, float | None] = {}

    def value(key, d1, d2):
        if (key, d1) not in cache:
            try:
                cache[key, d1] = METRICS[key].compute(conn, ctx, d1, d2)
            except psycopg.Error:
                cache[key, d1] = None
        return cache[key, d1]

    out = []
    for m in metrics:
        body = m["body"]
        key = body.get("metric") or ""
        spec = METRICS.get(key)
        direction = body.get("direction") or (spec.direction if spec else "up")
        quarters = []
        for q in QUARTERS:
            d1, d2 = quarter_range(year, q)
            p1, p2 = quarter_range(year - 1, q)
            started, finished = today >= d1, today > d2
            base = parse_number(body.get("baseline")) if body.get("baseline") else (value(key, p1, p2) if spec else None)
            fact = (value(key, d1, min(d2, today)) if spec and started else None)
            if fact is None:
                fact = parse_number(body.get(f"a_{q}"))
            plan = target_value(body.get(f"t_{q}"), base)
            pct = None
            if plan and fact is not None:
                pct = 100.0 * (fact / plan if direction == "up" else (plan / fact if fact else 0))
            quarters.append({"q": q, "base": base, "plan": plan, "plan_text": body.get(f"t_{q}") or "", "fact": fact,
                             "pct": pct, "running": started and not finished, "future": not started,
                             "manual": not spec})
        out.append({**m, "spec": spec, "direction": direction, "quarters": quarters})
    return out


def kpi_summary(blocks: list[dict]) -> dict:
    """Итог KPI периода: сумма долей блоков и взвешенное выполнение (внутри блока — по долям пунктов)."""
    total_weight = sum(parse_number(b["body"].get("weight")) or 0 for b in blocks)
    score = 0.0
    for b in blocks:
        bw = parse_number(b["body"].get("weight")) or 0
        items_ = b["rows"]
        iw = sum(parse_number(i["body"].get("weight")) or 0 for i in items_)
        done = sum((parse_number(i["body"].get("weight")) or 0) * (done_value(i["body"].get("done")) or 0) for i in items_)
        b["done_pct"] = 100.0 * done / iw if iw else None
        b["items_weight"] = iw
        score += bw * (done / iw if iw else 0)
    return {"weight": total_weight, "score": 100.0 * score / total_weight if total_weight else None}
