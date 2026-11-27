"""Выдача Яндекса и Google по ключам (Arsenkin Tools): что снимать, как хранить и что из этого следует.

3-го числа каждого месяца сборщик снимает ТОП выдачи по ключам, которые важны (или выгрузки из интерфейса Arsenkin
кладутся в imports/arsenkin — import_folder): продвигаемые (раздел «Ассистент SEO»), ведущие
запросы рынка из последнего отчёта ассистента, затем самые частотные из таблицы семантики — всего не больше
ARSENKIN_KEYS (каждый ключ — платный запрос). Из ТОПа видно место своего сайта (точное, на дату и регион, в отличие от
средней позиции Вебмастера), кто стоит выше, сколько в ТОПе маркетплейсов и конкурентов из раздела «Конкуренты».

По кнопкам: подсветки Яндекса (для title, description и текста продвигаемых и ведущих ключей) и кластеризация
семантики по выдаче (одна страница на группу запросов с общим ТОПом).
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable
from datetime import date

import psycopg

from analytics.sources.arsenkin import (
    ENGINE_NAMES,
    GOOGLE,
    YANDEX,
    ArsenkinClient,
    ArsenkinError,
    domain,
)
from analytics.sources.semantics import normalize

BATCH = 50  # запросов в одной задаче
MARKETPLACES = {"ozon.ru", "wildberries.ru", "market.yandex.ru", "avito.ru", "megamarket.ru", "aliexpress.ru", "mm.ru",
                "lamoda.ru", "kazanexpress.ru", "lemanapro.ru", "vseinstrumenti.ru"}
BOARDS = {"pulscen.ru", "satom.ru", "tiu.ru", "all.biz", "flagma.ru", "blizko.ru", "yell.ru", "2gis.ru", "zoon.ru",
          "deal.by", "prom.ua", "tiu.kz", "satu.kz"}
CLUSTER_LIMIT = 500  # запросов семантики в кластеризации за раз


def kind_of(d: str) -> str:
    """Тип сайта в выдаче: маркетплейс, площадка-каталог компаний или обычный сайт."""
    if d in MARKETPLACES or any(d.endswith("." + m) for m in MARKETPLACES):
        return "marketplace"
    if d in BOARDS or any(d.endswith("." + b) for b in BOARDS):
        return "board"
    return "site"


KIND_NAMES = {"marketplace": "маркетплейс", "board": "площадка-каталог", "site": "сайт"}


SCOPES = {"focus": "только продвигаемые", "important": "продвигаемые и ведущие",
          "all": "продвигаемые, ведущие и частотные из семантики"}


def choose_keys(conn: psycopg.Connection, host_id: str | None, limit: int, scope: str = "all") -> list[str]:
    """Ключи для съёма выдачи: продвигаемые → ведущие из последнего отчёта ассистента → семантика по частотности →
    запросы Вебмастера по показам. Без повторов, не больше limit. scope — до какого шага брать (SCOPES)."""
    out: dict[str, str] = {}

    def take(rows):
        for (phrase,) in rows:
            norm = normalize(phrase or "")
            if norm and norm not in out and len(out) < limit:
                out[norm] = phrase.strip()

    if host_id:
        take(conn.execute("SELECT phrase FROM seo_focus WHERE host_id = %s AND removed_at IS NULL ORDER BY added_at",
                          (host_id,)).fetchall())
        row = conn.execute("SELECT summary FROM seo_reports WHERE host_id = %s ORDER BY created_at DESC LIMIT 1",
                           (host_id,)).fetchone()
        if scope != "focus":
            take([(h,) for h in ((row[0] or {}).get("heads") or [])] if row else [])
    if scope != "all":
        return list(out.values())
    take(conn.execute("SELECT phrase FROM semantic_keywords ORDER BY frequency DESC NULLS LAST, phrase LIMIT %s",
                      (limit,)).fetchall())
    if host_id:
        take(conn.execute("""
            SELECT min(query) FROM webmaster_query_daily WHERE host_id = %s AND date > current_date - 28
            GROUP BY lower(query) ORDER BY sum(impressions) DESC LIMIT %s
        """, (host_id, limit)).fetchall())
    return list(out.values())


def save_top(conn: psycopg.Connection, results: dict[tuple[str, int], list[str]], engines: list[tuple[int, int]],
             depth: int, today: date) -> int:
    regions = dict(engines)
    rows, checked = [], []
    for (query, t), urls in results.items():
        engine, norm = ENGINE_NAMES[t], normalize(query)
        checked.append((engine, regions[t], today, norm, query, depth))
        rows += [(engine, regions[t], today, norm, query, i, u[:1000], domain(u), depth)
                 for i, u in enumerate(urls[:depth], 1)]
    with conn.transaction():
        for engine, region, day, norm, *_ in checked:
            conn.execute("DELETE FROM serp_results WHERE engine = %s AND region = %s AND checked_on = %s AND norm = %s",
                         (engine, region, day, norm))
        conn.cursor().executemany("""
            INSERT INTO serp_checked (engine, region, checked_on, norm, query, depth) VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (engine, region, checked_on, norm) DO UPDATE SET depth = EXCLUDED.depth
        """, checked)
        conn.cursor().executemany("""
            INSERT INTO serp_results (engine, region, checked_on, norm, query, position, url, domain, depth)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, rows)
    return len(rows)


