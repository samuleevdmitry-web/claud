"""Соцсети для раздела SMM: общие типы — аккаунт, публикация, день статистики — и разбор чисел вида «1,2K»."""

from __future__ import annotations

import html
import re
from dataclasses import dataclass, field
from datetime import date, datetime


class SocialError(RuntimeError):
    pass


@dataclass
class Account:
    network: str
    account_id: str          # по чему аккаунт находится снова: имя канала, id сообщества, id канала YouTube
    title: str
    url: str
    followers: int | None    # подписчики сейчас; None — сеть их не показывает
    extra: dict = field(default_factory=dict)


@dataclass
class Post:
    post_id: str
    published_at: datetime
    title: str
    url: str
    views: int | None = None
    likes: int | None = None     # лайки или сумма реакций
    comments: int | None = None
    reposts: int | None = None
    kind: str = "post"
    extra: dict = field(default_factory=dict)


@dataclass
class Day:
    """Статистика аккаунта за день — то, что сеть отдаёт задним числом (ВКонтакте, выгрузка Дзена)."""

    day: date
    followers: int | None = None
    reach: int | None = None
    visitors: int | None = None
    views: int | None = None
    subscribed: int | None = None
    unsubscribed: int | None = None


_SUFFIX = {"k": 1_000, "к": 1_000, "тыс": 1_000, "m": 1_000_000, "м": 1_000_000, "млн": 1_000_000}
_COUNT = re.compile(r"(\d[\d\s  ]*(?:[.,]\d+)?)\s*(k|к|тыс|m|м|млн)?", re.IGNORECASE)


def count(value) -> int | None:
    """«1 234», «1.2K», «15 тыс.», 1234 → число; пусто или не число → None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return int(value)
    m = _COUNT.search(str(value))
    if not m:
        return None
    num = re.sub(r"[\s  ]", "", m.group(1)).replace(",", ".")
    try:
        n = float(num)
    except ValueError:
        return None
    return round(n * _SUFFIX.get((m.group(2) or "").lower(), 1))


def strip_tags(text: str) -> str:
    text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
    return html.unescape(re.sub(r"<[^>]+>", "", text))


def title_of(text: str | None, limit: int = 140) -> str:
    """Первая непустая строка текста — заголовок публикации."""
    for line in (text or "").splitlines():
        line = " ".join(line.split())
        if line:
            return line if len(line) <= limit else line[:limit - 1].rstrip() + "…"
    return ""
