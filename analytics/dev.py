"""Разработка: задачи доски WEEEK по этапам, за месяц и по месяцам; показатели для «Стратегии».

Этапы — по колонкам доски «Олдос»: «Бэк» — все задачи (бэклог), «Баги» — срочные ошибки на сайте, «В работе» — у
разработчика, «На тесте» — сдано разработчиком, проверяет маркетинг, «Сделано» — готово. Колонки узнаются по
названию; незнакомые — этап «другое». Дата закрытия и время на этапах — по ежедневным снимкам колонок.
"""

from __future__ import annotations

from collections.abc import Callable
from datetime import date, timedelta

import psycopg

from analytics.sources.weeek import Task, WeeekClient, find

STAGES = {"backlog": "Бэк", "bugs": "Баги", "in_progress": "В работе", "testing": "На тесте", "done": "Сделано",
          "other": "Другое"}
OPEN_STAGES = ("bugs", "in_progress", "testing", "backlog", "other")


def stage_of(column: str | None) -> str:
    c = (column or "").lower()
    if "сделан" in c or "готов" in c or "done" in c:
        return "done"
    if "тест" in c or "test" in c or "провер" in c:
        return "testing"
    if "работ" in c or "progress" in c:
        return "in_progress"
    if "баг" in c or "bug" in c or "ошиб" in c:
        return "bugs"
    if "бэк" in c or "бек" in c or "back" in c or "очеред" in c:
        return "backlog"
    return "other"


def sync(conn: psycopg.Connection, client: WeeekClient, project: str, board: str, today: date,
         log: Callable[[str], None] = print) -> int:
    p = find(client.projects(), project, "проект")
    b = find(client.boards(p["id"]), board, "доска")
    columns = {c["id"]: c["name"] for c in client.columns(b["id"])}
    tasks = client.tasks(p["id"], b["id"])
    # прошлый снимок доски: задача, созданная после него, — новая, её даты известны точно
    prev_sync = conn.execute("SELECT max(last_seen) FROM dev_tasks WHERE last_seen < %s", (today,)).fetchone()[0]
    with conn.transaction():
        for t in tasks:
            save_task(conn, t, columns, today, prev_sync)
    log(f"  WEEEK «{p['name']}» → «{b['name']}»: задач {len(tasks)}, колонок {len(columns)}")
    return len(tasks)