def engines_of(region_yandex: int, region_google: int) -> list[tuple[int, int]]:
    return [(YANDEX, region_yandex)] + ([(GOOGLE, region_google)] if region_google else [])


def run_top(conn: psycopg.Connection, client: ArsenkinClient, keys: list[str], engines: list[tuple[int, int]],
            depth: int, today: date, log: Callable[[str], None] = print) -> int:
    loaded = 0
    for start in range(0, len(keys), BATCH):
        batch = keys[start:start + BATCH]
        loaded += save_top(conn, client.top(batch, engines, depth), engines, depth, today)
        log(f"  выдача: {start + len(batch)} из {len(keys)} ключей")
    return loaded


def run_highlights(conn: psycopg.Connection, client: ArsenkinClient, keys: list[str], region: int, today: date) -> int:
    found = client.highlights(keys, region)
    conn.cursor().executemany("""
        INSERT INTO serp_highlights (region, checked_on, norm, query, words) VALUES (%s, %s, %s, %s, %s)
        ON CONFLICT (region, norm, checked_on) DO UPDATE SET words = EXCLUDED.words
    """, [(region, today, normalize(q), q, words) for q, words in found.items()])
    return len(found)


def run_clustering(conn: psycopg.Connection, client: ArsenkinClient, region: int) -> int:
    phrases = [p for (p,) in conn.execute("SELECT phrase FROM semantic_keywords ORDER BY frequency DESC NULLS LAST "
                                          "LIMIT %s", (CLUSTER_LIMIT,)).fetchall()]
    if not phrases:
        raise ArsenkinError("Нечего кластеризовать: таблица семантики пуста")
    clusters = client.clustering(phrases, region)
    with conn.transaction():
        run_id = conn.execute("INSERT INTO serp_cluster_runs (region, queries, clusters) VALUES (%s, %s, %s) "
                              "RETURNING run_id", (region, len(phrases), len(clusters))).fetchone()[0]
        rows = {}
        for c in clusters:
            for phrase, ws, main in c.phrases:
                rows[normalize(phrase)] = (run_id, c.name[:300], normalize(phrase), phrase, ws, main, c.topurl)
        conn.cursor().executemany("INSERT INTO serp_clusters (run_id, cluster, norm, phrase, ws, is_main, topurl) "
                                  "VALUES (%s, %s, %s, %s, %s, %s, %s)", list(rows.values()))
    return len(clusters)


# ----- запросы по кнопкам -----

REQUEST_KINDS = {"top": "выдача сейчас", "highlights": "подсветки", "clustering": "кластеризация семантики"}


def request(conn: psycopg.Connection, kind: str, params: dict | None = None) -> bool:
    if kind not in REQUEST_KINDS:
        return False
    if conn.execute("SELECT 1 FROM arsenkin_requests WHERE kind = %s AND done_at IS NULL", (kind,)).fetchone():
        return False  # уже ждёт выполнения
    conn.execute("INSERT INTO arsenkin_requests (kind, params) VALUES (%s, %s)",
                 (kind, json.dumps(params or {}, ensure_ascii=False)))
    return True


