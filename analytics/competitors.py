"""Конкуренты: список, проверка сайтов (страницы и sitemap), изменения, упоминания в сети, спрос на бренд.

Проверка раз в день (сборщик) и по кнопке «Проверить сейчас». Изменения страницы — сравнение с прошлым снимком:
ответ сервера, title, description, H1, текст (какие строки появились и пропали — строки из одних чисел и дат не
считаются, это счётчики и даты) и цены. Sitemap — какие страницы появились и пропали. Упоминания — что нашли поиск
Яндекса, Google Новости и Bing; новые — те, которых не было при прошлых проверках.
"""

from __future__ import annotations

import json
import re
import time
from collections.abc import Callable
from datetime import date, datetime, timedelta

import psycopg

from analytics.sources import web

DEMAND_EVERY = timedelta(days=25)   # спрос Вордстата обновляется раз в месяц
DEMAND_SINCE = date(2025, 1, 1)
SAMPLES = 8                         # примеров строк и адресов в описании изменения
_NOISE = re.compile(r"^[\d\s.,:;/\\\-–—+%()₽рубRUB]*$", re.IGNORECASE)


def _rows(conn: psycopg.Connection, sql: str, params=()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def names(c: dict) -> list[str]:
    """Название и другие названия конкурента — для поиска упоминаний и Вордстата."""
    out = [c["name"].strip()] + [x.strip() for x in (c.get("aliases") or "").split(",")]
    return list(dict.fromkeys(x for x in out if x))


# ----- список -----

def add(conn: psycopg.Connection, name: str, site: str, aliases: str = "", note: str = "") -> int:
    cid = conn.execute("INSERT INTO competitors (name, site, aliases, note, check_requested_at) VALUES (%s, %s, %s, %s, now()) "
                       "RETURNING competitor_id", (name.strip()[:200], site.strip()[:300], aliases.strip()[:500],
                                                    note.strip()[:2000])).fetchone()[0]
    home = web.homepage(site)
    if home:
        add_page(conn, cid, home)
    return cid


def update(conn: psycopg.Connection, cid: int, name: str, site: str, aliases: str, note: str) -> None:
    conn.execute("UPDATE competitors SET name = %s, site = %s, aliases = %s, note = %s WHERE competitor_id = %s",
                 (name.strip()[:200], site.strip()[:300], aliases.strip()[:500], note.strip()[:2000], cid))
    home = web.homepage(site)
    if home:
        add_page(conn, cid, home)


def remove(conn: psycopg.Connection, cid: int, restore: bool = False) -> None:
    conn.execute(f"UPDATE competitors SET removed_at = {'NULL' if restore else 'now()'} WHERE competitor_id = %s", (cid,))


def add_page(conn: psycopg.Connection, cid: int, url: str) -> None:
    url = url.strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    conn.execute("""
        INSERT INTO competitor_pages (competitor_id, url) VALUES (%s, %s)
        ON CONFLICT (competitor_id, url) DO UPDATE SET removed_at = NULL
    """, (cid, url[:1000]))


def remove_page(conn: psycopg.Connection, page_id: int) -> None:
    conn.execute("UPDATE competitor_pages SET removed_at = now() WHERE page_id = %s", (page_id,))


def request_check(conn: psycopg.Connection, cid: int | None = None) -> None:
    conn.execute("UPDATE competitors SET check_requested_at = now() WHERE removed_at IS NULL"
                 + (" AND competitor_id = %s" if cid else ""), (cid,) if cid else ())


def active(conn: psycopg.Connection, only_requested: bool = False) -> list[dict]:
    return _rows(conn, "SELECT * FROM competitors WHERE removed_at IS NULL"
                 + (" AND check_requested_at IS NOT NULL" if only_requested else "") + " ORDER BY name")


# ----- сравнение снимков -----

def _meaningful(lines: list[str]) -> list[str]:
    return [x for x in lines if not _NOISE.match(x)]


def page_changes(prev: dict | None, page: web.Page) -> list[tuple[str, str, dict]]:
    """Что изменилось на странице с прошлого снимка: (вид, описание, подробности)."""
    if prev is None:
        return []
    out = []
    if (prev.get("status") or 0) != page.status:
        out.append(("status", f"ответ сервера {prev.get('status')} → {page.status}", {}))
    for key, title in (("title", "Title"), ("description", "Description"), ("h1", "H1")):
        before, after = prev.get(key) or "", getattr(page, key) or ""
        if before != after and (before or after):
            out.append((key, f"{title}: «{before[:120]}» → «{after[:120]}»", {"before": before, "after": after}))
    if prev.get("lines") and prev.get("text_hash") != page.text_hash:
        old, new = set(prev["lines"]), set(page.lines)
        added = _meaningful([x for x in page.lines if x not in old])
        removed = _meaningful([x for x in prev["lines"] if x not in new])
        if added or removed:
            out.append(("text", f"текст: +{len(added)} строк, −{len(removed)}",
                        {"added": added[:SAMPLES], "removed": removed[:SAMPLES]}))
    before_prices, after_prices = {float(x) for x in prev.get("prices") or []}, set(page.prices)
    if prev.get("prices") is not None and before_prices != after_prices and (before_prices or after_prices):
        appeared, gone = sorted(after_prices - before_prices), sorted(before_prices - after_prices)
        out.append(("prices", f"цены: появилось {len(appeared)}, пропало {len(gone)}",
                    {"appeared": appeared[:SAMPLES * 2], "gone": gone[:SAMPLES * 2]}))
    return out


def _save_change(conn, cid: int, page_id: int | None, kind: str, summary: str, details: dict) -> None:
    conn.execute("INSERT INTO competitor_changes (competitor_id, page_id, kind, summary, details) VALUES (%s, %s, %s, %s, %s)",
                 (cid, page_id, kind, summary[:1000], json.dumps(details, ensure_ascii=False, default=str)))


def check_pages(conn: psycopg.Connection, s, robots: web.Robots, cid: int, log: Callable[[str], None]) -> list[str]:
    errors = []
    pages = _rows(conn, "SELECT page_id, url FROM competitor_pages WHERE competitor_id = %s AND removed_at IS NULL "
                        "ORDER BY page_id", (cid,))
    for p in pages:
        prev = (_rows(conn, "SELECT status, title, description, h1, text_hash, lines, prices FROM competitor_snapshots "
                            "WHERE page_id = %s AND error IS NULL ORDER BY fetched_at DESC LIMIT 1", (p["page_id"],))
                or [None])[0]
        if not robots.allowed(p["url"]):
            errors.append(f"{p['url']}: запрещено в robots.txt")
            continue
        try:
            status, body, final = web.fetch(s, p["url"])
        except web.WebError as exc:
            conn.execute("INSERT INTO competitor_snapshots (page_id, error) VALUES (%s, %s)", (p["page_id"], str(exc)[:500]))
            errors.append(str(exc))
            continue
        page = web.parse_page(status, final, body)
        for kind, summary, details in page_changes(prev, page):
            _save_change(conn, cid, p["page_id"], kind, f"{p['url']}: {summary}", details)
        with conn.transaction():
            conn.execute("""
                INSERT INTO competitor_snapshots (page_id, status, title, description, h1, words, links, prices, text_hash, lines)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            """, (p["page_id"], page.status, page.title, page.description, page.h1, page.words, page.links, page.prices,
                  page.text_hash, page.lines))
            # текст хранится только у последнего снимка — у прошлых остаются итоги
            conn.execute("UPDATE competitor_snapshots SET lines = '{}' WHERE page_id = %s AND fetched_at < "
                         "(SELECT max(fetched_at) FROM competitor_snapshots WHERE page_id = %s)", (p["page_id"], p["page_id"]))
        log(f"  {p['url']}: {page.status}, {page.words} слов, цен {len(page.prices)}")
        time.sleep(web.PAUSE)
    return errors


def check_sitemap(conn: psycopg.Connection, s, robots: web.Robots, c: dict, today: date,
                  log: Callable[[str], None]) -> list[str]:
    home = web.homepage(c["site"])
    if not home:
        return []
    urls = web.sitemap(s, robots, home)
    if urls is None:
        return ["sitemap.xml не найден или не читается"]
    cid = c["competitor_id"]
    known = {u: last for u, last in conn.execute("SELECT url, last_seen FROM competitor_urls WHERE competitor_id = %s",
                                                 (cid,)).fetchall()}
    first_time = not known
    current = set(urls)
    new = [u for u in urls if u not in known]
    gone = [u for u, last in known.items() if u not in current and last >= today - timedelta(days=40)]
    with conn.transaction():
        conn.cursor().executemany("""
            INSERT INTO competitor_urls (competitor_id, url, first_seen, last_seen) VALUES (%s, %s, %s, %s)
            ON CONFLICT (competitor_id, url) DO UPDATE SET last_seen = EXCLUDED.last_seen
        """, [(cid, u, today, today) for u in urls])  # у пропавших last_seen остаётся прежним
    if not first_time and (new or gone):
        _save_change(conn, cid, None, "sitemap", f"sitemap: +{len(new)} новых страниц, −{len(gone)} пропало",
                     {"added": new[:SAMPLES * 3], "removed": gone[:SAMPLES * 3]})
    log(f"  sitemap: {len(urls)} страниц" + ("" if first_time else f", новых {len(new)}, пропало {len(gone)}"))
    return []


# ----- упоминания и спрос -----

Search = Callable[[str], list[web.Mention]]


def find_mentions(conn: psycopg.Connection, c: dict, sources: dict[str, Search], log: Callable[[str], None],
                  status: dict[str, dict] | None = None) -> list[str]:
    """Упоминания конкурента по всем источникам. Сбой источника пишется в status (общий для проверки), а не в
    ошибки конкурента: сайт конкурента при этом проверен."""
    status = status if status is not None else {}
    found = 0
    for source, search in sources.items():
        st = status.setdefault(source, {"found": 0, "error": None, "ok": False})
        for name in names(c):
            try:
                mentions = search(f'"{name}"')
            except web.WebError as exc:
                st["error"] = str(exc)
                break  # источник не отвечает — остальные названия по нему не спрашиваем
            st["ok"] = True
            st["found"] += len(mentions)
            for m in mentions:
                if c["site"] and web.same_site(m.url, c["site"]):
                    continue  # свой сайт конкурента — не упоминание
                cur = conn.execute("""
                    INSERT INTO competitor_mentions (competitor_id, url, source, title, snippet, published_at)
                    VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (competitor_id, url) DO NOTHING
                """, (c["competitor_id"], m.url[:1000], m.source, m.title, m.snippet, m.published))
                found += cur.rowcount
            time.sleep(web.PAUSE)
    log(f"  упоминаний новых: {found}")
    return []


def save_sources(conn: psycopg.Connection, status: dict[str, dict], used: list[str]) -> None:
    """Состояние источников последней проверки; выключенные источники со страницы убираются."""
    conn.execute("DELETE FROM mention_sources WHERE source <> ALL (%s)", (used,))
    for source, st in status.items():
        conn.execute("""
            INSERT INTO mention_sources (source, checked_at, ok_at, found, error)
            VALUES (%(s)s, now(), CASE WHEN %(ok)s THEN now() END, %(f)s, %(e)s)
            ON CONFLICT (source) DO UPDATE SET checked_at = now(), found = EXCLUDED.found, error = EXCLUDED.error,
                ok_at = coalesce(EXCLUDED.ok_at, mention_sources.ok_at)
        """, {"s": source, "ok": st["ok"], "f": st["found"], "e": (st["error"] or "")[:500] or None})


def sources_status(conn: psycopg.Connection) -> list[dict]:
    return _rows(conn, "SELECT * FROM mention_sources ORDER BY source")


def update_demand(conn: psycopg.Connection, c: dict, wordstat, regions: list[int], today: date) -> list[str]:
    last = conn.execute("SELECT max(loaded_at) FROM competitor_demand WHERE competitor_id = %s",
                        (c["competitor_id"],)).fetchone()[0]
    if wordstat is None or (last and datetime.now(last.tzinfo) - last < DEMAND_EVERY):
        return []
    errors = []
    for phrase in names(c):
        for region in regions:
            try:
                rows = wordstat.monthly(phrase.lower(), region, DEMAND_SINCE)
            except Exception as exc:  # noqa: BLE001 — ошибка Вордстата не мешает остальной проверке
                errors.append(f"Вордстат «{phrase}»: {exc}")
                break
            conn.cursor().executemany("""
                INSERT INTO competitor_demand (competitor_id, phrase, region_id, month, count) VALUES (%s, %s, %s, %s, %s)
                ON CONFLICT (competitor_id, phrase, region_id, month) DO UPDATE SET count = EXCLUDED.count, loaded_at = now()
            """, [(c["competitor_id"], phrase, region, r.month, r.count) for r in rows])
    return errors


def check(conn: psycopg.Connection, s, sources: dict[str, Search], wordstat, regions: list[int], today: date,
          only_requested: bool = False, log: Callable[[str], None] = print) -> int:
    """Проверить конкурентов: страницы, sitemap, упоминания, спрос. Возвращает число проверенных."""
    robots = web.Robots(s)
    done, status = 0, {}
    for c in active(conn, only_requested):
        log(f"=== конкурент {c['name']} ({c['site'] or 'без сайта'})")
        errors = check_pages(conn, s, robots, c["competitor_id"], log)
        try:
            errors += check_sitemap(conn, s, robots, c, today, log)
        except web.WebError as exc:
            errors.append(str(exc))
        errors += find_mentions(conn, c, sources, log, status)
        errors += update_demand(conn, c, wordstat, regions, today)
        conn.execute("UPDATE competitors SET checked_at = now(), check_requested_at = NULL, last_error = %s "
                     "WHERE competitor_id = %s", ("; ".join(errors)[:2000] or None, c["competitor_id"]))
        done += 1
    if done:
        save_sources(conn, status, list(sources))
    return done


# ----- страница -----

def overview(conn: psycopg.Connection, today: date, days: int = 30) -> list[dict]:
    since = today - timedelta(days=days)
    rows = _rows(conn, """
        SELECT c.*,
               (SELECT count(*) FROM competitor_changes x WHERE x.competitor_id = c.competitor_id AND x.detected_at >= %(s)s)
                   AS changes,
               (SELECT count(*) FROM competitor_urls u WHERE u.competitor_id = c.competitor_id
                   AND u.last_seen = (SELECT max(last_seen) FROM competitor_urls WHERE competitor_id = c.competitor_id)) AS urls,
               (SELECT count(*) FROM competitor_urls u WHERE u.competitor_id = c.competitor_id AND u.first_seen >= %(s)s
                   AND u.first_seen > (SELECT min(first_seen) FROM competitor_urls WHERE competitor_id = c.competitor_id))
                   AS urls_new,
               (SELECT count(*) FROM competitor_mentions m WHERE m.competitor_id = c.competitor_id AND m.found_at >= %(s)s)
                   AS mentions
        FROM competitors c ORDER BY c.removed_at IS NOT NULL, c.name
    """, {"s": since})
    demand = _rows(conn, """
        SELECT competitor_id, month, sum(count) AS demand FROM competitor_demand GROUP BY 1, 2 ORDER BY 1, 2
    """)
    by = {}
    for d in demand:
        by.setdefault(d["competitor_id"], []).append(d)
    for r in rows:
        series = by.get(r["competitor_id"], [])
        last = series[-1] if series else None
        year_ago = next((x for x in series if last and x["month"] == last["month"].replace(year=last["month"].year - 1)), None)
        r["demand"] = last and {"month": last["month"], "value": last["demand"],
                                "year_ago": year_ago["demand"] if year_ago else None}
    return rows


def changes(conn: psycopg.Connection, cid: int | None = None, limit: int = 100) -> list[dict]:
    return _rows(conn, """
        SELECT x.*, c.name FROM competitor_changes x JOIN competitors c USING (competitor_id)
        WHERE (%(c)s::bigint IS NULL OR x.competitor_id = %(c)s) ORDER BY x.detected_at DESC, x.change_id DESC LIMIT %(l)s
    """, {"c": cid, "l": limit})


def mentions(conn: psycopg.Connection, cid: int, limit: int = 50) -> list[dict]:
    return _rows(conn, "SELECT * FROM competitor_mentions WHERE competitor_id = %s ORDER BY found_at DESC, "
                       "published_at DESC NULLS LAST LIMIT %s", (cid, limit))


def pages(conn: psycopg.Connection, cid: int) -> list[dict]:
    return _rows(conn, """
        SELECT p.page_id, p.url, s.fetched_at, s.status, s.title, s.words, coalesce(cardinality(s.prices), 0) AS prices,
               s.error
        FROM competitor_pages p
        LEFT JOIN LATERAL (SELECT * FROM competitor_snapshots WHERE page_id = p.page_id ORDER BY fetched_at DESC LIMIT 1) s ON true
        WHERE p.competitor_id = %s AND p.removed_at IS NULL ORDER BY p.page_id
    """, (cid,))


def new_urls(conn: psycopg.Connection, cid: int, today: date, days: int = 30, limit: int = 50) -> list[dict]:
    return _rows(conn, """
        SELECT url, first_seen FROM competitor_urls
        WHERE competitor_id = %(c)s AND first_seen >= %(s)s
          AND first_seen > (SELECT min(first_seen) FROM competitor_urls WHERE competitor_id = %(c)s)
        ORDER BY first_seen DESC, url LIMIT %(l)s
    """, {"c": cid, "s": today - timedelta(days=days), "l": limit})
