"""Arsenkin Tools (arsenkin.ru): выдача Яндекса и Google, подсветки, кластеризация — по API.

Задачи асинхронные: POST /api/tools/set {"tools_name", "data"} → task_id; POST /check {"task_id"} → status
(готово — finish); POST /get {"task_id"} → результат. Токен — заголовок Authorization: Bearer. Лимиты аккаунта:
до 5 задач одновременно и 30 запросов в минуту; на 429 ждём и повторяем.

Формат ответов взят из рабочих клиентов API, официальная справка — help.arsenkin.ru/api; разбор ответов терпимый
к вариантам (список или словарь), а всё непонятное превращается в понятную ошибку, а не в падение сборщика.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

import requests

BASE = "https://arsenkin.ru/api/tools"
DONE = {"finish", "finished", "done", "complete", "completed"}
FAILED = {"error", "fail", "failed", "cancel", "cancelled", "canceled", "deny", "denied"}
YANDEX, GOOGLE = 1, 11  # se type: Яндекс (десктоп), Google (десктоп)
ENGINE_NAMES = {YANDEX: "yandex", GOOGLE: "google"}


class ArsenkinError(RuntimeError):
    pass


class ArsenkinClient:
    def __init__(self, token: str, session: requests.Session | None = None, poll: float = 15, timeout: float = 3600,
                 rate_pause: float = 20, rate_tries: int = 6, sleep: Callable[[float], None] = time.sleep):
        if not token:
            raise ArsenkinError("Не задан ARSENKIN_TOKEN — токен API из профиля arsenkin.ru")
        self.session = session or requests.Session()
        self.session.headers["Authorization"] = f"Bearer {token}"
        self.poll, self.timeout, self.rate_pause, self.rate_tries, self.sleep = poll, timeout, rate_pause, rate_tries, sleep

    def _post(self, path: str, body: dict) -> dict:
        for attempt in range(self.rate_tries + 1):
            try:
                resp = self.session.post(f"{BASE}/{path}", json=body, timeout=120)
            except requests.RequestException as exc:
                raise ArsenkinError(f"arsenkin.ru не ответил ({type(exc).__name__})") from exc
            if resp.status_code == 429 and attempt < self.rate_tries:
                self.sleep(self.rate_pause)  # не больше 30 запросов в минуту
                continue
            if resp.status_code == 401 or resp.status_code == 403:
                raise ArsenkinError("arsenkin.ru не принял токен — проверьте ARSENKIN_TOKEN")
            if resp.status_code >= 400:
                raise ArsenkinError(f"arsenkin.ru: HTTP {resp.status_code} на /{path}: {resp.text[:200]}")
            try:
                data = resp.json()
            except ValueError as exc:
                raise ArsenkinError(f"arsenkin.ru: ответ на /{path} не JSON: {resp.text[:200]}") from exc
            code = str(data.get("code") or "") if isinstance(data, dict) else ""
            if code.upper().endswith("ERROR"):
                raise ArsenkinError(f"arsenkin.ru: {code} {data.get('msg') or data.get('error') or ''}".strip())
            return data
        raise ArsenkinError("arsenkin.ru: слишком часто (HTTP 429) — лимит 30 запросов в минуту")

    def run(self, tools_name: str, data: dict) -> dict:
        """Поставить задачу, дождаться и вернуть результат."""
        answer = self._post("set", {"tools_name": tools_name, "data": data})
        task_id = answer.get("task_id")
        if not task_id:
            raise ArsenkinError(f"arsenkin.ru не вернул номер задачи: {str(answer)[:200]}")
        waited = 0.0
        while True:
            state = str(self._post("check", {"task_id": task_id}).get("status") or "").lower()
            if state in DONE:
                return self._post("get", {"task_id": task_id})
            if state in FAILED:
                raise ArsenkinError(f"arsenkin.ru: задача {task_id} — {state}")
            if waited >= self.timeout:
                raise ArsenkinError(f"arsenkin.ru: задача {task_id} не готова за {int(waited)} с (статус «{state}»)")
            self.sleep(self.poll)
            waited += self.poll

    def top(self, queries: list[str], engines: list[tuple[int, int]], depth: int = 20) -> dict[tuple[str, int], list[str]]:
        """ТОП выдачи: (запрос, тип поисковика) → адреса по порядку."""
        payload = self.run("check-top", {"queries": queries, "is_snippet": False, "noreask": True,
                                         "se": [{"type": t, "region": r} for t, r in engines], "depth": depth})
        return parse_top(payload, queries, [t for t, _ in engines])

    def highlights(self, queries: list[str], region: int, depth: int = 10) -> dict[str, list[str]]:
        """Подсветки Яндекса в сниппетах (слова и фразы, которые поиск считает ответом на запрос)."""
        payload = self.run("sp", {"queries": queries, "se": 1, "region": region, "depth": depth})
        return parse_highlights(payload, queries)

    def clustering(self, queries: list[str], region: int, group: str = "soft", count: int = 3,
                   depth: int = 10) -> list[Cluster]:
        """Кластеризация по выдаче Яндекса: запросы с общими страницами в ТОПе — одна группа."""
        payload = self.run("clustering", {"queries": queries, "se": 1, "region": region, "group": group, "count": count,
                                          "depth": depth, "stoplist": [], "ws": ["base"], "main": True})
        return parse_clusters(payload)


def _items(value) -> list:
    """Список или словарь с ключами-номерами → список по порядку."""
    if isinstance(value, list):
        return value
    if isinstance(value, dict):
        try:
            return [value[k] for k in sorted(value, key=lambda k: int(k))]
        except (TypeError, ValueError):
            return list(value.values())
    return []


def _url(item) -> str | None:
    if isinstance(item, str):
        return item
    if isinstance(item, dict):
        return item.get("url") or item.get("link")
    return None


def parse_top(payload: dict, queries: list[str], types: list[int]) -> dict[tuple[str, int], list[str]]:
    """result.result.collect: по номеру запроса, затем по номеру поисковика — адреса в порядке выдачи.
    Бывает и словарь «запрос → поисковик → адреса»."""
    try:
        collect = payload["result"]["result"]["collect"]
    except (KeyError, TypeError) as exc:
        raise ArsenkinError(f"arsenkin.ru: в ответе ТОПа нет result.result.collect: {str(payload)[:200]}") from exc
    out = {}
    if isinstance(collect, dict) and any(q in collect for q in queries):
        rows = [(q, collect.get(q)) for q in queries]
    else:
        rows = list(zip(queries, _items(collect)))
    for query, by_engine in rows:
        engines = _items(by_engine) if not (isinstance(by_engine, dict) and any(str(t) in by_engine for t in types)) \
            else [by_engine.get(str(t)) for t in types]
        for t, urls in zip(types, engines):
            out[query, t] = [u for u in (_url(x) for x in _items(urls)) if u]
    return out


def _strings(value, keys=("highlights", "bold", "words")) -> list[str]:
    found: list[str] = []
    if isinstance(value, dict):
        for k, v in value.items():
            if k in keys:
                found += [x for x in (v if isinstance(v, list) else [v]) if isinstance(x, str)]
            else:
                found += _strings(v, keys)
    elif isinstance(value, list):
        for v in value:
            found += _strings(v, keys)
    return found


def parse_highlights(payload: dict, queries: list[str]) -> dict[str, list[str]]:
    """Подсветки по запросу: самые частые слова и фразы (без регистра), по убыванию частоты."""
    result = payload.get("result") if isinstance(payload, dict) else None
    data = (result.get("result") or result.get("data")) if isinstance(result, dict) else None
    data = data or (payload.get("data") if isinstance(payload, dict) else None)
    if data is None:
        raise ArsenkinError(f"arsenkin.ru: в ответе подсветок нет данных: {str(payload)[:200]}")
    rows = [(q, data.get(q)) for q in queries] if isinstance(data, dict) else list(zip(queries, _items(data)))
    out = {}
    for query, value in rows:
        counts: dict[str, int] = {}
        for word in _strings(value):
            w = " ".join(word.lower().split())
            if w:
                counts[w] = counts.get(w, 0) + 1
        out[query] = sorted(counts, key=lambda w: -counts[w])[:30]
    return out


@dataclass
class Cluster:
    name: str
    phrases: list[tuple[str, int | None, bool]] = field(default_factory=list)  # фраза, частотность, главная
    topurl: str | None = None


def parse_clusters(payload: dict) -> list[Cluster]:
    result = payload.get("result") if isinstance(payload, dict) else None
    clustering = result.get("clustering") if isinstance(result, dict) else None
    if not isinstance(clustering, dict):
        raise ArsenkinError(f"arsenkin.ru: в ответе кластеризации нет result.clustering: {str(payload)[:200]}")
    out = []
    groups = list((clustering.get("clustered") or {}).items()) if isinstance(clustering.get("clustered"), dict) else \
        [(str(i), c) for i, c in enumerate(_items(clustering.get("clustered")))]
    for name, c in groups:
        words = (c or {}).get("words") or {}
        phrases = [(p, _int((v or {}).get("ws")), bool((v or {}).get("main"))) for p, v in words.items()] \
            if isinstance(words, dict) else [(str(p), None, False) for p in _items(words)]
        out.append(Cluster(str(name), phrases, (c or {}).get("topurl")))
    single = clustering.get("single") or {}
    for p, v in (single.items() if isinstance(single, dict) else ((str(x), {}) for x in _items(single))):
        out.append(Cluster(p, [(p, _int((v or {}).get("ws") if isinstance(v, dict) else None), True)], None))
    return out


def _int(v) -> int | None:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None


def domain(url: str) -> str:
    host = urlsplit(url if "//" in url else f"https://{url}").netloc.lower()
    return host.removeprefix("www.")


def position_of(urls: list[str], site: str) -> tuple[int | None, str | None]:
    """Место сайта в выдаче (с 1) и его адрес; None — сайта в выдаче нет."""
    own = domain(site)
    for i, u in enumerate(urls, 1):
        d = domain(u)
        if d == own or d.endswith("." + own):
            return i, u
    return None, None