def save_task(conn: psycopg.Connection, t: Task, columns: dict[int, str], today: date,
              prev_sync: date | None = None) -> None:
    name = columns.get(t.column_id) if t.column_id else None
    stage = "done" if t.is_completed else stage_of(name)
    prev = conn.execute("SELECT stage, done_on FROM dev_tasks WHERE task_id = %s", (t.id,)).fetchone()
    changed_on = (t.updated_at.date() if t.updated_at else today)
    created_on = t.created_at.date() if t.created_at else None
    # создана после прошлого снимка доски — всё, что с ней было, случилось между снимками
    new_task = prev_sync is not None and created_on is not None and created_on >= prev_sync
    if prev is None:
        # первая встреча: если уже «Сделано» — дата закрытия по последнему изменению (до начала сбора — примерная)
        done_on, exact = (min(changed_on, today), new_task) if stage == "done" else (None, True)
    elif stage == "done":
        done_on, exact = (prev[1], None) if prev[1] else (today, True)
    else:
        done_on, exact = None, True  # вернули из «Сделано» в работу
    conn.execute("""
        INSERT INTO dev_tasks (task_id, title, column_id, column_name, stage, is_bug, is_completed, is_deleted, created_at,
                               updated_at, due_date, priority, done_on, done_exact, first_seen, last_seen)
        VALUES (%(id)s, %(title)s, %(col)s, %(name)s, %(stage)s, %(bug)s, %(compl)s, %(del)s, %(created)s, %(updated)s,
                %(due)s, %(prio)s, %(done)s, coalesce(%(exact)s, true), %(today)s, %(today)s)
        ON CONFLICT (task_id) DO UPDATE SET title = EXCLUDED.title, column_id = EXCLUDED.column_id,
            column_name = EXCLUDED.column_name, stage = EXCLUDED.stage, is_bug = dev_tasks.is_bug OR EXCLUDED.is_bug,
            is_completed = EXCLUDED.is_completed, is_deleted = EXCLUDED.is_deleted, updated_at = EXCLUDED.updated_at,
            due_date = EXCLUDED.due_date, priority = EXCLUDED.priority, done_on = EXCLUDED.done_on,
            done_exact = coalesce(%(exact)s, dev_tasks.done_exact), last_seen = EXCLUDED.last_seen
    """, {"id": t.id, "title": t.title, "col": t.column_id, "name": name, "stage": stage, "bug": stage == "bugs",
          "compl": t.is_completed, "del": t.is_deleted, "created": t.created_at, "updated": t.updated_at,
          "due": t.due_date, "prio": t.priority, "done": done_on, "exact": exact, "today": today})
    open_move = conn.execute("SELECT stage, entered_on FROM dev_moves WHERE task_id = %s AND left_on IS NULL",
                             (t.id,)).fetchone()
    if open_move and open_move[0] == stage:
        return
    if open_move:
        conn.execute("UPDATE dev_moves SET left_on = %s WHERE task_id = %s AND left_on IS NULL", (today, t.id))
        entered, exact = today, True
    elif new_task:  # новая: в первую колонку — с создания, в другие — с последнего изменения
        entered, exact = min(created_on if stage in ("backlog", "bugs") else max(changed_on, created_on), today), True
    else:  # до начала сбора: в первую колонку — с создания, в остальные — с последнего изменения
        start = created_on if created_on and stage in ("backlog", "bugs") else changed_on
        entered, exact = min(start, today), False
    conn.execute("""
        INSERT INTO dev_moves (task_id, column_id, column_name, stage, entered_on, exact) VALUES (%s, %s, %s, %s, %s, %s)
        ON CONFLICT (task_id, entered_on, stage) DO UPDATE SET left_on = NULL
    """, (t.id, t.column_id, name, stage, entered, exact))


# ----- отчёт -----

