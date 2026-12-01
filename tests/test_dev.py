"""WEEEK: клиент, сбор задач с историей колонок, отчёт «Разработка» и показатели для «Стратегии»."""

import os
from datetime import date

import pytest

from analytics import db, dev
from analytics.sources import weeek
from analytics.sources.weeek import WeeekClient, WeeekError

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")

COLUMNS = [{"id": 1, "name": "Бэк", "boardId": 7}, {"id": 2, "name": "Баги", "boardId": 7},
           {"id": 3, "name": "В работе", "boardId": 7}, {"id": 4, "name": "На тесте", "boardId": 7},
           {"id": 5, "name": "Сделано", "boardId": 7}]


def task(i, column, created="2026-11-02T10:00:00Z", updated="2026-11-20T10:00:00Z", due=None, **kw):
    return {"id": i, "title": f"Задача {i}", "locations": [{"projectId": 3, "boardId": 7, "boardColumnId": column}],
            "isCompleted": False, "isDeleted": False, "createdAt": created, "updatedAt": updated, "dueDate": due, **kw}


class Resp:
    def __init__(self, status, data):
        self.status_code, self.data, self.text = status, data, str(data)

    def json(self):
        return self.data


BOOL = (0, 1, "0", "1")  # как проверка boolean в WEEEK (True == 1): слово «true» — ошибка 422


class FakeWeeek:
    def __init__(self, tasks, status=200, no_all=False):
        self.tasks_data, self.status, self.calls, self.headers, self.no_all = tasks, status, [], {}, no_all

    def get(self, url, params=None, timeout=None):
        path = url.split("/public/v1", 1)[1]
        self.calls.append((path, dict(params or {})))
        if self.status != 200:
            return Resp(self.status, {})
        if path == "/tm/projects":
            return Resp(200, {"success": True, "projects": [{"id": 3, "name": "Разработка"}, {"id": 4, "title": "Маркетинг"}]})
        if path == "/tm/boards":
            return Resp(200, {"success": True, "boards": [{"id": 7, "name": "Олдос", "projectId": 3}]})
        if path == "/tm/board-columns":
            return Resp(200, {"success": True, "boardColumns": COLUMNS})
        for flag in ("all", "completed"):
            if flag in params and (params[flag] not in BOOL or (flag == "all" and self.no_all)):
                return Resp(422, {"success": False, "errors": {flag: [f"The {flag} field must be true or false."]}})
        if str(params.get("all")) == "1":
            data = self.tasks_data
        elif str(params.get("completed")) == "1":
            data = [t for t in self.tasks_data if t["isCompleted"] and not t["isDeleted"]]
        else:
            data = [t for t in self.tasks_data if not t["isCompleted"] and not t["isDeleted"]]
        offset, per = int(params["offset"]), int(params["perPage"])
        page = data[offset:offset + per]
        return Resp(200, {"success": True, "tasks": page, "hasMore": offset + per < len(data)})


def test_client_reads_board_and_paginates():
    api = FakeWeeek([task(i, 1) for i in range(150)])
    client = WeeekClient("t", session=api)
    assert api.headers["Authorization"] == "Bearer t"
    assert weeek.find(client.projects(), "  разработка ", "проект")["id"] == 3
    with pytest.raises(WeeekError, match="«Маркетинг»"):
        weeek.find(client.projects(), "Продажи", "проект")
    tasks = client.tasks(3, 7)
    assert len(tasks) == 150 and [c[1]["offset"] for c in api.calls if c[0] == "/tm/tasks"] == [0, 100]
    assert api.calls[-1][1]["all"] == 1
    # WEEEK не принял all — открытые и закрытые задачи двумя запросами
    strict = FakeWeeek([task(1, 1), task(2, 5, isCompleted=True), task(3, 3, isDeleted=True)], no_all=True)
    assert sorted(t.id for t in WeeekClient("t", session=strict).tasks(3, 7)) == [1, 2]
    assert [c[1].get("completed") for c in strict.calls if c[0] == "/tm/tasks"] == [None, None, 1]
    old = weeek.parse_task({"id": 9, "title": "Старый формат", "boardColumnId": 4, "completed": True})
    assert old.column_id == 4 and old.is_completed
    with pytest.raises(WeeekError, match="WEEEK_TOKEN"):
        WeeekClient("")
    with pytest.raises(WeeekError, match="не принял токен"):
        WeeekClient("t", session=FakeWeeek([], status=401)).projects()