def top_params(form: dict, keys_limit: int, depth: int) -> dict:
    """Параметры кнопки «Снять выдачу»: ключей 1–500, глубина 10–100, Google — да/нет, какие ключи."""
    def num(name, default, allowed=None, low=1, high=500):
        try:
            v = int(form.get(name) or default)
        except ValueError:
            v = default
        return v if (allowed and v in allowed) or (not allowed and low <= v <= high) else default
    scope = form.get("scope") if form.get("scope") in SCOPES else "all"
    return {"keys": num("keys", keys_limit), "depth": num("depth", depth, allowed=(10, 20, 30, 50, 100)),
            "google": form.get("google") in ("1", "on", "yes"), "scope": scope}


def pending(conn: psycopg.Connection) -> list[dict]:
    return _rows(conn, "SELECT * FROM arsenkin_requests WHERE done_at IS NULL ORDER BY created_at")


def requests_log(conn: psycopg.Connection, limit: int = 10) -> list[dict]:
    return _rows(conn, "SELECT * FROM arsenkin_requests ORDER BY created_at DESC LIMIT %s", (limit,))


def process(conn: psycopg.Connection, client: ArsenkinClient, host_id: str | None, keys_limit: int, depth: int,
            region_yandex: int, region_google: int, today: date, log: Callable[[str], None] = print) -> int:
    """Выполнить запросы по кнопкам. Ошибка одного запроса пишется в него и не мешает остальным."""
    done = 0
    for r in pending(conn):
        conn.execute("UPDATE arsenkin_requests SET started_at = now() WHERE request_id = %s", (r["request_id"],))
        try:
            if r["kind"] == "top":
                prm = r.get("params") or {}
                keys = choose_keys(conn, host_id, prm.get("keys") or keys_limit, prm.get("scope") or "all")
                google = region_google if prm.get("google", True) else 0
                if not keys:
                    raise ArsenkinError("нет ключей: добавьте продвигаемые в «Ассистенте SEO» или расширьте выбор")
                n = run_top(conn, client, keys, engines_of(region_yandex, google), prm.get("depth") or depth, today, log)
                result = (f"ключей {len(keys)} ({SCOPES.get(prm.get('scope') or 'all')}), "
                          f"{'Яндекс и Google' if google else 'Яндекс'}, ТОП-{prm.get('depth') or depth}: позиций {n}")
            elif r["kind"] == "highlights":
                keys = important_keys(conn, host_id)
                n = run_highlights(conn, client, keys, region_yandex, today) if keys else 0
                result = f"подсветки по {n} ключам" if keys else "нет продвигаемых и ведущих ключей"
            else:
                result = f"групп: {run_clustering(conn, client, region_yandex)}"
            conn.execute("UPDATE arsenkin_requests SET done_at = now(), result = %s WHERE request_id = %s",
                         (result, r["request_id"]))
        except ArsenkinError as exc:
            conn.execute("UPDATE arsenkin_requests SET done_at = now(), error = %s WHERE request_id = %s",
                         (str(exc)[:500], r["request_id"]))
        done += 1
    return done


def important_keys(conn: psycopg.Connection, host_id: str | None, limit: int = 50) -> list[str]:
    """Продвигаемые и ведущие ключи — для подсветок."""
    if not host_id:
        return []
    keys = [p for (p,) in conn.execute("SELECT phrase FROM seo_focus WHERE host_id = %s AND removed_at IS NULL",
                                       (host_id,)).fetchall()]
    row = conn.execute("SELECT summary FROM seo_reports WHERE host_id = %s ORDER BY created_at DESC LIMIT 1",
                       (host_id,)).fetchone()
    keys += (row[0] or {}).get("heads") or [] if row else []
    return list(dict.fromkeys(keys))[:limit]


# ----- чтение -----

