"""Выгрузки Arsenkin Tools из папки imports/arsenkin: позиции сайта и ТОП выдачи, снятые вручную в интерфейсе.

Колонки узнаются по смыслу заголовка: запрос (запрос, ключ, фраза), позиция (позиция, место), адрес (url, адрес,
страница, релевантный), поисковик (поисковик, пс, поисковая система), регион, дата. Два вида таблиц:
- строки «запрос — позиция — адрес»: позиции своего сайта (одна строка на запрос) или целый ТОП (несколько строк
  на запрос с разными сайтами);
- таблица «запрос — даты в заголовках»: история позиций своего сайта по датам съёма.
Позиция «-», «нет», «>100», пусто или 0 — сайта в выдаче нет. Дата съёма — из колонки «Дата», из даты в заголовке,
из имени файла (2026-12-03, 03.12.2026) или дата загрузки.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path

from analytics.sources import excel

QUERY = ("запрос", "ключ", "фраза", "поисковый запрос", "ключевая фраза", "keyword", "query")
POSITION = ("позиция", "место", "position", "pos")
URL = ("url", "адрес", "страница", "релевантн", "ссылка", "link")
ENGINE = ("поисковик", "пс", "поисковая система", "search engine", "se")
REGION = ("регион", "region")
DATE = ("дата", "date")
_DATE_TEXT = re.compile(r"(\d{4})-(\d{2})-(\d{2})|(\d{2})\.(\d{2})\.(\d{4})")


@dataclass
class SerpRow:
    engine: str           # yandex | google
    day: date
    query: str
    position: int | None  # None — сайта (или адреса) в выдаче нет
    url: str | None
    region: int | None = None


@dataclass
class SerpFile:
    rows: list[SerpRow] = field(default_factory=list)
    depth: int = 10
    kind: str = ""        # positions | top | history
    notes: list[str] = field(default_factory=list)


def _cell(v) -> str:
    return re.sub(r"\s+", " ", str(v if v is not None else "")).strip()


def _kind(h: str) -> str | None:
    h = h.lower()
    if not h:
        return None
    for name, prefixes in (("query", QUERY), ("position", POSITION), ("engine", ENGINE), ("region", REGION),
                           ("date", DATE), ("url", URL)):
        if h == "пс" and name != "engine":
            continue
        if any(h.startswith(p) or (len(p) > 3 and p in h) for p in prefixes):
            return name
    return None


def _date(v) -> date | None:
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    m = _DATE_TEXT.search(_cell(v))
    if not m:
        return None
    try:
        return date(int(m[1]), int(m[2]), int(m[3])) if m[1] else date(int(m[6]), int(m[5]), int(m[4]))
    except ValueError:
        return None


def _position(v) -> int | None:
    s = _cell(v).replace(",", ".")
    if not s or s in ("-", "—", "–") or s.lower() in ("нет", "не найден", "n/a") or s.startswith(">"):
        return None
    try:
        p = int(float(s))
    except ValueError:
        return None
    return p if p > 0 else None


def engine_of(text: str) -> str | None:
    t = (text or "").lower()
    if "google" in t or "гугл" in t:
        return "google"
    if "yandex" in t or "яндекс" in t:
        return "yandex"
    return None


def parse(path: Path, today: date) -> SerpFile | None:
    """Выгрузка Arsenkin → строки выдачи; None — таблица не узнана."""
    out = SerpFile()
    file_day = _date(path.stem) or today
    file_engine = engine_of(path.stem)
    for sheet, rows in excel.read_sheets(path).items():
        header_at, cols, dates = None, {}, {}
        for i, row in enumerate(rows[:15]):
            kinds = {j: _kind(_cell(c)) for j, c in enumerate(row)}
            found = {k: j for j, k in reversed(list(kinds.items())) if k}
            day_cols = {j: _date(c) for j, c in enumerate(row) if kinds.get(j) is None and _date(c)}
            if "query" in found and ("position" in found or day_cols):
                header_at, cols, dates = i, found, day_cols
                break
        if header_at is None:
            continue
        sheet_engine = engine_of(sheet) or file_engine or "yandex"
        for row in rows[header_at + 1:]:
            def get(name, row=row, cols=cols):
                j = cols.get(name)
                return row[j] if j is not None and j < len(row) else None
            query = _cell(get("query"))
            if not query:
                continue
            engine = engine_of(_cell(get("engine"))) or sheet_engine
            region = _position(get("region"))
            if "position" in cols:
                url = _cell(get("url")) or None
                out.rows.append(SerpRow(engine, _date(get("date")) or file_day, query, _position(get("position")),
                                        url if url and "." in url else None, region))
            for j, day in dates.items():
                if j < len(row):
                    out.rows.append(SerpRow(engine, day, query, _position(row[j]), None, region))
        out.notes.append(f"лист «{sheet}»: колонки — " + ", ".join(sorted(cols)) + (f", дат {len(dates)}" if dates else ""))
    if not out.rows:
        return None
    per_query = {}
    for r in out.rows:
        per_query.setdefault((r.engine, r.day, r.query), set()).add(r.url)
    out.kind = "history" if any(r.url is None for r in out.rows) and len({r.day for r in out.rows}) > 1 else \
        "top" if max(len(v) for v in per_query.values()) > 1 else "positions"
    out.depth = max(10, max((r.position or 0) for r in out.rows))
    return out
