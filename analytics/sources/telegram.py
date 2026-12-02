"""Telegram: публичный канал без токена — страница t.me/<канал> (точное число подписчиков) и лента t.me/s/<канал>
(публикации с просмотрами и реакциями; листается параметром ?before=<номер поста>).

Просмотры больше тысячи Telegram показывает округлёнными («1.2K»). Комментарии в ленту не попадают.

t.me у провайдеров в России бывает недоступен: запрос повторяется несколько раз, а через TELEGRAM_PROXY (http://…,
socks5h://…) его можно пустить через свой прокси или VPN-клиент.
"""

from __future__ import annotations

import re
import time
from datetime import date, datetime

import requests

from analytics.sources import web
from analytics.sources.social import (
    Account,
    Post,
    SocialError,
    count,
    strip_tags,
    title_of,
)

BASE = "https://t.me"
MAX_PAGES = 40  # по 20 постов — до 800 публикаций за первый сбор


def channel_name(value: str) -> str:
    """«https://t.me/s/oldostextile», «@oldostextile», «oldostextile» → oldostextile."""
    v = value.strip().rstrip("/")
    v = re.sub(r"^(https?://)?(www\.)?(t\.me|telegram\.me)/", "", v)
    v = re.sub(r"^s/", "", v)
    return v.lstrip("@").split("?")[0].split("/")[0]


def parse_page(body: str) -> tuple[str, int | None]:
    """Название и подписчики со страницы t.me/<канал>: «1 234 subscribers» / «1 234 подписчика»."""
    m = re.search(r'<meta property="og:title" content="([^"]*)"', body)
    title = strip_tags(m.group(1)) if m else ""
    m = re.search(r'class="tgme_page_extra"[^>]*>\s*([^<]*)<', body)
    followers = None
    if m and re.search(r"subscriber|подписчик|member|участник", m.group(1), re.IGNORECASE):
        followers = count(m.group(1).split(",")[0])
    return title, followers


def parse_feed(body: str, name: str) -> list[Post]:
    """Публикации из ленты t.me/s/<канал>."""
    posts = []
    for block in re.split(r'<div class="tgme_widget_message_wrap', body)[1:]:
        m = re.search(r'data-post="([^"/]+)/(\d+)"', block)
        dt = re.search(r'<time[^>]*datetime="([^"]+)"', block)
        if not m or not dt:
            continue
        views = re.search(r'class="tgme_widget_message_views"[^>]*>([^<]*)<', block)
        text = re.search(r'class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>', block, re.DOTALL)
        reactions = [count(strip_tags(r)) for r in re.findall(r'class="tgme_reaction[^"]*"[^>]*>(.*?)</span>', block,
                                                                re.DOTALL)]
        title = title_of(strip_tags(text.group(1))) if text else ""
        if not title:
            title = "фото" if "tgme_widget_message_photo" in block else "видео" if "tgme_widget_message_video" in block \
                else "публикация"
        try:
            published = datetime.fromisoformat(dt.group(1))
        except ValueError:
            continue
        posts.append(Post(post_id=m.group(2), published_at=published, title=title,
                          url=f"{BASE}/{name}/{m.group(2)}", views=count(views.group(1)) if views else None,
                          likes=sum(r for r in reactions if r) if reactions else None))
    return posts


RETRIES = 3
PAUSE = 5.0  # секунд перед повтором: 5, 10…


class TelegramClient:
    def __init__(self, session: requests.Session | None = None, proxy: str = "", retries: int = RETRIES,
                 pause: float = PAUSE):
        self.session = session or web.session()
        self.proxy = proxy
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
        self.retries, self.pause = max(1, retries), pause

    def _get(self, url: str) -> tuple[str, str]:
        problem = ""
        for attempt in range(self.retries):
            if attempt:
                time.sleep(self.pause * attempt)
            try:
                status, body, final = web.fetch(self.session, url)
            except web.WebError as exc:
                problem = str(exc)
                continue
            if status == 429 or status >= 500:
                problem = f"HTTP {status}"
                continue
            if status >= 400:
                raise SocialError(f"Telegram: HTTP {status} на {url}")
            return body.decode("utf-8", "replace"), final
        hint = ("через прокси из TELEGRAM_PROXY — проверьте, что он запущен и пускает подключения" if self.proxy else
                "t.me бывает недоступен у провайдеров — повтор через 2 часа; надёжнее — TELEGRAM_PROXY в .env")
        raise SocialError(f"Telegram: {problem} ({self.retries} попытки; {hint})")

    def channel(self, value: str) -> Account:
        name = channel_name(value)
        body, _ = self._get(f"{BASE}/{name}")
        title, followers = parse_page(body)
        if followers is None and "tgme_page_extra" not in body:
            raise SocialError(f"Telegram: канал «{name}» не найден или закрыт")
        return Account("telegram", name, title or name, f"{BASE}/{name}", followers)

    def posts(self, value: str, since: date) -> list[Post]:
        name = channel_name(value)
        out: dict[str, Post] = {}
        before = None
        for _ in range(MAX_PAGES):
            body, final = self._get(f"{BASE}/s/{name}" + (f"?before={before}" if before else ""))
            page = parse_feed(body, name)
            if not page:
                if before is None and "/s/" not in final:
                    raise SocialError(f"Telegram: у канала «{name}» закрыт предпросмотр t.me/s/ — публикации не видны")
                break
            new = [p for p in page if p.post_id not in out]
            out.update({p.post_id: p for p in page})
            oldest = min(page, key=lambda p: int(p.post_id))
            if not new or oldest.published_at.date() < since or int(oldest.post_id) <= 1:
                break
            before = oldest.post_id
        return [p for p in out.values() if p.published_at.date() >= since]
