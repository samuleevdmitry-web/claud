"""SMM: Telegram, MAX, ВКонтакте, YouTube и Дзен — подписчики, публикации, просмотры и реакции, переходы на сайт.

Сбор раз в день: подписчики — снимок на сегодня (история копится снимками; ВКонтакте и выгрузки Дзена дают дни задним
числом), публикации — новые и обновлённые просмотры за последние POST_WINDOW дней. Переходы на сайт и заявки из
соцсетей — из Метрики (срезы «Социальные сети», «Мессенджеры», «Рекомендательные системы»).
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Callable
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import psycopg
from psycopg.types.json import Jsonb

from analytics.config import Settings
from analytics.sources import web
from analytics.sources.social import Account, Day, Post, SocialError

NETWORKS = {"telegram": "Telegram", "max": "MAX", "vk": "ВКонтакте", "youtube": "YouTube", "dzen": "Дзен"}
# как сеть называется в Метрике — по ключу и названию значения в срезах SOCIAL_SLICES
METRIKA = {
    "telegram": r"telegram|телеграм",
    "max": r"(^|[^a-zа-я])(max|макс)([^a-zа-я]|$)",
    "vk": r"vkontakte|вконтакте|(^|[^a-z])vk([^a-z]|$)",
    "youtube": r"youtube|ютуб",
    "dzen": r"(^|[^a-z])zen|дзен",
}
SOCIAL_SLICES = ("social", "messenger", "recommendation")
POST_WINDOW = 60
TZ = "Europe/Moscow"
DZEN_FILES_VERSION = 1


def _rows(conn: psycopg.Connection, sql: str, params=()) -> list[dict]:
    with conn.cursor() as cur:
        cur.execute(sql, params)
        names = [c.name for c in cur.description]
        return [dict(zip(names, row)) for row in cur.fetchall()]


# ----- настройки -----

def configured(settings: Settings) -> dict[str, list[str]]:
    """Сеть → аккаунты для сбора. MAX без списка — все каналы, где есть бот."""
    out = {}
    if settings.telegram_channels:
        out["telegram"] = settings.telegram_channels
    if settings.max_token:
        out["max"] = settings.max_channels or [""]
    if settings.vk_token and settings.vk_groups:
        out["vk"] = settings.vk_groups
    if settings.youtube_api_key and settings.youtube_channels:
        out["youtube"] = settings.youtube_channels
    if settings.dzen_channels:
        out["dzen"] = settings.dzen_channels
    return out


def missing(settings: Settings) -> dict[str, str]:
    """Что добавить в .env, чтобы сеть собиралась."""
    need = {
        "telegram": "строку TELEGRAM_CHANNELS — имя канала (t.me/<имя>)",
        "max": "строку MAX_TOKEN — токен бота MAX; бота добавить в канал администратором",
        "vk": "строку VK_TOKEN — ключ доступа сообщества или администратора" if not settings.vk_token
        else "строку VK_GROUPS — адрес сообщества",
        "youtube": "строку YOUTUBE_API_KEY — ключ YouTube Data API v3" if not settings.youtube_api_key
        else "строку YOUTUBE_CHANNELS — адрес канала",
        "dzen": "строку DZEN_CHANNELS — имя канала (dzen.ru/<имя>)",
    }
    have = configured(settings)
    return {k: v for k, v in need.items() if k not in have}


def _clients(settings: Settings) -> dict:
    from analytics.sources.dzen import DzenClient
    from analytics.sources.maxbot import MaxClient
    from analytics.sources.telegram import TelegramClient
    from analytics.sources.vk import VkClient
    from analytics.sources.youtube import YoutubeClient

    return {"telegram": lambda: TelegramClient(proxy=settings.telegram_proxy), "max": lambda: MaxClient(settings.max_token),
            "vk": lambda: VkClient(settings.vk_token), "youtube": lambda: YoutubeClient(settings.youtube_api_key),
            "dzen": lambda: DzenClient()}


def account_key(network: str, ref: str) -> str:
    from analytics.sources import dzen, telegram, vk

    if network == "telegram":
        return telegram.channel_name(ref)
    if network == "vk":
        return vk.group_name(ref)
    if network == "dzen":
        return dzen.channel_name(ref)
    if network == "youtube":
        return ref.strip().rstrip("/").rsplit("/", 1)[-1].lower()
    return ref.strip()


# ----- сбор -----

def sync(conn: psycopg.Connection, settings: Settings, since: date, today: date,
         log: Callable[[str], None] = print, clients: dict | None = None, only: set[str] | None = None) -> int:
    """Все настроенные сети (only — только эти). Ошибка одной сети не мешает остальным: она видна на странице SMM;
    если не удалось ни одной — ошибка всего сбора (видна на странице «Данные»)."""
    factories = clients or _clients(settings)
    post_since = min(since, today - timedelta(days=POST_WINDOW))
    total, errors, tried = 0, [], 0
    for network, refs in configured(settings).items():
        if only is not None and network not in only:
            continue
        try:
            client = factories[network]()
        except SocialError as exc:
            _error(conn, network, "", str(exc))
            errors.append(str(exc))
            tried += 1
            continue
        if network == "max":
            tried += 1
            try:
                for acc in client.channels([r for r in refs if r]):
                    total += _save(conn, acc, client.posts(acc.account_id, post_since), None, today)
                conn.execute("DELETE FROM smm_accounts WHERE network = 'max' AND account_id = ''")
            except (SocialError, web.WebError) as exc:
                _error(conn, network, "", str(exc))
                errors.append(str(exc))
            continue
        for ref in refs:
            tried += 1
            key = account_key(network, ref)
            try:
                total += _sync_account(conn, network, client, ref, key, post_since, since, today)
            except (SocialError, web.WebError) as exc:
                _error(conn, network, key, str(exc))
                errors.append(str(exc))
    if "dzen" in configured(settings) and (only is None or "dzen" in only) and settings.dzen_metrika_counter \
            and (settings.yandex_token or "dzen_metrika" in factories):
        key = account_key("dzen", settings.dzen_channels[0])
        tried += 1
        try:
            metrika = factories["dzen_metrika"]() if "dzen_metrika" in factories else _metrika_client(settings)
            pages = sync_dzen_metrika(conn, metrika, settings.dzen_metrika_counter, key, since, today)
            log(f"  SMM: Дзен по Метрике (счётчик {settings.dzen_metrika_counter}) — публикаций в отчёте {pages}")
            conn.execute("UPDATE smm_accounts SET extra = (extra - 'metrika_error' - 'metrika_error_at') || %s "
                         "WHERE network = 'dzen' AND account_id = %s",
                         (Jsonb({"metrika_at": datetime.now(timezone.utc).isoformat()}), key))
        except Exception as exc:  # noqa: BLE001 — Метрика Дзена не мешает остальным сетям
            text = str(exc)
            if "403" in text or "401" in text:
                text = (f"нет доступа к счётчику {settings.dzen_metrika_counter}: дайте доступ аккаунту, чей токен "
                        "в .env (Метрика → счётчик → Настройка → Доступы)")
            conn.execute("""
                INSERT INTO smm_accounts (network, account_id, title, extra) VALUES ('dzen', %s, %s, %s)
                ON CONFLICT (network, account_id) DO UPDATE SET extra = smm_accounts.extra || EXCLUDED.extra
            """, (key, key, Jsonb({"metrika_error": f"Метрика Дзена: {text}"[:400],
                                   "metrika_error_at": datetime.now(timezone.utc).isoformat()})))
            errors.append(f"Метрика Дзена: {text}")
    for e in errors:
        log(f"  SMM: {e}")
    log(f"  SMM: публикаций обновлено {total}" + (f", ошибок {len(errors)}" if errors else ""))
    if tried and len(errors) == tried:
        raise SocialError("; ".join(errors))
    return total


# ----- Дзен по счётчику Метрики -----

DZEN_PAGE_MONTHS = 3  # публикации месяца — за последние 3 месяца при каждом сборе, при первом — за год


def _metrika_client(settings: Settings):
    from analytics.sources.metrika import MetrikaClient

    return MetrikaClient(settings.yandex_token)


def _month_end(m: date) -> date:
    return (m.replace(day=28) + timedelta(days=4)).replace(day=1) - timedelta(days=1)


def page_kind(url: str) -> str:
    """Что за страница Дзена по адресу: статья, видео, пост или страница канала."""
    u = url.lower()
    if "/a/" in u:
        return "статья"
    if "/video/" in u or "/shorts/" in u:
        return "видео"
    if "/b/" in u:
        return "пост"
    return "канал"


def sync_dzen_metrika(conn: psycopg.Connection, client, counter: int, account: str, since: date, today: date) -> int:
    """Счётчик Метрики канала Дзена: по дням (просмотры, посетители), по месяцам (визиты, посетители, просмотры, время)
    и публикации месяца. Возвращает, сколько строк публикаций загружено."""
    first = not conn.execute("SELECT 1 FROM smm_monthly WHERE network = 'dzen' AND account_id = %s LIMIT 1",
                             (account,)).fetchone()
    # первая загрузка — история за 2 года (у сбора соцсетей своя история короче); дальше — с начала прошлого месяца
    start = today - timedelta(days=730) if first else min(since, (today.replace(day=1) - timedelta(days=1)).replace(day=1))
    rep = client.report(counter, ["ym:s:users", "ym:s:pageviews"], ["ym:s:date"], start, today)
    days = []
    for r in rep.rows:
        try:
            day = date.fromisoformat(r["dimensions"][0]["name"][:10])
        except (KeyError, ValueError, TypeError):
            continue
        users, views = (int(v or 0) for v in r["metrics"][:2])
        days.append(Day(day=day, visitors=users, views=views))
    rep = client.report(counter, ["ym:s:visits", "ym:s:users", "ym:s:pageviews", "ym:s:avgVisitDurationSeconds"],
                        ["ym:s:startOfMonth"], start.replace(day=1), today)
    months = []
    for r in rep.rows:
        try:
            m = date.fromisoformat(r["dimensions"][0]["name"][:10]).replace(day=1)
        except (KeyError, ValueError, TypeError):
            continue
        visits, users, views, duration = r["metrics"][:4]
        months.append((m, int(visits or 0), int(users or 0), int(views or 0), float(duration or 0)))
    page_rows = []
    m = today.replace(day=1)
    for _ in range(12 if first else DZEN_PAGE_MONTHS):
        if m < start.replace(day=1):
            break
        rep = client.report(counter, ["ym:pv:pageviews", "ym:pv:users"], ["ym:pv:URLPath", "ym:pv:title"], m,
                            min(_month_end(m), today), top=100)
        for r in rep.rows:
            url = (r["dimensions"][0].get("name") or "").strip()
            if url:
                page_rows.append((m, url[:500], (r["dimensions"][1].get("name") or "")[:300],
                                  int(r["metrics"][0] or 0), int(r["metrics"][1] or 0)))
        m = (m - timedelta(days=1)).replace(day=1)
    with conn.transaction():
        conn.execute("""INSERT INTO smm_accounts (network, account_id, title, url) VALUES ('dzen', %s, %s, %s)
                        ON CONFLICT DO NOTHING""", (account, account, f"https://dzen.ru/{account}"))
        save_days(conn, "dzen", account, days)
        conn.cursor().executemany("""
            INSERT INTO smm_monthly (network, account_id, month, visits, users, pageviews, avg_duration)
            VALUES ('dzen', %s, %s, %s, %s, %s, %s)
            ON CONFLICT (network, account_id, month) DO UPDATE SET visits = EXCLUDED.visits, users = EXCLUDED.users,
                pageviews = EXCLUDED.pageviews, avg_duration = EXCLUDED.avg_duration
        """, [(account, *row) for row in months])
        for month in sorted({r[0] for r in page_rows}):
            conn.execute("DELETE FROM smm_pages WHERE network = 'dzen' AND account_id = %s AND month = %s", (account, month))
        merged: dict[tuple, list] = {}
        for month, url, title, views, users in page_rows:  # один адрес с разными заголовками — одной строкой
            acc = merged.setdefault((month, url), [title, 0, 0])
            acc[1] += views
            acc[2] += users
            acc[0] = acc[0] or title
        conn.cursor().executemany("""
            INSERT INTO smm_pages (network, account_id, month, url, title, pageviews, users)
            VALUES ('dzen', %s, %s, %s, %s, %s, %s)
        """, [(account, month, url, title, views, users) for (month, url), (title, views, users) in merged.items()])
    return len(merged)


def metrika_month(conn: psycopg.Connection, network: str, account: str, month: date) -> dict | None:
    rows = _rows(conn, "SELECT * FROM smm_monthly WHERE network = %s AND account_id = %s AND month = %s",
                 (network, account, month))
    return rows[0] if rows else None


def top_pages(conn: psycopg.Connection, network: str, account: str, month: date, limit: int = 10) -> list[dict]:
    rows = _rows(conn, """
        SELECT url, title, pageviews, users FROM smm_pages
        WHERE network = %s AND account_id = %s AND month = %s ORDER BY pageviews DESC, url LIMIT %s
    """, (network, account, month, limit))
    for r in rows:
        r["kind"] = page_kind(r["url"])
        r["link"] = r["url"] if r["url"].startswith("http") else f"https://dzen.ru{r['url']}"
    return rows


def set_followers(conn: psycopg.Connection, network: str, account: str, value: int, today: date) -> None:
    """Подписчики, введённые вручную (Дзен не показывает их ни в API, ни в Метрике): снимок на сегодня."""
    with conn.transaction():
        conn.execute("UPDATE smm_accounts SET followers = %s, extra = extra || '{\"manual_followers\": true}' "
                     "WHERE network = %s AND account_id = %s", (value, network, account))
        save_days(conn, network, account, [Day(day=today, followers=value)])


RETRY_EVERY_HOURS = 2


def failed_networks(conn: psycopg.Connection, hours: int = RETRY_EVERY_HOURS) -> set[str]:
    """Сети, у которых последняя проверка не удалась больше hours часов назад, — их пора повторить, не дожидаясь
    завтрашнего сбора (например, t.me был недоступен)."""
    return {n for (n,) in conn.execute("""
        SELECT DISTINCT network FROM smm_accounts
        WHERE error IS NOT NULL AND error_at < now() - make_interval(hours => %s)
          AND (checked_at IS NULL OR checked_at < error_at)
    """, (hours,)).fetchall()}


def new_networks(conn: psycopg.Connection, settings: Settings, hours: int = RETRY_EVERY_HOURS) -> set[str]:
    """Подключённые, но ещё ни разу не собранные: сеть без строки в smm_accounts (ключ только что добавили в .env);
    Дзен, у которого задан счётчик Метрики, а данных Метрики ещё нет (и последняя попытка — не меньше hours назад)."""
    have = {n for (n,) in conn.execute("SELECT DISTINCT network FROM smm_accounts").fetchall()}
    out = set(configured(settings)) - have
    if "dzen" in configured(settings) and settings.dzen_metrika_counter and settings.yandex_token \
            and not conn.execute("SELECT 1 FROM smm_monthly WHERE network = 'dzen' LIMIT 1").fetchone():
        tried = conn.execute("""
            SELECT 1 FROM smm_accounts WHERE network = 'dzen' AND (extra ? 'metrika_at'
              OR (extra->>'metrika_error_at')::timestamptz > now() - make_interval(hours => %s))
        """, (hours,)).fetchone()
        if not tried:  # Метрику Дзена ещё не загружали (загрузили, но пусто, — не повторяем каждые 15 минут)
            out.add("dzen")
    return out


def retry_failed(conn: psycopg.Connection, settings: Settings, today: date, log: Callable[[str], None] = print,
                 clients: dict | None = None) -> set[str]:
    """Новые сети (ключ только что добавили, счётчик Дзена) — сразу; сети с ошибкой — раз в RETRY_EVERY_HOURS часов.
    Возвращает, какие сети собраны."""
    networks = (failed_networks(conn) | new_networks(conn, settings)) & set(configured(settings))
    if networks:
        try:
            sync(conn, settings, today - timedelta(days=1), today, log, clients, only=networks)
        except SocialError:
            pass  # ошибки уже записаны у сетей; повтор — через RETRY_EVERY_HOURS часов
    return networks


def _sync_account(conn, network, client, ref, key, post_since, since, today) -> int:
    days = None
    if network == "telegram":
        acc, posts = client.channel(ref), client.posts(ref, post_since)
    elif network == "vk":
        from analytics.sources.vk import NO_STATS, VkError

        acc = client.group(ref)
        group_id = int(acc.account_id)
        try:
            posts, note = client.posts(group_id, post_since), ""
        except VkError as exc:  # ключ сообщества стену не читает — подписчики всё равно сохраняем
            if exc.code not in NO_STATS:
                raise
            posts, note = [], ("Публикации не читаются этим ключом (ключ сообщества стену часто не читает): "
                               "нужен сервисный ключ приложения ВКонтакте или ключ администратора сообщества")
        days = client.stats(group_id, since, today)
        acc.extra.update({"group_id": group_id, "stats": days is not None, "note": note})
    elif network == "youtube":
        acc, uploads = client.channel(ref)
        acc.extra["channel_id"] = acc.account_id
        posts = client.videos(uploads, post_since)
    elif network == "dzen":
        acc, posts = client.channel(ref), []
    else:
        raise SocialError(f"неизвестная сеть {network}")
    acc.account_id = key
    return _save(conn, acc, posts, days, today)


def _save(conn: psycopg.Connection, acc: Account, posts: list[Post], days: list[Day] | None, today: date) -> int:
    with conn.transaction():
        conn.execute("""
            INSERT INTO smm_accounts (network, account_id, title, url, followers, extra, checked_at, error, error_at)
            VALUES (%s, %s, %s, %s, %s, %s, now(), NULL, NULL)
            ON CONFLICT (network, account_id) DO UPDATE SET title = EXCLUDED.title, url = EXCLUDED.url,
                followers = coalesce(EXCLUDED.followers, smm_accounts.followers),
                extra = smm_accounts.extra || EXCLUDED.extra, checked_at = now(), error = NULL, error_at = NULL
        """, (acc.network, acc.account_id, acc.title, acc.url, acc.followers, Jsonb(acc.extra)))
        if acc.followers is not None:
            save_days(conn, acc.network, acc.account_id, [Day(day=today, followers=acc.followers)])
        if days:
            save_days(conn, acc.network, acc.account_id, days)
        save_posts(conn, acc.network, acc.account_id, posts, today)
    return len(posts)


def save_days(conn: psycopg.Connection, network: str, account_id: str, days: list[Day]) -> None:
    conn.cursor().executemany("""
        INSERT INTO smm_daily (network, account_id, day, followers, reach, visitors, views, subscribed, unsubscribed)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (network, account_id, day) DO UPDATE SET
            followers = coalesce(EXCLUDED.followers, smm_daily.followers),
            reach = coalesce(EXCLUDED.reach, smm_daily.reach), visitors = coalesce(EXCLUDED.visitors, smm_daily.visitors),
            views = coalesce(EXCLUDED.views, smm_daily.views),
            subscribed = coalesce(EXCLUDED.subscribed, smm_daily.subscribed),
            unsubscribed = coalesce(EXCLUDED.unsubscribed, smm_daily.unsubscribed)
    """, [(network, account_id, d.day, d.followers, d.reach, d.visitors, d.views, d.subscribed, d.unsubscribed)
          for d in days])


def save_posts(conn: psycopg.Connection, network: str, account_id: str, posts: list[Post], today: date) -> None:
    conn.cursor().executemany("""
        INSERT INTO smm_posts (network, account_id, post_id, published_at, title, url, kind, views, likes, comments,
                               reposts, extra, first_seen)
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (network, account_id, post_id) DO UPDATE SET published_at = EXCLUDED.published_at,
            title = EXCLUDED.title, url = EXCLUDED.url, kind = EXCLUDED.kind,
            views = coalesce(EXCLUDED.views, smm_posts.views), likes = coalesce(EXCLUDED.likes, smm_posts.likes),
            comments = coalesce(EXCLUDED.comments, smm_posts.comments),
            reposts = coalesce(EXCLUDED.reposts, smm_posts.reposts), extra = smm_posts.extra || EXCLUDED.extra,
            updated_at = now()
    """, [(network, account_id, p.post_id, p.published_at, p.title, p.url, p.kind, p.views, p.likes, p.comments,
           p.reposts, Jsonb(p.extra), today) for p in posts])


def _error(conn: psycopg.Connection, network: str, account_id: str, message: str) -> None:
    conn.execute("""
        INSERT INTO smm_accounts (network, account_id, title, error, error_at) VALUES (%s, %s, %s, %s, now())
        ON CONFLICT (network, account_id) DO UPDATE SET error = EXCLUDED.error, error_at = now()
    """, (network, account_id, account_id or NETWORKS[network], message[:500]))


def import_folder(conn: psycopg.Connection, folder, account: str, today: date,
                  log: Callable[[str], None] = print) -> int:
    """Выгрузки Дзен Студии из imports/dzen: раз разобранный файл повторно не читается."""
    from analytics.sources import dzen, excel
    from analytics.sources.crm_files import sha256

    folder = Path(folder)
    if not folder.is_dir():
        return 0
    known = {sha for (sha,) in conn.execute("SELECT sha256 FROM crm_imports WHERE kind IN ('dzen', 'unknown') "
                                            "AND parser_version >= %s", (DZEN_FILES_VERSION,)).fetchall()}
    loaded = 0
    for path in sorted(x for x in folder.iterdir() if x.suffix.lower() in excel.EXTENSIONS):
        sha = sha256(path)
        if sha in known:
            continue
        try:
            parsed = dzen.parse_export(path)
        except Exception as exc:  # noqa: BLE001 — битый файл не мешает остальным
            parsed, error = None, f"не прочитан: {type(exc).__name__}: {str(exc)[:200]}"
        else:
            error = None if parsed else "не узнан: нужна колонка с названием или датой и хотя бы одна с цифрами"
        if parsed:
            with conn.transaction():
                conn.execute("""INSERT INTO smm_accounts (network, account_id, title, url) VALUES ('dzen', %s, %s, %s)
                                ON CONFLICT DO NOTHING""", (account, account, f"{dzen.BASE}/{account}"))
                save_posts(conn, "dzen", account, parsed.posts, today)
                save_days(conn, "dzen", account, parsed.days)
            last = [d for d in parsed.days if d.followers is not None]
            if last:
                conn.execute("UPDATE smm_accounts SET followers = %s WHERE network = 'dzen' AND account_id = %s "
                             "AND (followers IS NULL OR checked_at IS NULL)",
                             (max(last, key=lambda d: d.day).followers, account))
            dates = sorted([p.published_at.date() for p in parsed.posts] + [d.day for d in parsed.days])
            message = (f"Дзен: публикаций {len(parsed.posts)}, дней {len(parsed.days)}"
                       + (f", {dates[0]:%d.%m.%Y}–{dates[-1]:%d.%m.%Y}" if dates else "") + "\n" + "\n".join(parsed.notes))
            kind, month, rows = "dzen", (dates[-1] if dates else today).replace(day=1), len(parsed.posts) + len(parsed.days)
            loaded += rows
        else:
            message, kind, month, rows = f"Дзен: {error}", "unknown", today.replace(day=1), 0
        conn.execute("""
            INSERT INTO crm_imports (sha256, file_name, kind, month, rows_loaded, parser_version, message)
            VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (sha256) DO UPDATE SET file_name = EXCLUDED.file_name, kind = EXCLUDED.kind, month = EXCLUDED.month,
                rows_loaded = EXCLUDED.rows_loaded, parser_version = EXCLUDED.parser_version, message = EXCLUDED.message,
                imported_at = now()
        """, (sha, path.name, kind, month, rows, DZEN_FILES_VERSION, message))
        log(f"  {path.name}: {message.splitlines()[0]}")
    return loaded


# ----- кнопка «Обновить сейчас» -----

def request(conn: psycopg.Connection) -> bool:
    if pending(conn):
        return False
    conn.execute("INSERT INTO smm_requests DEFAULT VALUES")
    return True


def pending(conn: psycopg.Connection) -> bool:
    return bool(conn.execute("SELECT 1 FROM smm_requests WHERE done_at IS NULL").fetchone())


def finish_requests(conn: psycopg.Connection, result: str | None, error: str | None) -> None:
    conn.execute("UPDATE smm_requests SET done_at = now(), result = %s, error = %s WHERE done_at IS NULL", (result, error))


def last_request(conn: psycopg.Connection) -> dict | None:
    rows = _rows(conn, "SELECT * FROM smm_requests ORDER BY created_at DESC LIMIT 1")
    return rows[0] if rows else None


# ----- отчёт -----

def _order(network: str) -> int:
    return list(NETWORKS).index(network) if network in NETWORKS else 99


def accounts(conn: psycopg.Connection) -> list[dict]:
    rows = _rows(conn, "SELECT * FROM smm_accounts")
    return sorted(rows, key=lambda r: (_order(r["network"]), r["account_id"]))


def followers_on(conn: psycopg.Connection, day: date) -> dict[tuple[str, str], int]:
    """Подписчики на конец дня day (последний снимок не позже его)."""
    return {(r["network"], r["account_id"]): r["followers"] for r in _rows(conn, """
        SELECT DISTINCT ON (network, account_id) network, account_id, followers FROM smm_daily
        WHERE day <= %s AND followers IS NOT NULL ORDER BY network, account_id, day DESC
    """, (day,))}


def followers_change(conn: psycopg.Connection, d1: date, d2: date) -> dict[tuple[str, str], dict]:
    """Подписчики на конец периода и прирост: к последнему снимку до d1, а если сбор начался внутри периода —
    к первому снимку в нём (since — с какого дня)."""
    end = followers_on(conn, d2)
    before = followers_on(conn, d1 - timedelta(days=1))
    first = {(r["network"], r["account_id"]): r for r in _rows(conn, """
        SELECT DISTINCT ON (network, account_id) network, account_id, day, followers FROM smm_daily
        WHERE day BETWEEN %s AND %s AND followers IS NOT NULL ORDER BY network, account_id, day
    """, (d1, d2))}
    out = {}
    for key, value in end.items():
        if key in before:
            out[key] = {"end": value, "change": value - before[key], "since": None}
        elif key in first and first[key]["day"] < d2:
            out[key] = {"end": value, "change": value - first[key]["followers"], "since": first[key]["day"]}
        else:
            out[key] = {"end": value, "change": None, "since": None}
    return out


def daily(conn: psycopg.Connection, network: str, d1: date, d2: date) -> list[dict]:
    return _rows(conn, """
        SELECT day, sum(reach) AS reach, sum(visitors) AS visitors, sum(subscribed) AS subscribed,
               sum(unsubscribed) AS unsubscribed
        FROM smm_daily WHERE network = %s AND day BETWEEN %s AND %s AND (reach IS NOT NULL OR visitors IS NOT NULL)
        GROUP BY day ORDER BY day
    """, (network, d1, d2))


def month_stats(conn: psycopg.Connection, d1: date, d2: date) -> dict[tuple[str, str], dict]:
    """Публикации месяца (по дате выхода) и статистика по дням за месяц — по аккаунтам."""
    out: dict[tuple[str, str], dict] = defaultdict(dict)
    for r in _rows(conn, f"""
        SELECT network, account_id, count(*) AS posts, sum(views) AS views, sum(likes) AS likes,
               sum(comments) AS comments, sum(reposts) AS reposts, count(views) AS with_views
        FROM smm_posts WHERE (published_at AT TIME ZONE '{TZ}')::date BETWEEN %s AND %s GROUP BY 1, 2
    """, (d1, d2)):
        reactions = sum(r[k] or 0 for k in ("likes", "comments", "reposts"))
        r["avg_views"] = r["views"] / r["with_views"] if r["with_views"] and r["views"] is not None else None
        r["er"] = 100.0 * reactions / r["views"] if r["views"] else None
        out[r["network"], r["account_id"]].update(r)
    for r in _rows(conn, """
        SELECT network, account_id, sum(reach) AS reach, sum(visitors) AS visitors, sum(subscribed) AS subscribed,
               sum(unsubscribed) AS unsubscribed, count(reach) AS reach_days
        FROM smm_daily WHERE day BETWEEN %s AND %s GROUP BY 1, 2
    """, (d1, d2)):
        out[r["network"], r["account_id"]].update({k: r[k] for k in ("reach", "visitors", "subscribed", "unsubscribed",
                                                                     "reach_days")})
    return out


def top_posts(conn: psycopg.Connection, d1: date, d2: date, limit: int = 15) -> list[dict]:
    return _rows(conn, f"""
        SELECT *, (published_at AT TIME ZONE '{TZ}')::date AS day,
               coalesce(likes, 0) + coalesce(comments, 0) + coalesce(reposts, 0) AS reactions
        FROM smm_posts WHERE (published_at AT TIME ZONE '{TZ}')::date BETWEEN %s AND %s
        ORDER BY views DESC NULLS LAST, published_at DESC LIMIT %s
    """, (d1, d2, limit))


def trend(conn: psycopg.Connection, until: date, months: int = 12) -> list[dict]:
    """По месяцам до until и по сетям: подписчики на конец месяца, публикации и их просмотры."""
    start = until.replace(day=1)
    for _ in range(months - 1):
        start = (start - timedelta(days=1)).replace(day=1)
    out = []
    month = start
    posts = {(r["month"], r["network"]): r for r in _rows(conn, f"""
        SELECT date_trunc('month', published_at AT TIME ZONE '{TZ}')::date AS month, network,
               count(*) AS posts, sum(views) AS views
        FROM smm_posts WHERE published_at AT TIME ZONE '{TZ}' >= %s GROUP BY 1, 2
    """, (start,))}
    while month <= until.replace(day=1):
        end = (month + timedelta(days=32)).replace(day=1) - timedelta(days=1)
        followers: dict[str, int] = defaultdict(int)
        for (network, _), n in followers_on(conn, end).items():
            followers[network] += n
        out.append({"month": month, "followers": dict(followers),
                    "posts": {n: (posts.get((month, n)) or {}).get("posts", 0) for n in NETWORKS},
                    "views": {n: (posts.get((month, n)) or {}).get("views") or 0 for n in NETWORKS}})
        month = end + timedelta(days=1)
    return out


def network_of(dim_key: str, dim_label: str) -> str | None:
    text = f"{dim_key} {dim_label}".lower()
    for network, pattern in METRIKA.items():
        if re.search(pattern, text):
            return network
    return None


def site_traffic(conn: psycopg.Connection, counter_id: int | None, audience: str, d1: date, d2: date) -> dict:
    """Переходы на сайт и заявки из соцсетей по Метрике: {(месяц, сеть): {visits, leads}} за месяцы [d1, d2]."""
    out: dict[tuple[date, str], dict] = defaultdict(lambda: {"visits": 0, "leads": 0})
    if not counter_id:
        return out
    for r in _rows(conn, """
        SELECT period_start, dim_key, dim_label, visits, leads FROM metrika_kpi
        WHERE counter_id = %s AND audience = %s AND grain = 'month' AND slice = ANY(%s) AND period_start BETWEEN %s AND %s
    """, (counter_id, audience, list(SOCIAL_SLICES), d1, d2)):
        network = network_of(r["dim_key"] or "", r["dim_label"] or "")
        if network:
            out[r["period_start"], network]["visits"] += r["visits"] or 0
            out[r["period_start"], network]["leads"] += r["leads"] or 0
    return out


def status(conn: psycopg.Connection) -> dict | None:
    row = _rows(conn, "SELECT max(checked_at) AS last, count(*) FILTER (WHERE checked_at IS NOT NULL) AS accounts "
                      "FROM smm_accounts")[0]
    return row if row["last"] else None


# ----- показатели для «Стратегии» -----

def metric(kind: str, network: str | None = None) -> Callable:
    def compute(conn, ctx, d1, d2):
        if kind in ("visits", "leads"):
            if not ctx.get("counter_id"):
                return None
            traffic = site_traffic(conn, ctx["counter_id"], ctx.get("audience", "humans"), d1.replace(day=1), d2)
            if not traffic:
                return None
            return sum(v[kind] for (_, n), v in traffic.items() if network in (None, n))
        if kind == "followers":
            values = [v for (n, _), v in followers_on(conn, d2).items() if network in (None, n)]
            return sum(values) if values else None
        if kind == "dzen_pageviews":
            return conn.execute("SELECT sum(pageviews) FROM smm_monthly WHERE network = 'dzen' AND month BETWEEN %s AND %s",
                                (d1.replace(day=1), d2)).fetchone()[0]
        if not conn.execute("SELECT 1 FROM smm_posts WHERE %s::text IS NULL OR network = %s LIMIT 1",
                            (network, network)).fetchone():
            return None
        column = {"posts": "count(*)", "views": "sum(views)"}[kind]
        return conn.execute(f"""
            SELECT coalesce({column}, 0) FROM smm_posts
            WHERE (published_at AT TIME ZONE '{TZ}')::date BETWEEN %s AND %s AND (%s::text IS NULL OR network = %s)
        """, (d1, d2, network, network)).fetchone()[0]
    return compute
