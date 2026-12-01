"""MAX: канал через Bot API (dev.max.ru) по токену бота, добавленного в канал администратором.

GET /chats — каналы, где есть бот, с числом участников (подписчиков); GET /messages?chat_id= — публикации канала
со статистикой просмотров (stat.views), листаются параметром before (метка времени в миллисекундах).
Заголовок Authorization: <токен>. Адрес API — platform-api2.max.ru (раньше platform-api.max.ru: пробуем оба).
"""

from __future__ import annotations

from datetime import UTC, date, datetime

import requests

from analytics.sources.social import Account, Post, SocialError, title_of

BASES = ("https://platform-api2.max.ru", "https://platform-api.max.ru")
MAX_PAGES = 30


class MaxClient:
    def __init__(self, token: str, session: requests.Session | None = None):
        if not token:
            raise SocialError("Не задан MAX_TOKEN — токен бота MAX")
        self.session = session or requests.Session()
        self.session.headers.update({"Authorization": token})
        self.base: str | None = None

    def _get(self, path: str, params: dict | None = None) -> dict:
        last = None
        for base in ([self.base] if self.base else BASES):
            try:
                resp = self.session.get(base + path, params=params or {}, timeout=60)
            except requests.RequestException as exc:
                last = SocialError(f"MAX не ответил ({type(exc).__name__})")
                continue
            if resp.status_code == 404 and not self.base:
                last = SocialError(f"MAX: {path} не найден на {base}")
                continue
            if resp.status_code in (401, 403):
                raise SocialError("MAX не принял токен — проверьте MAX_TOKEN (бот должен быть администратором канала)")
            if resp.status_code >= 400:
                raise SocialError(f"MAX: HTTP {resp.status_code} на {path}: {resp.text[:200]}")
            self.base = base
            try:
                return resp.json()
            except ValueError as exc:
                raise SocialError(f"MAX: ответ на {path} не JSON") from exc
        raise last or SocialError("MAX не ответил")

    def channels(self, wanted: list[str]) -> list[Account]:
        """Каналы, где состоит бот; wanted — id, название или часть ссылки (пусто — все каналы бота)."""
        found, marker = [], None
        for _ in range(20):
            data = self._get("/chats", {"count": 100, **({"marker": marker} if marker else {})})
            found += [c for c in data.get("chats") or [] if c.get("type") == "channel"]
            marker = data.get("marker")
            if not marker:
                break
        if wanted:
            keys = [w.strip().lower() for w in wanted if w.strip()]
            found = [c for c in found if any(k in (str(c["chat_id"]), (c.get("title") or "").lower())
                                             or (c.get("link") and k in c["link"].lower()) for k in keys)]
        if not found:
            raise SocialError("MAX: бот не состоит ни в одном канале" + (f" из MAX_CHANNELS ({', '.join(wanted)})"
                                                                          if wanted else "") +
                              " — добавьте его в канал администратором")
        return [Account("max", str(c["chat_id"]), c.get("title") or str(c["chat_id"]), c.get("link") or "",
                        c.get("participants_count")) for c in found]

    def posts(self, chat_id: str, since: date) -> list[Post]:
        out: dict[str, Post] = {}
        before = None
        since_ms = int(datetime(since.year, since.month, since.day, tzinfo=UTC).timestamp() * 1000)
        for _ in range(MAX_PAGES):
            data = self._get("/messages", {"chat_id": chat_id, "count": 100, **({"before": before} if before else {})})
            msgs = data.get("messages") or []
            if not msgs:
                break
            for m in msgs:
                body = m.get("body") or {}
                mid, ts = body.get("mid"), m.get("timestamp")
                if not mid or not ts or ts < since_ms:
                    continue
                kinds = {a.get("type") for a in body.get("attachments") or []}
                title = title_of(body.get("text")) or ("видео" if "video" in kinds else "фото" if "image" in kinds
                                                       else "публикация")
                out[mid] = Post(post_id=mid, published_at=datetime.fromtimestamp(ts / 1000, UTC), title=title,
                                url=m.get("url") or "", views=(m.get("stat") or {}).get("views"))
            oldest = min(m.get("timestamp") or 0 for m in msgs)
            if oldest < since_ms or (before is not None and oldest >= before):
                break
            before = oldest - 1
        return list(out.values())
