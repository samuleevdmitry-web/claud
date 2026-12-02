"""Дзен: открытого API у Дзена нет.

- Подписчики — со страницы канала dzen.ru/<канал> (число из разметки страницы); если Дзен покажет проверку «я не
  робот», подписчики берутся из выгрузки.
- Публикации и статистика — выгрузки из Дзен Студии («Статистика»), Excel или CSV в папке imports/dzen. Колонки
  узнаются по смыслу заголовка: название, дата, ссылка, формат, показы, просмотры (открытия), дочитывания, лайки,
  комментарии, репосты, подписки; таблица по дням (дата + подписчики, без названий) — динамика канала.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path

import requests

from analytics.sources import excel, web
from analytics.sources.social import Account, Day, Post, SocialError, count, strip_tags

BASE = "https://dzen.ru"


def channel_name(value: str) -> str:
    v = value.strip().rstrip("/")
    v = re.sub(r"^(https?://)?(www\.)?(dzen\.ru|zen\.yandex\.ru)/", "", v)
    return v.split("?")[0]


def parse_channel(body: str) -> tuple[str, int | None]:
    m = re.search(r'<meta property="og:title" content="([^"]*)"', body)
    title = strip_tags(m.group(1)).strip() if m else ""
    for pattern in (r'"(?:subscribers|subscribersCount|subscribers_count|subscriberCount|followersCount|followers)"'
                    r'\s*:\s*"?(\d+)', r'"subscribers"\s*:\s*\{\s*"count"\s*:\s*(\d+)',
                    r">\s*(\d[\d\s  .,]*\s*(?:тыс\.?|млн|K|M)?)\s*подписчик"):
        m = re.search(pattern, body, re.IGNORECASE)
        if m:
            return title, count(m.group(1))
    return title, None


class DzenClient:
    def __init__(self, session: requests.Session | None = None):
        self.session = session or web.session()
        self.session.headers.update({"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                                                   "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"})

    def channel(self, value: str) -> Account:
        name = channel_name(value)
        url = f"{BASE}/{name}"
        try:
            status, body, final = web.fetch(self.session, url)
        except web.WebError as exc:
            raise SocialError(f"Дзен: {exc}") from exc
        text = body.decode("utf-8", "replace")
        if "showcaptcha" in final or "SmartCaptcha" in text:
            raise SocialError("Дзен показал проверку «я не робот» — подписчики будут из выгрузки Дзен Студии")
        if status >= 400:
            raise SocialError(f"Дзен: HTTP {status} на {url}")
        title, followers = parse_channel(text)
        note = "" if followers is not None else ("На странице канала число подписчиков не найдено — оно будет из выгрузки "
                                                 "Дзен Студии (таблица по дням с колонкой «Подписчики»)")
        return Account("dzen", name, title or name, url, followers, {"note": note})


# ----- выгрузки Дзен Студии -----

COLUMNS = {
    "title": ("название", "заголовок", "публикация", "материал", "title"),
    "date": ("дата", "опубликован", "date"),
    "url": ("ссылка", "url", "адрес"),
    "kind": ("формат", "тип"),
    "impressions": ("показ",),
    "views": ("открыти", "просмотр", "views"),
    "reads": ("дочитыван", "досмотр"),
    "likes": ("лайк", "нравится", "реакци"),
    "comments": ("коммент",),
    "reposts": ("репост", "поделил"),
    "subscribed": ("подписки", "новые подписчики", "подписались"),
    "unsubscribed": ("отписк", "отписались"),
    "followers": ("подписчиков", "подписчики", "аудитория канала"),
}
SKIP = ("время", "доля", "%", "ctr", "средн")


@dataclass
class DzenFile:
    posts: list[Post] = field(default_factory=list)
    days: list[Day] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)


def _column(header: str) -> str | None:
    h = " ".join(str(header or "").lower().split())
    if not h or any(s in h for s in SKIP):
        return None
    for key in ("reads", "unsubscribed", "subscribed", "followers", "impressions", "views", "likes", "comments",
                "reposts", "title", "url", "kind", "date"):
        if any(word in h for word in COLUMNS[key]):
            return key
    return None


def _when(v) -> datetime | None:
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=UTC)
    if isinstance(v, date):
        return datetime(v.year, v.month, v.day, tzinfo=UTC)
    s = str(v or "").strip().replace("T", " ")
    for fmt, n in (("%d.%m.%Y %H:%M", 16), ("%Y-%m-%d %H:%M", 16), ("%d.%m.%Y", 10), ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(s[:n], fmt).replace(tzinfo=UTC)
        except ValueError:
            continue
    return None


def parse_export(path: Path) -> DzenFile | None:
    """Публикации и дни канала из выгрузки; None — таблица не похожа на выгрузку Дзена."""
    out = DzenFile()
    for sheet, rows in excel.read_sheets(path).items():
        for i, row in enumerate(rows[:15]):
            cols = {}
            for j, h in enumerate(row):
                key = _column(h)
                if key and key not in cols:
                    cols[key] = j
            metrics = set(cols) - {"title", "date", "url", "kind"}
            if metrics and ("title" in cols or "date" in cols):
                break
        else:
            continue
        def cell(r: tuple, k: str, cols: dict = cols):
            return r[cols[k]] if k in cols and cols[k] < len(r) else None

        for r in rows[i + 1:]:
            title = str(cell(r, "title") or "").strip()
            when = _when(cell(r, "date"))
            if title:
                url = str(cell(r, "url") or "").strip()
                pid = url.rstrip("/").rsplit("/", 1)[-1] if url else hashlib.sha1(
                    f"{title}|{when}".encode()).hexdigest()[:16]
                out.posts.append(Post(
                    post_id=pid, published_at=when or datetime(1970, 1, 1, tzinfo=UTC), title=title[:300],
                    url=url, views=count(cell(r, "views")), likes=count(cell(r, "likes")),
                    comments=count(cell(r, "comments")), reposts=count(cell(r, "reposts")),
                    kind=str(cell(r, "kind") or "post").strip().lower() or "post",
                    extra={k: count(cell(r, k)) for k in ("impressions", "reads", "subscribed") if k in cols}))
            elif when:
                out.days.append(Day(day=when.date(), followers=count(cell(r, "followers")),
                                    views=count(cell(r, "views")), subscribed=count(cell(r, "subscribed")),
                                    unsubscribed=count(cell(r, "unsubscribed"))))
        out.notes.append(f"лист «{sheet}»: колонки — {', '.join(sorted(cols))}")
    out.posts = [p for p in out.posts if p.published_at.year > 1970 or p.views is not None]
    return out if out.posts or out.days else None
