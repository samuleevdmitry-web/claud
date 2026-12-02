"""ВКонтакте: сообщество через VK API (api.vk.com/method, версия 5.199) по ключу доступа.

- groups.getById — название и подписчики;
- wall.get — публикации стены с просмотрами, лайками, комментариями и репостами;
- stats.get — статистика сообщества по дням (охват, посетители, подписались и отписались): нужен ключ
  администратора сообщества с правом «статистика»; без него раздел работает на публичных данных.
"""

from __future__ import annotations

import time
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import requests

from analytics.sources.social import Account, Day, Post, SocialError, title_of

API = "https://api.vk.com/method/"
VERSION = "5.199"
MSK = ZoneInfo("Europe/Moscow")
MAX_POSTS = 2000
NO_STATS = {7, 15, 27, 28, 30, 200, 203}  # нет прав на статистику: работаем без неё


class VkError(SocialError):
    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


def group_name(value: str) -> str:
    """«https://vk.com/oldostextile», «vk.ru/club123», «oldostextile» → oldostextile / club123."""
    v = value.strip().rstrip("/")
    for prefix in ("https://", "http://", "www.", "m.", "vk.com/", "vk.ru/"):
        v = v.removeprefix(prefix)
    return v.lstrip("@").split("?")[0]


class VkClient:
    def __init__(self, token: str, session: requests.Session | None = None, pause: float = 0.35):
        if not token:
            raise VkError("Не задан VK_TOKEN — ключ доступа ВКонтакте")
        self.token, self.session, self.pause = token, session or requests.Session(), pause

    def _call(self, method: str, **params) -> dict | list:
        for attempt in range(3):
            try:
                resp = self.session.get(API + method, params={**params, "access_token": self.token, "v": VERSION},
                                        timeout=60)
                data = resp.json()
            except (requests.RequestException, ValueError) as exc:
                raise VkError(f"ВКонтакте не ответил ({type(exc).__name__})") from exc
            if self.pause:
                time.sleep(self.pause)
            err = data.get("error")
            if not err:
                return data.get("response")
            code = err.get("error_code")
            if code == 6 and attempt < 2:  # слишком много запросов в секунду
                time.sleep(1.5)
                continue
            if code == 5 and "group auth" in str(err.get("error_msg", "")).lower():
                # ключ сообщества: ключ верный, но этот метод с ним недоступен (часто так у wall.get и stats.get)
                raise VkError(f"ВКонтакте: {method} недоступен с ключом сообщества", 27)
            if code == 5:
                raise VkError("ВКонтакте не принял ключ доступа — проверьте VK_TOKEN", code)
            raise VkError(f"ВКонтакте: {err.get('error_msg', 'ошибка')} (код {code}, {method})", code)
        raise VkError("ВКонтакте: слишком много запросов", 6)

    def group(self, value: str) -> Account:
        name = group_name(value)
        resp = self._call("groups.getById", group_id=name, fields="members_count,screen_name")
        groups = resp.get("groups", []) if isinstance(resp, dict) else resp
        if not groups:
            raise VkError(f"ВКонтакте: сообщество «{name}» не найдено")
        g = groups[0]
        return Account("vk", str(g["id"]), g.get("name") or name, f"https://vk.com/{g.get('screen_name') or name}",
                       g.get("members_count"), {"screen_name": g.get("screen_name") or name})

    def posts(self, group_id: int, since: date) -> list[Post]:
        out, offset = [], 0
        while offset < MAX_POSTS:
            resp = self._call("wall.get", owner_id=-int(group_id), count=100, offset=offset)
            items = resp.get("items", []) if isinstance(resp, dict) else []
            if not items:
                break
            for it in items:
                published = datetime.fromtimestamp(it["date"], MSK)
                if published.date() < since:
                    continue
                out.append(Post(
                    post_id=str(it["id"]), published_at=published,
                    title=title_of(it.get("text")) or _attachment_kind(it), url=f"https://vk.com/wall-{group_id}_{it['id']}",
                    views=(it.get("views") or {}).get("count"), likes=(it.get("likes") or {}).get("count"),
                    comments=(it.get("comments") or {}).get("count"), reposts=(it.get("reposts") or {}).get("count"),
                    kind="clip" if _attachment_kind(it) == "клип" else "post"))
            oldest = [datetime.fromtimestamp(it["date"], MSK).date() for it in items if not it.get("is_pinned")]
            if oldest and min(oldest) < since:
                break
            offset += len(items)
        return out

    def stats(self, group_id: int, since: date, until: date) -> list[Day] | None:
        """Статистика по дням; None — у ключа нет доступа к статистике сообщества."""
        start = max(since, until - timedelta(days=400))
        try:
            resp = self._call("stats.get", group_id=int(group_id), interval="day",
                              timestamp_from=int(datetime.combine(start, datetime.min.time(), MSK).timestamp()),
                              timestamp_to=int(datetime.combine(until + timedelta(days=1), datetime.min.time(),
                                                                MSK).timestamp()), extended=1)
        except VkError as exc:
            if exc.code in NO_STATS:
                return None
            raise
        return [d for d in (parse_stats_period(p) for p in resp or []) if d]


def parse_stats_period(p: dict) -> Day | None:
    raw = p.get("period_from")
    if isinstance(raw, int | float):
        day = datetime.fromtimestamp(raw, MSK).date()
    else:
        try:
            day = date.fromisoformat(str(raw)[:10])
        except ValueError:
            return None
    visitors, reach, activity = p.get("visitors") or {}, p.get("reach") or {}, p.get("activity") or {}
    return Day(day=day, reach=reach.get("reach"), visitors=visitors.get("visitors"), views=visitors.get("views"),
               subscribed=activity.get("subscribed"), unsubscribed=activity.get("unsubscribed"))


def _attachment_kind(item: dict) -> str:
    kinds = {a.get("type") for a in item.get("attachments") or []}
    if "video" in kinds and any((a.get("video") or {}).get("type") == "short_video" for a in item["attachments"]):
        return "клип"
    for kind, label in (("video", "видео"), ("photo", "фото"), ("link", "ссылка"), ("poll", "опрос"), ("doc", "файл")):
        if kind in kinds:
            return label
    return "публикация"