def test_stage_names():
    assert [dev.stage_of(c["name"]) for c in COLUMNS] == ["backlog", "bugs", "in_progress", "testing", "done"]
    assert dev.stage_of("Идеи") == "other"


@needs_db
def test_sync_tracks_columns_done_dates_and_metrics():
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        day1 = [task(1, 1), task(2, 2, due="2026-11-20"), task(3, 3), task(4, 4),
                task(5, 5, updated="2026-11-15T09:00:00Z"), task(6, 1, isDeleted=True)]
        dev.sync(conn, WeeekClient("t", session=FakeWeeek(day1)), "Разработка", "Олдос", date(2026, 11, 24), log=lambda _: None)
        # задача 5 уже была «Сделано» — дата закрытия примерная, по последнему изменению
        row = conn.execute("SELECT done_on, done_exact FROM dev_tasks WHERE task_id = 5").fetchone()
        assert row == (date(2026, 11, 15), False)
        # на следующий день: баг взят в работу, задача 3 — на тест, задача 4 — сделана
        day2 = [task(1, 1), task(2, 3, due="2026-11-20"), task(3, 4), task(4, 5), task(5, 5, updated="2026-11-15T09:00:00Z"),
                task(7, 2, created="2026-11-25T08:00:00Z")]
        dev.sync(conn, WeeekClient("t", session=FakeWeeek(day2)), "Разработка", "Олдос", date(2026, 11, 25), log=lambda _: None)
        assert conn.execute("SELECT done_on, done_exact FROM dev_tasks WHERE task_id = 4").fetchone() == (date(2026, 11, 25), True)
        assert conn.execute("SELECT is_bug, stage FROM dev_tasks WHERE task_id = 2").fetchone() == (True, "in_progress")
        # задача 7 создана после первого снимка — её этап известен точно, задача 1 была до начала сбора — примерно
        assert conn.execute("SELECT entered_on, exact FROM dev_moves WHERE task_id = 7").fetchone() == (date(2026, 11, 25), True)
        assert conn.execute("SELECT exact FROM dev_moves WHERE task_id = 1").fetchone() == (False,)
        moves = conn.execute("SELECT stage, entered_on, left_on FROM dev_moves WHERE task_id = 3 ORDER BY entered_on").fetchall()
        assert moves[-1] == ("testing", date(2026, 11, 25), None) and moves[0][2] == date(2026, 11, 25)
        now = dev.board_now(conn, date(2026, 11, 25))
        assert {k: len(v) for k, v in now["stages"].items() if v} == {"backlog": 1, "bugs": 1, "in_progress": 1, "testing": 1}
        assert now["overdue"] == 1  # задача 2: срок 20.11 прошёл
        month = dev.month_report(conn, date(2026, 11, 1))
        assert len(month["done"]) == 2 and month["bugs_created"] == 2 and month["approx"] == 1
        assert len(month["created"]) == 6  # удалённая не считается
        trend = dev.trend(conn, date(2026, 11, 1), months=3)
        assert [r["month"] for r in trend] == [date(2026, 9, 1), date(2026, 10, 1), date(2026, 11, 1)]
        assert (trend[-1]["created"], trend[-1]["done"], trend[-1]["open_end"]) == (6, 2, 4)
        assert trend[0]["created"] == 0
        q4 = (date(2026, 10, 1), date(2026, 12, 31))
        assert dev.metric("done")(conn, {}, *q4) == 2 and dev.metric("bugs_done")(conn, {}, *q4) == 0
        assert dev.metric("open_end")(conn, {}, *q4) == 4
        assert dev.request(conn) and not dev.request(conn) and dev.pending(conn)
        dev.finish_requests(conn, "задач на доске: 6", None)
        assert not dev.pending(conn) and dev.last_request(conn)["result"] == "задач на доске: 6"
