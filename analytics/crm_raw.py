"""Воронка месяца по выгрузкам лидов Битрикс24, когда готовой сводки «лиды → заказы 1С» нет.

Лид сводится с заказами 1С по клиенту:
- точно — общая почта или телефон (из лида или из заказа);
- вероятно — тот же ИНН (у лида или у компании Б24 с общей почтой или телефоном);
- возможно — то же название компании (без формы собственности).
Найденный заказ тянет за собой все заказы того же клиента 1С. Заказы до лида — признак действующего клиента:
такие лиды в продажи новых клиентов не входят (как в сводке по звонкам). Заказы после лида — в течение WINDOW_DAYS.

Посчитанное пишется в те же таблицы, что и сводки (crm_form_leads, crm_call_leads, crm_call_orders), с пометкой
origin = 'raw' — поэтому раздел «Продажи», воронка, выводы и отчёт за месяц работают без изменений. Сводка за месяц,
загруженная позже, заменяет посчитанное.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta

import psycopg

from analytics.insights import CLOSED_STATUSES

WINDOW_DAYS = 60
MIN_MONTH_ORDERS = 300  # заказов 1С за месяц лида: меньше — заказы месяца выгружены не целиком, воронку не строим
CANCELLED = "coalesce(status, '') ~* '(отмен|аннул)'"
MATCH = {1: "точно", 2: "вероятно", 3: "возможно"}


@dataclass
class Order:
    order_no: str
    order_date: date
    amount: float
    status: str | None
    client: str | None


@dataclass
class Index:
    orders: dict[str, Order] = field(default_factory=dict)
    by_email: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_phone: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_company: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_inn: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    by_client: dict[str, set[str]] = field(default_factory=lambda: defaultdict(set))
    # компании Б24 по почте и телефону: (отпечаток названия, ИНН)
    comp_by_email: dict[str, set[tuple]] = field(default_factory=lambda: defaultdict(set))
    comp_by_phone: dict[str, set[tuple]] = field(default_factory=lambda: defaultdict(set))


def load_index(conn: psycopg.Connection) -> Index:
    ix = Index()
    for no, day, amount, status, client, emails, phones, company, inn in conn.execute(f"""
        SELECT order_no, order_date, amount, status, client_hash, email_hashes, phone_hashes, company_key, inn_hash
        FROM orders_1c WHERE NOT {CANCELLED}
    """).fetchall():
        ix.orders[no] = Order(no, day, float(amount or 0), status, client or company)
        for h in emails or ():
            ix.by_email[h].add(no)
        for h in phones or ():
            ix.by_phone[h].add(no)
        if company:
            ix.by_company[company].add(no)
        if inn:
            ix.by_inn[inn].add(no)
        if client or company:
            ix.by_client[client or company].add(no)
    for email, phone, company, inn in conn.execute("""
        SELECT cc.email_hash, cc.phone_hash, c.company_key, c.inn_hash
        FROM company_contacts cc JOIN companies c USING (company_id)
        WHERE c.company_key IS NOT NULL OR c.inn_hash IS NOT NULL
    """).fetchall():
        if email:
            ix.comp_by_email[email].add((company, inn))
        if phone:
            ix.comp_by_phone[phone].add((company, inn))
    return ix


def client_orders(ix: Index, emails, phones, company: str | None, inn: str | None) -> tuple[dict[str, int], int | None]:
    """Заказы клиента лида: номер → сила совпадения (1 точно, 2 вероятно, 3 возможно) и лучшая сила."""
    found: dict[str, int] = {}

    def add(numbers, strength):
        for no in numbers:
            found[no] = min(found.get(no, 9), strength)

    companies, inns = {company} - {None}, {inn} - {None}
    for h in emails:
        add(ix.by_email.get(h, ()), 1)
        for c, i in ix.comp_by_email.get(h, ()):
            companies.add(c)
            inns.add(i)
    for h in phones:
        add(ix.by_phone.get(h, ()), 1)
        for c, i in ix.comp_by_phone.get(h, ()):
            companies.add(c)
            inns.add(i)
    for i in inns - {None}:
        add(ix.by_inn.get(i, ()), 2)
    for c in companies - {None}:
        add(ix.by_company.get(c, ()), 3)
    # все заказы того же клиента 1С — с силой найденного заказа
    for no, strength in list(found.items()):
        client = ix.orders[no].client if no in ix.orders else None
        if client:
            add(ix.by_client.get(client, ()), strength)
    found = {no: s for no, s in found.items() if no in ix.orders}
    return found, (min(found.values()) if found else None)


def months_with_orders(conn: psycopg.Connection) -> set[date]:
    return {m for (m,) in conn.execute(f"""
        SELECT date_trunc('month', order_date)::date FROM orders_1c WHERE NOT {CANCELLED}
        GROUP BY 1 HAVING count(*) >= %s
    """, (MIN_MONTH_ORDERS,)).fetchall()}


def rebuild(conn: psycopg.Connection, log: Callable[[str], None] = print) -> list[str]:
    """Пересчитывает воронку по выгрузкам лидов за каждый месяц, где нет готовой сводки. Возвращает итоги."""
    pairs = conn.execute("SELECT DISTINCT month, channel FROM b24_leads WHERE channel IN ('form', 'call') "
                         "ORDER BY 1, 2").fetchall()
    if not pairs:
        return []
    summaries = {(m, k) for m, k in conn.execute(
        "SELECT DISTINCT month, kind FROM crm_imports WHERE kind IN ('forms', 'calls')").fetchall()}
    covered = months_with_orders(conn)
    ix = load_index(conn)
    out = []
    for month, channel in pairs:
        kind = "forms" if channel == "form" else "calls"
        name = "лиды с сайта" if channel == "form" else "звонки"
        with conn.transaction():
            if channel == "form":
                conn.execute("DELETE FROM crm_form_leads WHERE month = %s AND origin = 'raw'", (month,))
            else:
                conn.execute("DELETE FROM crm_call_leads WHERE month = %s AND origin = 'raw'", (month,))
                conn.execute("DELETE FROM crm_call_orders WHERE month = %s AND origin = 'raw'", (month,))
            if (month, kind) in summaries:
                continue  # есть готовая сводка за месяц — она главнее
            if month not in covered:
                out.append(f"{name} за {month:%m.%Y}: воронка не построена — заказов 1С за этот месяц меньше "
                           f"{MIN_MONTH_ORDERS}, положите выгрузку заказов месяца")
                continue
            leads = conn.execute("""
                SELECT lead_id, created_at, stage, call_type, responsible, line, email_hashes, phone_hashes,
                       company_key, inn_hash
                FROM b24_leads WHERE month = %s AND channel = %s ORDER BY created_at, lead_id
            """, (month, channel)).fetchall()
            stats = _write(conn, ix, month, channel, leads)
        amount = f"{stats['amount']:,.0f}".replace(",", " ")
        out.append(f"{name} за {month:%m.%Y}: лидов {stats['leads']}, нашлись в 1С с заказом после лида "
                   f"{stats['found']} (новые клиенты {stats['new']}, действующие {stats['existing']}), заказов "
                   f"новых клиентов {stats['orders']} на {amount} ₽; сведение: точно {stats['match'][1]}, "
                   f"по ИНН {stats['match'][2]}, по названию {stats['match'][3]}")
    for line in out:
        log(f"  воронка: {line}")
    return out


def _write(conn: psycopg.Connection, ix: Index, month: date, channel: str, leads: list[tuple]) -> dict:
    stats = {"leads": len(leads), "found": 0, "new": 0, "existing": 0, "orders": 0, "amount": 0.0,
             "match": {1: 0, 2: 0, 3: 0}}
    form_rows, call_rows, order_rows, seen_orders = [], [], [], set()
    for lead_id, created, stage, call_type, responsible, line, emails, phones, company, inn in leads:
        day = created.date()
        found, best = client_orders(ix, emails or (), phones or (), company, inn)
        before = [ix.orders[no] for no in found if ix.orders[no].order_date < day]
        after = sorted((ix.orders[no] for no in found if day <= ix.orders[no].order_date <= day + timedelta(days=WINDOW_DAYS)),
                       key=lambda o: (o.order_date, o.order_no))
        category = "existing" if before else "new"
        if after:
            stats["found"] += 1
            stats["match"][best] += 1
            stats[category] += 1
            if category == "new":
                stats["orders"] += len(after)
                stats["amount"] += sum(o.amount for o in after)
        if channel == "form":
            form_rows.append((
                lead_id, month, created, stage, bool(after), len(after), sum(o.amount for o in after),
                sum(o.amount for o in after if o.status in CLOSED_STATUSES), after[0].order_date if after else None,
                MATCH.get(best) if after else None, None, [o.order_no for o in after], category if after else None,
                list(emails or ()), (phones or [None])[0]))
        else:
            call_rows.append((lead_id, month, created, call_type or "Входящий", stage, responsible, line, bool(after),
                              (phones or [None])[0]))
            for o in after:
                if o.order_no not in seen_orders:
                    seen_orders.add(o.order_no)
                    order_rows.append((month, o.order_no, category, o.order_date, o.amount, o.status, lead_id, None))
    with conn.cursor() as cur:
        if form_rows:
            cur.executemany(
                "INSERT INTO crm_form_leads (lead_id, month, created_at, stage, in_1c, orders, amount, closed, first_order,"
                " match, manager_1c, order_nos, category, email_hashes, phone_hash, origin)"
                " VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, 'raw')"
                " ON CONFLICT (lead_id) DO NOTHING", form_rows)
        if call_rows:
            cur.executemany(
                "INSERT INTO crm_call_leads (lead_id, month, called_at, call_type, stage, responsible, line, in_1c,"
                " phone_hash, origin) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 'raw') ON CONFLICT (lead_id) DO NOTHING",
                call_rows)
        if order_rows:
            cur.executemany(
                "INSERT INTO crm_call_orders (month, order_no, category, order_date, amount, status_1c, lead_id,"
                " manager_1c, origin) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'raw') ON CONFLICT DO NOTHING", order_rows)
    return stats


def is_raw(conn: psycopg.Connection, month: date) -> bool:
    """Воронка месяца посчитана дашбордом по выгрузкам лидов (а не взята из готовой сводки)."""
    return bool(conn.execute(
        "SELECT 1 FROM crm_form_leads WHERE month = %(m)s AND origin = 'raw' UNION ALL "
        "SELECT 1 FROM crm_call_leads WHERE month = %(m)s AND origin = 'raw' LIMIT 1", {"m": month}).fetchone())


def shipments(conn: psycopg.Connection, month: date) -> dict | None:
    """Отгрузки 1С за месяц: всего, по заказам этого месяца и прошлых, отгружено полностью."""
    row = conn.execute("""
        SELECT count(*), sum(s.amount),
               count(*) FILTER (WHERE o.order_date >= %(m)s), sum(s.amount) FILTER (WHERE o.order_date >= %(m)s),
               count(*) FILTER (WHERE o.order_date < %(m)s), sum(s.amount) FILTER (WHERE o.order_date < %(m)s),
               count(*) FILTER (WHERE s.fully_shipped)
        FROM order_shipments s LEFT JOIN orders_1c o USING (order_no)
        WHERE s.month = %(m)s AND s.amount > 0
    """, {"m": month}).fetchone()
    if not row or not row[0]:
        return None
    by_month = conn.execute("""
        SELECT date_trunc('month', o.order_date)::date AS m, count(*), sum(s.amount)
        FROM order_shipments s JOIN orders_1c o USING (order_no)
        WHERE s.month = %s AND s.amount > 0 GROUP BY 1 ORDER BY 1 DESC
    """, (month,)).fetchall()
    return {"orders": row[0], "amount": float(row[1] or 0), "this_orders": row[2], "this_amount": float(row[3] or 0),
            "prev_orders": row[4], "prev_amount": float(row[5] or 0), "full": row[6],
            "by_month": [{"month": m, "orders": n, "amount": float(a or 0)} for m, n, a in by_month]}
