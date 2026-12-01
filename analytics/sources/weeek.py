"""WEEEK (app.weeek.net): задачи разработчика по сайтам — только чтение.

Public API v1: https://api.weeek.net/public/v1, заголовок Authorization: Bearer <токен> (токен — в настройках рабочего
пространства WEEEK, раздел API). Проекты — GET /tm/projects; доски проекта — GET /tm/boards?projectId=; колонки доски —
GET /tm/board-columns?boardId=; задачи — GET /tm/tasks?projectId=&boardId=&all=1&perPage=&offset= (all — вместе с
закрытыми и удалёнными; булевы параметры — 1 или 0, слово true WEEEK не принимает; ответ {"tasks": [...], "hasMore": …}).

Поля задачи разбираются терпимо: колонка — из locations[] этой доски или из boardColumnId; название проекта —
name или title. Даты закрытия в API нет: её и время на этапах дашборд считает по ежедневным снимкам колонок.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime

import requests

BASE = "https://api.weeek.net/public/v1"
PER_PAGE = 100
MAX_PAGES = 200


class WeeekError(RuntimeError):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.status = status


@dataclass
class Task:
    id: int
    title: str
    column_id: int | None
    is_completed: bool
    is_deleted: bool
    created_at: datetime | None
    updated_at: datetime | None
    due_date: date | None
    priority: int | None
    type: str | None
    tags: list[int] = field(default_factory=list)


class WeeekClient:
    def __init__(self, token: str, session: requests.Session | None = None, timeout: float = 60):
        if not token:
            raise WeeekError("Не задан WEEEK_TOKEN — токен API из настроек рабочего пространства WEEEK")
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": f"Bearer {token}", "Accept": "application/json"})
        self.timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> dict:
        try:
            resp = self.session.get(f"{BASE}{path}", params=params or {}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise WeeekError(f"WEEEK не ответил ({type(exc).__name__})") from exc
        if resp.status_code in (401, 403):
            raise WeeekError("WEEEK не принял токен — проверьте WEEEK_TOKEN (и права токена на проект)")
        if resp.status_code == 429:
            raise WeeekError("WEEEK: слишком много запросов — повторим при следующей проверке")
        if resp.status_code >= 400:
            raise WeeekError(f"WEEEK: HTTP {resp.status_code} на {path}: {resp.text[:200]}", resp.status_code)
        try:
            return resp.json()
        except ValueError as exc:
            raise WeeekError(f"WEEEK: ответ на {path} не JSON: {resp.text[:200]}") from exc

    def projects(self) -> list[dict]:
        return [{"id": p["id"], "name": p.get("name") or p.get("title") or ""} for p in self._get("/tm/projects").get("projects", [])]

    def boards(self, project_id: int) -> list[dict]:
        return [{"id": b["id"], "name": b.get("name") or b.get("title") or ""}
                for b in self._get("/tm/boards", {"projectId": project_id}).get("boards", [])]

    def columns(self, board_id: int) -> list[dict]:
        """Колонки доски в порядке доски."""
        return [{"id": c["id"], "name": c.get("name") or c.get("title") or ""}
                for c in self._get("/tm/board-columns", {"boardId": board_id}).get("boardColumns", [])]

    def tasks(self, project_id: int, board_id: int) -> list[Task]:
        """Все задачи доски, вместе с закрытыми и удалёнными (all=1; булевы параметры WEEEK — только 1 и 0).

        Если WEEEK не примет all, задачи собираются двумя запросами: открытые и закрытые (completed=1).
        """
        base = {"projectId": project_id, "boardId": board_id}
        try:
            return self._pages({**base, "all": 1}, board_id)
        except WeeekError as exc:
            if exc.status != 422:
                raise
            first = exc
        try:
            merged = {t.id: t for t in self._pages(base, board_id)}
        except WeeekError:
            raise first from None
        try:
            merged.update({t.id: t for t in self._pages({**base, "completed": 1}, board_id)})
        except WeeekError as exc:
            if exc.status != 422:
                raise
        return list(merged.values())

    def _pages(self, params: dict, board_id: int) -> list[Task]:
        out, offset = [], 0
        for _ in range(MAX_PAGES):
            data = self._get("/tm/tasks", {**params, "perPage": PER_PAGE, "offset": offset})
            page = data.get("tasks") or []
            out += [parse_task(t, board_id) for t in page]
            if not data.get("hasMore") or not page:
                return out
            offset += len(page)
        raise WeeekError(f"WEEEK: больше {MAX_PAGES * PER_PAGE} задач на доске — проверьте фильтр")


def _dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value))  # с 3.11 понимает и «Z», и дату без времени
    except ValueError:
        try:
            return datetime.fromisoformat(str(value)[:10])
        except ValueError:
            return None


def _date(value) -> date | None:
    d = _dt(value)
    return d.date() if d else None


def parse_task(t: dict, board_id: int | None = None) -> Task:
    column = None
    for loc in t.get("locations") or []:
        if loc.get("boardColumnId") and (board_id is None or loc.get("boardId") in (board_id, None)):
            column = loc["boardColumnId"]
            break
    column = column or t.get("boardColumnId")
    return Task(
        id=int(t["id"]), title=(t.get("title") or "").strip()[:500], column_id=int(column) if column else None,
        is_completed=bool(t.get("isCompleted") or t.get("completed")), is_deleted=bool(t.get("isDeleted")),
        created_at=_dt(t.get("createdAt")), updated_at=_dt(t.get("updatedAt")),
        due_date=_date(t.get("dueDate") or t.get("dateEnd")), priority=t.get("priority"), type=t.get("type"),
        tags=[int(x) for x in (t.get("tags") or []) if str(x).isdigit()],
    )


def find(items: list[dict], name: str, what: str) -> dict:
    """Проект или доска по названию — без учёта регистра и лишних пробелов."""
    want = " ".join(name.lower().split())
    for it in items:
        if " ".join(it["name"].lower().split()) == want:
            return it
    names = ", ".join(f"«{it['name']}»" for it in items) or "нет"
    raise WeeekError(f"WEEEK: {what} «{name}» не найден(а); есть: {names}")