def _rows(conn: psycopg.Connection, sql: str, params=()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


def latest(conn: psycopg.Connection, project: str) -> dict[str, dict]:
    """По каждому ключу — последний съём выдачи: место сайта в Яндексе и Google, ТОП-10 Яндекса, подсветки, кластер."""
    checked = _rows(conn, """
        SELECT DISTINCT ON (norm, engine) norm, engine, region, checked_on, depth, query FROM serp_checked
        ORDER BY norm, engine, checked_on DESC
    """)
    out: dict[str, dict] = defaultdict(dict)
    if not checked:
        return out
    days = {(c["engine"], c["checked_on"]) for c in checked}
    urls: dict[tuple, list[tuple[int, str]]] = defaultdict(list)
    for engine, day in days:
        for norm, pos, url in conn.execute("SELECT norm, position, url FROM serp_results WHERE engine = %s AND "
                                           "checked_on = %s ORDER BY norm, position", (engine, day)).fetchall():
            urls[engine, day, norm].append((pos, url))
    own = domain(project)
    for c in checked:
        ranked = urls.get((c["engine"], c["checked_on"], c["norm"]), [])  # (позиция, адрес) — как сохранены
        pos, url = next(((p, u) for p, u in ranked if domain(u) == own or domain(u).endswith("." + own)), (None, None))
        out[c["norm"]][c["engine"]] = {"position": pos, "url": url, "date": c["checked_on"], "depth": c["depth"],
                                       "region": c["region"],
                                       "top": [{"position": p, "url": u, "domain": domain(u), "kind": kind_of(domain(u))}
                                               for p, u in ranked if p <= 10]}
    for norm, words, day in conn.execute("SELECT DISTINCT ON (norm) norm, words, checked_on FROM serp_highlights "
                                         "ORDER BY norm, checked_on DESC").fetchall():
        out[norm]["highlights"] = {"words": words, "date": day}
    run = conn.execute("SELECT run_id, created_at FROM serp_cluster_runs ORDER BY created_at DESC LIMIT 1").fetchone()
    if run:
        members: dict[str, list[str]] = defaultdict(list)
        rows = conn.execute("SELECT cluster, norm, phrase FROM serp_clusters WHERE run_id = %s ORDER BY ws DESC NULLS LAST",
                            (run[0],)).fetchall()
        for cluster, _norm, phrase in rows:
            members[cluster].append(phrase)
        for cluster, norm, _phrase in rows:
            out[norm]["cluster"] = {"name": cluster, "phrases": members[cluster], "date": run[1].date()}
    return out


def status(conn: psycopg.Connection, project: str) -> dict:
    """Итог последнего съёма: сколько ключей, где сайт (ТОП-3 / ТОП-10 / ниже / нет), когда."""
    out = {}
    for engine in ("yandex", "google"):
        day = conn.execute("SELECT max(checked_on) FROM serp_checked WHERE engine = %s", (engine,)).fetchone()[0]
        if not day:
            continue
        own = dict(conn.execute("""
            SELECT c.norm, min(r.position) FILTER (WHERE r.domain = %(p)s OR r.domain LIKE '%%.' || %(p)s)
            FROM serp_checked c LEFT JOIN serp_results r USING (engine, region, checked_on, norm)
            WHERE c.engine = %(e)s AND c.checked_on = %(d)s GROUP BY c.norm
        """, {"p": project, "e": engine, "d": day}).fetchall())
        positions = list(own.values())
        out[engine] = {"date": day, "checked": len(positions), "top3": sum(1 for p in positions if p and p <= 3),
                       "top10": sum(1 for p in positions if p and p <= 10),
                       "deeper": sum(1 for p in positions if p and p > 10), "absent": sum(1 for p in positions if not p)}
    return out


def top_domains(conn: psycopg.Connection, engine: str = "yandex", limit: int = 20) -> list[dict]:
    """Кто чаще всего в ТОП-10 по нашим ключам (последний съём) и сколько их было в прошлый раз."""
    days = [d for (d,) in conn.execute("SELECT DISTINCT checked_on FROM serp_checked WHERE engine = %s "
                                       "ORDER BY 1 DESC LIMIT 2", (engine,)).fetchall()]
    if not days:
        return []
    rows = _rows(conn, """
        SELECT domain, count(DISTINCT norm) FILTER (WHERE checked_on = %(d)s) AS in_top,
               round(avg(position) FILTER (WHERE checked_on = %(d)s), 1) AS avg_position,
               count(DISTINCT norm) FILTER (WHERE checked_on = %(p)s) AS in_top_prev
        FROM serp_results WHERE engine = %(e)s AND position <= 10 AND checked_on IN (%(d)s, %(p)s)
        GROUP BY domain HAVING count(DISTINCT norm) FILTER (WHERE checked_on = %(d)s) > 0
        ORDER BY in_top DESC, avg_position LIMIT %(l)s
    """, {"e": engine, "d": days[0], "p": days[-1] if len(days) > 1 else date.min, "l": limit})
    for r in rows:
        r["kind"] = kind_of(r["domain"])
        r["date"], r["prev_date"] = days[0], days[1] if len(days) > 1 else None
    return rows


def visibility(conn: psycopg.Connection, domains: list[str], engine: str = "yandex") -> dict[str, dict]:
    """Видимость доменов в выдаче по нашим ключам: в ТОП-10 и ТОП-3 на последнем съёме и на предыдущем."""
    days = [d for (d,) in conn.execute("SELECT DISTINCT checked_on FROM serp_checked WHERE engine = %s "
                                       "ORDER BY 1 DESC LIMIT 2", (engine,)).fetchall()]
    if not days or not domains:
        return {}
    out = {}
    for d in domains:
        if not d:
            continue
        rows = conn.execute("""
            SELECT checked_on, count(DISTINCT norm) FILTER (WHERE position <= 10), count(DISTINCT norm) FILTER (WHERE position <= 3),
                   (SELECT count(DISTINCT norm) FROM serp_checked WHERE engine = %(e)s AND checked_on = r.checked_on)
            FROM serp_results r WHERE engine = %(e)s AND checked_on = ANY (%(days)s)
              AND (domain = %(d)s OR domain LIKE '%%.' || %(d)s)
            GROUP BY checked_on
        """, {"e": engine, "days": days, "d": d}).fetchall()
        by_day = {day: (top10, top3, total) for day, top10, top3, total in rows}
        cur = by_day.get(days[0], (0, 0, None))
        prev = by_day.get(days[1], (0, 0, None)) if len(days) > 1 else None
        out[d] = {"date": days[0], "top10": cur[0], "top3": cur[1],
                  "top10_prev": prev[0] if prev else None, "prev_date": days[1] if len(days) > 1 else None}
    return out


def top10_count(conn: psycopg.Connection, project: str, engine: str, d1: date, d2: date, n: int = 10) -> int | None:
    """Сколько ключей в ТОП-n на последнем съёме в периоде (для целей стратегии)."""
    day = conn.execute("SELECT max(checked_on) FROM serp_checked WHERE engine = %s AND checked_on BETWEEN %s AND %s",
                       (engine, d1, d2)).fetchone()[0]
    if not day:
        return None
    return conn.execute("""
        SELECT count(*) FROM (
            SELECT norm, min(position) FILTER (WHERE domain = %(p)s OR domain LIKE '%%.' || %(p)s) AS pos
            FROM serp_results WHERE engine = %(e)s AND checked_on = %(d)s GROUP BY norm) x
        WHERE pos <= %(n)s
    """, {"p": project, "e": engine, "d": day, "n": n}).fetchone()[0]


def positions_between(conn: psycopg.Connection, project: str, norm: str, d1: date, d2: date) -> float | None:
    """Среднее место сайта в выдаче Яндекса по ключу за период (съёмы, где ключ проверяли; нет в ТОПе — глубина + 1)."""
    rows = conn.execute("""
        SELECT c.checked_on, c.depth,
               min(r.position) FILTER (WHERE r.domain = %(p)s OR r.domain LIKE '%%.' || %(p)s)
        FROM serp_checked c LEFT JOIN serp_results r USING (engine, region, checked_on, norm)
        WHERE c.engine = 'yandex' AND c.norm = %(n)s AND c.checked_on BETWEEN %(d1)s AND %(d2)s
        GROUP BY c.checked_on, c.depth
    """, {"p": project, "n": norm, "d1": d1, "d2": d2}).fetchall()
    values = [float(pos if pos else depth + 1) for _, depth, pos in rows]
    return sum(values) / len(values) if values else None


# ----- выгрузки из интерфейса Arsenkin (папка imports/arsenkin) -----

SERP_FILES_VERSION = 1
SERP_FILE_KINDS = {"positions": "позиции сайта", "top": "ТОП выдачи", "history": "история позиций по датам"}


def save_file_rows(conn: psycopg.Connection, parsed, project: str, region_yandex: int, region_google: int) -> int:
    """Строки выгрузки → те же таблицы, что и съём по API. У позиций своего сайта без адреса — адрес главной, чтобы
    место находилось по домену."""
    regions = {"yandex": region_yandex, "google": region_google or 0}
    checked: dict[tuple, tuple] = {}
    results: dict[tuple, list[tuple[int, str]]] = {}
    for r in parsed.rows:
        region = r.region or regions[r.engine]
        k = (r.engine, region, r.day, normalize(r.query))
        checked[k] = (*k, r.query, parsed.depth)
        if r.position:
            url = r.url or f"https://{project}/"
            results.setdefault(k, []).append((r.position, url))
    with conn.transaction():
        for engine, region, day, norm, *_ in checked.values():
            conn.execute("DELETE FROM serp_results WHERE engine = %s AND region = %s AND checked_on = %s AND norm = %s",
                         (engine, region, day, norm))
        conn.cursor().executemany("""
            INSERT INTO serp_checked (engine, region, checked_on, norm, query, depth) VALUES (%s, %s, %s, %s, %s, %s)
            ON CONFLICT (engine, region, checked_on, norm) DO UPDATE SET depth = EXCLUDED.depth, query = EXCLUDED.query
        """, list(checked.values()))
        rows = []
        for (engine, region, day, norm), items in results.items():
            query = checked[engine, region, day, norm][4]
            for pos, url in {p: u for p, u in sorted(items)}.items():  # одна строка на позицию
                rows.append((engine, region, day, norm, query, pos, url[:1000], domain(url), parsed.depth))
        conn.cursor().executemany("""
            INSERT INTO serp_results (engine, region, checked_on, norm, query, position, url, domain, depth)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """, rows)
    return len(checked)


def import_folder(conn: psycopg.Connection, folder, project: str, region_yandex: int, region_google: int, today: date,
                  log: Callable[[str], None] = print) -> int:
    """Новые выгрузки Arsenkin из imports/arsenkin: раз разобранный файл повторно не читается (как выгрузки CRM)."""
    from pathlib import Path

    from analytics.sources import excel, serp_files
    from analytics.sources.crm_files import sha256

    folder = Path(folder)
    if not folder.is_dir():
        return 0
    known = {sha for (sha,) in conn.execute("SELECT sha256 FROM crm_imports WHERE kind IN ('serp', 'unknown') "
                                            "AND parser_version >= %s", (SERP_FILES_VERSION,)).fetchall()}
    loaded = 0
    for path in sorted(x for x in folder.iterdir() if x.suffix.lower() in excel.EXTENSIONS):
        sha = sha256(path)
        if sha in known:
            continue
        try:
            parsed = serp_files.parse(path, today)
        except Exception as exc:  # noqa: BLE001 — битый файл не мешает остальным
            parsed, error = None, f"не прочитан: {type(exc).__name__}: {str(exc)[:200]}"
        else:
            error = None if parsed else "не узнан: нужна колонка с запросом и колонка с позицией (или даты в заголовках)"
        if parsed:
            n = save_file_rows(conn, parsed, project, region_yandex, region_google)
            days = sorted({r.day for r in parsed.rows})
            engines = sorted({r.engine for r in parsed.rows})
            message = (f"Arsenkin: {SERP_FILE_KINDS[parsed.kind]} — запросов {len({r.query for r in parsed.rows})}, "
                       f"{', '.join('Яндекс' if e == 'yandex' else 'Google' for e in engines)}, "
                       f"съём {days[0]:%d.%m.%Y}" + (f"–{days[-1]:%d.%m.%Y}" if len(days) > 1 else "")
                       + "\n" + "\n".join(parsed.notes))
            kind, month, rows = "serp", days[-1].replace(day=1), n
        else:
            message, kind, month, rows = f"Arsenkin: {error}", "unknown", today.replace(day=1), 0
        conn.execute("""
            INSERT INTO crm_imports (sha256, file_name, kind, month, rows_loaded, parser_version, message)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (sha256) DO UPDATE SET file_name = EXCLUDED.file_name, kind = EXCLUDED.kind, month = EXCLUDED.month,
                rows_loaded = EXCLUDED.rows_loaded, parser_version = EXCLUDED.parser_version, message = EXCLUDED.message,
                imported_at = now()
        """, (sha, f"arsenkin/{path.name}", kind, month, rows, SERP_FILES_VERSION, message))
        log(f"  {path.name}: {message.splitlines()[0]}")
        loaded += bool(parsed)
    return loaded