def _rows(conn: psycopg.Connection, sql: str, params=()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


ALIVE = "NOT is_deleted AND last_seen = (SELECT max(last_seen) FROM dev_tasks)"


def board_now(conn: psycopg.Connection, today: date) -> dict:
    """Задачи на доске сейчас по этапам: сколько, какие, сколько дней на этапе, просрочены ли."""
    tasks = _rows(conn, f"""
        SELECT t.*, m.entered_on, m.exact AS entered_exact FROM dev_tasks t
        LEFT JOIN dev_moves m ON m.task_id = t.task_id AND m.left_on IS NULL
        WHERE {ALIVE} AND t.stage <> 'done' ORDER BY t.created_at
    """)
    for t in tasks:
        t["days"] = (today - t["entered_on"]).days if t["entered_on"] else None
        t["overdue"] = bool(t["due_date"] and t["due_date"] < today)
    by_stage = {s: [t for t in tasks if t["stage"] == s] for s in OPEN_STAGES}
    return {"stages": by_stage, "open": len(tasks), "overdue": sum(t["overdue"] for t in tasks)}


def month_report(conn: psycopg.Connection, month: date) -> dict:
    nxt = (month.replace(day=28) + timedelta(days=4)).replace(day=1)
    created = _rows(conn, "SELECT * FROM dev_tasks WHERE NOT is_deleted AND created_at >= %s AND created_at < %s "
                          "ORDER BY created_at", (month, nxt))
    done = _rows(conn, "SELECT *, done_on - created_at::date AS lead_days FROM dev_tasks WHERE NOT is_deleted "
                       "AND done_on >= %s AND done_on < %s ORDER BY done_on", (month, nxt))
    lead = [d["lead_days"] for d in done if d["lead_days"] is not None]
    testing = _rows(conn, """
        SELECT avg(coalesce(left_on, current_date) - entered_on) AS days FROM dev_moves m JOIN dev_tasks t USING (task_id)
        WHERE m.stage = 'testing' AND m.exact AND t.done_on >= %s AND t.done_on < %s
    """, (month, nxt))[0]["days"]
    return {"created": created, "done": done, "bugs_created": sum(1 for c in created if c["is_bug"]),
            "bugs_done": sum(1 for d in done if d["is_bug"]), "lead_days": sum(lead) / len(lead) if lead else None,
            "testing_days": float(testing) if testing is not None else None,
            "approx": sum(1 for d in done if not d["done_exact"])}


def trend(conn: psycopg.Connection, until: date, months: int = 12) -> list[dict]:
    """По месяцам до месяца until включительно: поставлено, закрыто, открыто на конец месяца."""
    return _rows(conn, """
        WITH m AS (SELECT generate_series(date_trunc('month', %(until)s::date) - (%(months)s - 1) * interval '1 month',
                                          date_trunc('month', %(until)s::date), interval '1 month')::date AS month)
        SELECT m.month,
               (SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND created_at >= m.month
                  AND created_at < m.month + interval '1 month') AS created,
               (SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND done_on >= m.month
                  AND done_on < m.month + interval '1 month') AS done,
               (SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND created_at < m.month + interval '1 month'
                  AND (done_on IS NULL OR done_on >= m.month + interval '1 month')) AS open_end
        FROM m ORDER BY m.month
    """, {"until": until, "months": months})


def status(conn: psycopg.Connection) -> dict | None:
    row = _rows(conn, "SELECT max(last_seen) AS last, count(*) AS tasks, min(first_seen) AS first FROM dev_tasks")[0]
    return row if row["last"] else None


# ----- показатели для «Стратегии» -----

def metric(kind: str) -> Callable:
    def compute(conn, ctx, d1, d2):
        if not status(conn):
            return None
        if kind == "done":
            sql = "SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND done_on BETWEEN %(d1)s AND %(d2)s"
        elif kind == "bugs_done":
            sql = "SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND is_bug AND done_on BETWEEN %(d1)s AND %(d2)s"
        elif kind == "created":
            sql = "SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND created_at::date BETWEEN %(d1)s AND %(d2)s"
        elif kind == "lead_days":
            sql = ("SELECT avg(done_on - created_at::date) FROM dev_tasks WHERE NOT is_deleted "
                   "AND done_on BETWEEN %(d1)s AND %(d2)s")
        else:  # open_end — открытых задач на конец периода
            sql = ("SELECT count(*) FROM dev_tasks WHERE NOT is_deleted AND created_at::date <= %(d2)s "
                   "AND (done_on IS NULL OR done_on > %(d2)s)")
        value = conn.execute(sql, {"d1": d1, "d2": d2}).fetchone()[0]
        return float(value) if value is not None else None
    return compute


# ----- «Обновить сейчас» -----

def request(conn: psycopg.Connection) -> bool:
    if conn.execute("SELECT 1 FROM dev_requests WHERE done_at IS NULL").fetchone():
        return False
    conn.execute("INSERT INTO dev_requests DEFAULT VALUES")
    return True


def pending(conn: psycopg.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM dev_requests WHERE done_at IS NULL").fetchone())


def finish_requests(conn: psycopg.Connection, result: str | None, error: str | None) -> None:
    conn.execute("UPDATE dev_requests SET done_at = now(), result = %s, error = %s WHERE done_at IS NULL", (result, error))


def last_request(conn: psycopg.Connection) -> dict | None:
    rows = _rows(conn, "SELECT * FROM dev_requests ORDER BY created_at DESC LIMIT 1")
    return rows[0] if rows else None
