"""Страница дашборда на настоящем PostgreSQL с синтетическими данными (нужен TEST_DATABASE_URL)."""

import os
from datetime import date, timedelta

import pytest

from analytics import db
from analytics.dashboard.pages import trend_months
from analytics.format import delta, fmt_change, fmt_duration, fmt_int, fmt_pct
from analytics.sync import sync_metrika, sync_webmaster
from tests.fakes import FakeMetrikaClient, FakeWebmasterClient, dim

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")


def test_formatting():
    assert fmt_int(23061) == "23 061"
    assert fmt_pct(25.384) == "25,4%"
    assert fmt_duration(153.9) == "2 мин 34 с"
    assert fmt_change(120, 100) == "+20,0%" and fmt_change(80, 100) == "−20,0%"
    assert delta(17.2, 18.1, "pp", good="down").tone == "good"
    assert delta(7.8, 7.67, "abs", good="down").tone == "bad"
    assert delta(100, 100, "pct").text == "без изменений"


def test_robot_break_is_not_good_news():
    """Как у oldos.ru: роботов было 50–78%, с августа — ровно 0%, а всего визитов столько же. Это не «роботы ушли»,
    а «роботов перестали отделять» — «только люди» с августа несравнимы с прошлыми месяцами."""
    from analytics import insights as ins

    rows = [{"month": date(2026, m, 1), "all_visits": a, "human_visits": h, "robots_pct": round(100 * (a - h) / a, 1)}
            for m, a, h in ((4, 17024, 8243), (5, 23042, 9486), (6, 26370, 10705), (7, 17175, 12784),
                            (8, 23061, 23061), (9, 17593, 17593), (10, 23037, 23037))]
    b = ins.robot_break(rows)
    assert b["since"] == date(2026, 8, 1) and b["share_before"] > 40
    text = ins.robot_break_text(b)
    assert text.startswith("С августа 2026 Метрика не отмечает роботов") and "«только люди» выросли" in text
    findings = ins.traffic_summary({}, 0.0, 0.0, [], date(2026, 9, 1), False, "humans", b)
    assert [x.kind for x in findings] == ["question"]
    # роботы правда ушли — весь трафик упал на их долю: это не разрыв
    gone = rows[:4] + [{**r, "all_visits": 6000, "human_visits": 6000} for r in rows[4:]]
    assert ins.robot_break(gone) is None and ins.robot_breaks(gone) == []
    # фильтр в счётчике выключили — с ноября роботы снова видны; август–октябрь остаются помеченными
    later = rows + [{"month": date(2026, 11, 1), "all_visits": 40000, "human_visits": 22000, "robots_pct": 45.0}]
    assert ins.robot_break(later) is None
    (closed,) = ins.robot_breaks(later)
    assert closed["until"] == date(2026, 10, 1) and not closed["ongoing"]
    assert ins.robot_break_text(closed).startswith("С августа 2026 по октябрь 2026 Метрика не отмечала роботов")


def test_trend_months_keeps_gaps_and_drops_current():
    rows = [
        {"month": date(2026, 7, 1), "days_with_data": 31, "days_in_month": 31, "visits": 10},
        {"month": date(2026, 8, 1), "days_with_data": 12, "days_in_month": 31, "visits": 3},
        {"month": date(2026, 9, 1), "days_with_data": 30, "days_in_month": 30, "visits": 12},
        {"month": date(2026, 11, 1), "days_with_data": 10, "days_in_month": 30, "visits": 4},
    ]
    shown, skipped = trend_months(rows, current=date(2026, 11, 1), coverage=True)
    assert [(r["month"].month, r.get("visits")) for r in shown] == [(7, 10), (8, None), (9, 12)]
    assert skipped == ["авг 2026 (12 из 31 дн.)"]


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from analytics.dashboard.app import app

    for name, value in {
        "DATABASE_URL": TEST_DATABASE_URL or "",
        "METRIKA_COUNTERS": "42",
        "METRIKA_MAPS_COUNTERS": "",
        "WEBMASTER_HOSTS": "https:example.ru:443",
        "METRIKA_LEAD_GOALS": "1",
    }.items():
        monkeypatch.setenv(name, value)
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
    return TestClient(app)


@needs_db
def test_empty_database_explains_itself(client):
    page = client.get("/")
    assert page.status_code == 200
    assert "Данных пока нет" in page.text


@needs_db
def test_first_load_in_progress(client):
    with db.connect(TEST_DATABASE_URL) as conn:
        db.upsert_counter(conn, {"id": 42, "name": "example.ru", "site2": {"site": "example.ru"}}, "site")
    page = client.get("/")
    assert page.status_code == 200
    assert "Данных пока нет" in page.text


@needs_db
def test_page_with_data(client):
    aug, sep = date(2026, 8, 1), date(2026, 9, 1)
    data = {
        ("month", "total"): [(aug, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {1: (10, 9)}),
                             (sep, [], [1200, 900, 3000, 18.0, 2.6, 160.0], {1: (15, 14)})],
        ("month", "source"): [(sep, [dim("Переходы из поисковых систем", "organic")],
                               [700, 500, 2000, 9.0, 3.0, 200.0], {1: (12, 11)})],
    }
    goals = [{"id": 1, "name": "Отправил контактные данные", "type": "contact_data_sent"}]
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient(goals, data), 42, frozenset({1}), "lastsign",
                     since=aug, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
        search = {date(2026, 9, d): (100, 5, 8.0, 3.0) for d in range(1, 31)}
        sync_webmaster(conn, FakeWebmasterClient(search, [], []), "https:example.ru:443",
                       since=aug, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)

    page = client.get("/", params={"month": "2026-09"})
    assert page.status_code == 200
    text = page.text
    assert "Сентябрь 2026" in text and "сравнение с августом 2026" in text
    assert "1 200" in text                      # визиты за сентябрь
    assert "▲ 20,0%" in text                    # +20% к августу
    assert "Переходы из поисковых систем" in text   # таблица каналов
    assert "3 000" in text                      # показы в поиске за сентябрь (100 × 30)
    assert 'id="chart-data"' in text


@needs_db
def test_every_section_renders(client):
    aug, sep = date(2026, 8, 1), date(2026, 9, 1)
    china = dim("Китай", "134")
    data = {
        ("month", "total"): [(aug, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {1: (10, 9)}),
                             (sep, [], [1200, 900, 3000, 18.0, 2.6, 160.0], {1: (15, 14)})],
        ("month", "country"): [(sep, [dim("Россия", "225")], [1000, 750, 2600, 15.0, 2.8, 170.0], {1: (15, 14)}),
                               (sep, [china], [200, 150, 400, 60.0, 1.1, 20.0], {})],
        ("month", "hour"): [(sep, [dim(f"{h}:00", str(h))], [50, 40, 100, 18.0, 2.0, 100.0], {1: (1, 1)}) for h in range(24)],
    }
    goals = [{"id": 1, "name": "Отправил контактные данные", "type": "contact_data_sent"}]
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient(goals, data, humans_share=0.8), 42, frozenset({1}), "lastsign",
                     since=aug, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
    for path in ("/", "/traffic", "/traffic?tab=geo", "/traffic?tab=time", "/traffic?tab=sources", "/leads",
                 "/search", "/pf", "/recs", "/report", "/sales", "/email", "/keywords", "/seo", "/strategy", "/competitors", "/dev", "/smm", "/upload",
                 "/keywords/detail?k=ткань", "/demand", "/maps", "/status", "/traffic?tab=content",
                 "/traffic?tab=audience", "/traffic?tab=tech"):
        page = client.get(path, params={"month": "2026-09"})
        assert page.status_code == 200, path
        assert "не построен" not in page.text and "Не всё удалось построить" not in page.text, path
    geo = client.get("/traffic", params={"month": "2026-09", "tab": "geo", "aud": "all"}).text
    assert "Аналитическая сводка" in geo and "Китай" in geo  # вывод про страны без продаж
    humans = client.get("/", params={"month": "2026-09", "aud": "humans"}).text
    assert "960" in humans  # 1200 визитов × 0,8 — «только люди» читаются отдельно
    status = client.get("/status", params={"month": "2026-09"}).text
    assert "Роботы в трафике" in status and "20,0%" in status

    # «Только люди / Весь трафик» — только в «Трафике»; другие разделы — «только люди», что бы ни было в адресе
    overview = client.get("/", params={"month": "2026-09", "aud": "all"}).text
    assert 'aria-label="Аудитория"' not in overview and "960" in overview
    everything = client.get("/traffic", params={"month": "2026-09", "aud": "all"}).text
    assert 'aria-label="Аудитория"' in everything and "1\xa0200" in everything
    assert "Роботы за сентябрь 2026: 240 визитов из 1\xa0200 (20,0%)" in everything
    sources = client.get("/traffic", params={"month": "2026-09", "aud": "humans", "tab": "sources"}).text
    assert "Роботы за сентябрь" in sources
    # счётчик сам вычищает роботов по поведению — объясняем, почему кнопки совпадают
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("UPDATE metrika_counters SET filter_robots = 2 WHERE counter_id = 42")
    filtered = client.get("/traffic", params={"month": "2026-09", "aud": "all"}).text
    assert "включено «Фильтровать роботов по поведению»" in filtered
    # фильтр в счётчике включён — выбирать нечего: переключателя нет, цифры без роботов
    assert 'aria-label="Аудитория"' not in filtered and "960" in filtered


@needs_db
def test_pf_section_flags_bot_traces(client):
    sep, oct_ = date(2026, 9, 1), date(2026, 10, 1)
    days = [date(2026, 9, 1) + timedelta(days=i) for i in range(42)]
    yandex, google = dim("Яндекс", "yandex"), dim("Google", "google")
    data = {
        ("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {}), (oct_, [], [900, 700, 2200, 20.0, 2.5, 150.0], {})],
        ("day", "total"): [(d, [], [60, 50, 150, 20.0, 2.5, 150.0], {}) for d in days],
        # последнюю неделю Яндекс проседает вдвое, Google — нет
        ("day", "search_engine"): [(d, [yandex], [15 if d >= days[-7] else 30, 25, 60, 10.0, 2.5, 150.0], {}) for d in days]
                                  + [(d, [google], [30, 25, 60, 10.0, 2.5, 150.0], {}) for d in days],
    }
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=days[-1], today=days[-1] + timedelta(days=1), log=lambda _: None)
        host = "https:example.ru:443"
        conn.execute("INSERT INTO webmaster_summary (host_id, snapshot_date) VALUES (%s, %s)", (host, days[-1]))
        rows = [(host, date(2026, 10, 5), "ткань для тюбингов", 1, 1, 12.0),
                (host, date(2026, 10, 5), "ленточная фурнитура", 9, 9, 11.0),
                (host, date(2026, 10, 6), "ткань для тюбингов example.ru", 3, 2, 1.0),
                (host, date(2026, 10, 6), "обычный запрос", 500, 4, 14.0)]
        conn.cursor().executemany("INSERT INTO webmaster_query_daily (host_id, date, query, impressions, clicks, position) "
                         "VALUES (%s, %s, %s, %s, %s, %s)", rows)
        conn.cursor().executemany("INSERT INTO rabbit_positions (project, date, query, frequency, position) VALUES (%s, %s, %s, %s, %s)",
                         [("example.ru", date(2026, 10, 6), q, 5, p) for q, p in (("ткань для тюбингов", 12),
                                                                                  ("ленточная фурнитура", 1))])
    page = client.get("/pf", params={"month": "2026-10", "aud": "all"}).text
    assert "Тревога" in page and "Похоже на санкции Яндекса" in page
    assert "ткань для тюбингов example.ru" in page
    overview = client.get("/", params={"month": "2026-10", "aud": "all"}).text
    assert "ПФ: Похоже на санкции" in overview


@needs_db
def test_seo_assistant_page_and_buttons(client):
    sep, oct_ = date(2026, 9, 1), date(2026, 10, 1)
    data = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {}),
                                 (oct_, [], [900, 700, 2200, 20.0, 2.5, 150.0], {})]}
    host, last = "https:example.ru:443", date(2026, 11, 15)
    days = [last - timedelta(days=i) for i in range(56)]
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 10, 31), today=date(2026, 11, 2), log=lambda _: None)
        conn.execute("INSERT INTO webmaster_summary (host_id, snapshot_date) VALUES (%s, %s)", (host, last))
        rows = [(host, d, q, f"https://example.ru/{page}", 20, clicks, pos)
                for d in days for q, page, clicks, pos in (("оксфорд 600d", "oxford", 1, 8.0), ("кордура", "cordura", 2, 2.0),
                                                           ("ткань для палаток", "tents", 0, 35.0))]
        conn.cursor().executemany("INSERT INTO webmaster_query_daily (host_id, date, query, top_url, impressions, clicks, "
                                  "position) VALUES (%s, %s, %s, %s, %s, %s, %s)", rows)
        conn.execute("INSERT INTO semantic_keywords (norm, phrase, frequency) VALUES ('ткань для чехлов', 'ткань для чехлов', 1200)")
    page = client.get("/seo", params={"month": "2026-10"})
    assert page.status_code == 200
    text = page.text
    assert "Ситуация по ключам" in text and "не построен" not in text and "Не всё удалось построить" not in text
    assert "«оксфорд 600d»" in text and "Почти в ТОПе" in text and "Выбрать ключи для продвижения" in text
    assert 'class="nav-group"' in text and ">SEO<" in text  # раздел SEO в меню

    moved = client.post("/seo/action", data={"site": "42", "action": "focus_add", "k": ["оксфорд 600d", "ткань для чехлов"],
                                             "target": "3"}, follow_redirects=False)
    assert moved.status_code == 303 and "msg=added" in moved.headers["location"] and moved.headers["location"].endswith("#focus")
    text = client.get(moved.headers["location"].split("#")[0]).text
    assert "Взято в продвижение: 2" in text and "цель ТОП-3" in text and "продвигаем с" in text

    with db.connect(TEST_DATABASE_URL) as conn:
        rec_id = conn.execute("SELECT rec_id FROM seo_recs WHERE status = 'open' AND norm = 'оксфорд 600d' LIMIT 1").fetchone()[0]
    done = client.post("/seo/action", data={"site": "42", "action": "rec_done", "rec": str(rec_id),
                                            "done_on": "2026-11-10", "note": "переписали title"}, follow_redirects=False)
    assert done.status_code == 303
    text = client.get(done.headers["location"].split("#")[0]).text
    assert "Отмечено как внедрённое" in text and "переписали title" in text and "рано судить" in text

    # кнопки принимаются только со страниц самого дашборда
    foreign = client.post("/seo/action", data={"site": "42", "action": "run"}, headers={"Origin": "https://evil.example"},
                          follow_redirects=False)
    assert foreign.status_code == 403
    with db.connect(TEST_DATABASE_URL) as conn:
        assert conn.execute("SELECT count(*) FROM seo_recs WHERE status = 'done'").fetchone()[0] == 1


@needs_db
def test_strategy_page_edits(client):
    sep = date(2026, 9, 1)
    data = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
    text = client.get("/strategy").text
    assert "Стратегия маркетинга на 2027 год" in text and "SEO: поиск Яндекса" in text and "не построен" not in text
    with db.connect(TEST_DATABASE_URL) as conn:
        goal = conn.execute("SELECT item_id FROM strategy_items WHERE kind = 'goal' ORDER BY item_id LIMIT 1").fetchone()[0]
    saved = client.post("/strategy/action", data={"site": "42", "y": "2027", "action": "save", "item": str(goal),
                                                  "title": "Выручка digital +30%"}, follow_redirects=False)
    assert saved.status_code == 303
    added = client.post("/strategy/action", data={"site": "42", "y": "2027", "period": "q3", "action": "add",
                                                  "kind": "kpi_block", "title": "Маркетплейсы", "weight": "20"},
                        follow_redirects=False)
    assert added.status_code == 303 and "period=q3" in added.headers["location"]
    text = client.get(added.headers["location"].split("#")[0]).text
    assert "Добавлено." in text and "Маркетплейсы" in text and "Выручка digital +30%" in client.get("/strategy").text
    assert client.post("/strategy/action", data={"site": "42", "action": "delete", "item": str(goal)},
                       headers={"Origin": "https://evil.example"}).status_code == 403


@needs_db
def test_competitors_page(client):
    sep = date(2026, 9, 1)
    data = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
    assert "Конкурентов пока нет" in client.get("/competitors").text
    added = client.post("/competitors/action", data={"site": "42", "action": "add", "name": "Текстиль Плюс",
                                                     "domain": "ex.ru", "aliases": "Textile Plus"}, follow_redirects=False)
    assert added.status_code == 303
    text = client.get(added.headers["location"].split("#")[0]).text
    assert "Конкурент добавлен" in text and "Текстиль Плюс" in text and "проверка запрошена" in text
    with db.connect(TEST_DATABASE_URL) as conn:
        cid, domain = conn.execute("SELECT competitor_id, site FROM competitors").fetchone()
        assert domain == "ex.ru"  # поле сайта конкурента не путается со скрытым полем сайта дашборда
        assert conn.execute("SELECT url FROM competitor_pages").fetchone()[0] == "https://ex.ru/"
        conn.execute("INSERT INTO competitor_changes (competitor_id, kind, summary, details) VALUES "
                     "(%s, 'sitemap', 'sitemap: +1 новых страниц, −0 пропало', '{\"added\": [\"https://ex.ru/new\"]}')", (cid,))
    text = client.get("/competitors").text
    assert "Лента изменений" in text and "https://ex.ru/new" in text and "не построен" not in text
    assert client.post("/competitors/action", data={"site": "42", "action": "remove", "competitor": str(cid)},
                       follow_redirects=False).status_code == 303
    assert "Сняты с отслеживания — 1" in client.get("/competitors").text


@needs_db
def test_serp_block_and_competitor_visibility(client, monkeypatch):
    from analytics import serp

    sep = date(2026, 9, 1)
    data = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
        conn.execute("INSERT INTO webmaster_summary (host_id, snapshot_date) VALUES ('https:example.ru:443', '2026-11-20')")
        conn.execute("INSERT INTO webmaster_query_daily (host_id, date, query, impressions, clicks, position) "
                     "VALUES ('https:example.ru:443', '2026-11-20', 'оксфорд', 50, 2, 8)")
        conn.execute("INSERT INTO competitors (name, site) VALUES ('Ткани Плюс', 'tkani.ru')")
        serp.save_top(conn, {("оксфорд", 1): ["https://tkani.ru/a", "https://example.ru/b", "https://ozon.ru/c"]},
                      [(1, 213)], 20, date(2026, 11, 23))
    text = client.get("/seo").text
    assert "API не подключён" in text
    monkeypatch.setenv("ARSENKIN_TOKEN", "t")
    text = client.get("/seo").text
    assert "Кто чаще всего в ТОП-10 Яндекса" in text and "tkani.ru" in text and "маркетплейс" in text
    assert "в «Конкурентах»" in text and "не построен" not in text
    assert "Снять выдачу" in text and "только продвигаемые" in text
    sent = client.post("/seo/action", data={"site": "42", "action": "serp_top", "scope": "important", "keys": "20",
                                            "depth": "10"}, follow_redirects=False)
    assert sent.status_code == 303 and "msg=serp_requested" in sent.headers["location"]
    with db.connect(TEST_DATABASE_URL) as conn:
        (req,) = serp.pending(conn)
        assert req["kind"] == "top" and req["params"] == {"keys": 20, "depth": 10, "google": False, "scope": "important"}
    comp = client.get("/competitors").text
    assert "В ТОП-10 Яндекса" in comp and "ТОП-3: 1" in comp


@needs_db
def test_month_change_changes_maps_and_search_charts(client, monkeypatch):
    """При смене месяца меняются графики по дням, а на графиках по месяцам выделяется выбранный месяц."""
    import json
    import re

    sep, oct_ = date(2026, 9, 1), date(2026, 10, 1)
    goals = [{"id": 11, "name": "Клик на позвонить - Олдос", "type": "action"},
             {"id": 12, "name": "Построить маршрут - Олдос", "type": "action"}]
    site = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {}), (oct_, [], [900, 700, 2200, 20.0, 2.5, 150.0], {})]}
    card = {("month", "total"): [(sep, [], [300, 250, 400, 60.0, 1.2, 40.0], {11: (30, 30), 12: (10, 10)}),
                                 (oct_, [], [200, 150, 300, 60.0, 1.2, 40.0], {11: (12, 12), 12: (40, 40)})],
            ("day", "total"): [(d, [], [10, 8, 12, 60.0, 1.2, 40.0], {11: (1 if d.month == 9 else 3, 1), 12: (2, 2)})
                               for d in (sep + timedelta(days=i) for i in range(61))]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], site), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 10, 31), today=date(2026, 11, 2), log=lambda _: None)
        sync_metrika(conn, FakeMetrikaClient(goals, card, name="Олдос"), 777, frozenset(), "lastsign",
                     since=sep, until=date(2026, 10, 31), today=date(2026, 11, 2), log=lambda _: None, kind="maps")
        conn.execute("INSERT INTO webmaster_summary (host_id, snapshot_date) VALUES ('https:example.ru:443', '2026-11-01')")
        conn.cursor().executemany("INSERT INTO webmaster_search_daily (host_id, date, shows, clicks) VALUES (%s, %s, %s, %s)",
                                  [("https:example.ru:443", sep + timedelta(days=i), 100 + i, 5) for i in range(61)])
    monkeypatch.setenv("METRIKA_MAPS_COUNTERS", "777")

    def charts(path, month):
        page = client.get(path, params={"month": month}).text
        assert "не построен" not in page, path
        return json.loads(re.search(r'<script id="chart-data" type="application/json">(.*?)</script>', page, re.S).group(1))

    sep_maps, oct_maps = charts("/maps", "2026-09"), charts("/maps", "2026-10")
    assert sep_maps["maps_777"]["selected"] == "сен 2026" and oct_maps["maps_777"]["selected"] == "окт 2026"
    assert sep_maps["maps_daily_777"]["labels"][0] == "01.09" and oct_maps["maps_daily_777"]["labels"][0] == "01.10"
    assert sep_maps["maps_daily_777"]["series"][0]["data"][0] == 1 and oct_maps["maps_daily_777"]["series"][0]["data"][0] == 3
    sep_search, oct_search = charts("/search", "2026-09"), charts("/search", "2026-10")
    assert len(sep_search["search_daily"]["labels"]) == 30 and len(oct_search["search_daily"]["labels"]) == 31
    assert sep_search["search_daily"]["series"][0]["data"][0] == 100 and oct_search["search_daily"]["series"][0]["data"][0] == 130
    assert 'class="loading-bar"' in client.get("/maps").text and "loading.js" in client.get("/maps").text


@needs_db
def test_dev_page(client, monkeypatch):
    from analytics import dev
    from analytics.sources.weeek import WeeekClient
    from tests.test_dev import FakeWeeek, task

    sep = date(2026, 9, 1)
    data = {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
    assert "WEEEK не подключён" in client.get("/dev").text
    with db.connect(TEST_DATABASE_URL) as conn:
        dev.sync(conn, WeeekClient("t", session=FakeWeeek([task(1, 2, due="2020-01-01"), task(2, 4), task(3, 5)])),
                 "Разработка", "Олдос", date(2026, 11, 24), log=lambda _: None)
    monkeypatch.setenv("WEEEK_TOKEN", "t")
    text = client.get("/dev", params={"month": "2026-09"}).text
    assert "Сейчас на доске" in text and "Баги" in text and "просрочена" in text and "не построен" not in text
    sent = client.post("/dev/action", data={"site": "42", "action": "refresh"}, follow_redirects=False)
    assert sent.status_code == 303 and "msg=requested" in sent.headers["location"]
    assert "Обновление запрошено" in client.get(sent.headers["location"]).text


@needs_db
def test_smm_page(client, monkeypatch):
    from analytics import smm
    from analytics.config import load_settings
    from tests.test_smm import FakeNet, post, settings_with

    nov = date(2026, 11, 1)
    data = {("month", "total"): [(nov, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=nov, until=date(2026, 11, 30), today=date(2026, 12, 1), log=lambda _: None)
    for name in ("TELEGRAM_CHANNELS", "VK_GROUPS", "YOUTUBE_CHANNELS", "DZEN_CHANNELS"):
        monkeypatch.setenv(name, "")
    text = client.get("/smm").text
    assert "не подключено" in text and "TELEGRAM_CHANNELS" in text
    monkeypatch.setenv("VK_TOKEN", "x")
    monkeypatch.setenv("VK_GROUPS", "oldostextile")
    assert "подключено</span>" in client.get("/smm").text and "после первого сбора" in client.get("/smm").text
    monkeypatch.delenv("VK_TOKEN")
    monkeypatch.delenv("TELEGRAM_CHANNELS")
    with db.connect(TEST_DATABASE_URL) as conn:
        clients = {"telegram": lambda: FakeNet("telegram", 1000, [post("1", 3, 100, 5), post("2", 20, 300, 10)]),
                   "vk": lambda: FakeNet("vk", 500, [post("5", 22, 200, 8)], fail="ВКонтакте не принял ключ")}
        smm.sync(conn, settings_with(max_token="", youtube_api_key="", dzen_channels=()), date(2026, 11, 1),
                 date(2026, 11, 30), log=lambda _: None, clients=clients)
        assert load_settings().telegram_channels == ("oldostextile",)
    text = client.get("/smm", params={"month": "2026-11"}).text
    assert "Олдос telegram" in text and "Пост 2" in text and "ВКонтакте не принял ключ" in text
    sent = client.post("/smm/action", data={"site": "42", "action": "refresh"}, follow_redirects=False)
    assert sent.status_code == 303 and "msg=requested" in sent.headers["location"]
    assert "Обновление запрошено" in client.get(sent.headers["location"]).text


@needs_db
def test_sales_page_from_lead_exports(client, tmp_path, monkeypatch):
    """Ноябрь без готовых сводок: воронка из выгрузок лидов Б24 и заказов 1С, отгрузки месяца."""
    from datetime import datetime

    from analytics import crm_raw
    from analytics.sync import import_crm_folder
    from tests.test_crm import sheet_file

    monkeypatch.setattr(crm_raw, "MIN_MONTH_ORDERS", 1)
    nov = date(2026, 11, 1)
    data = {("month", "total"): [(nov, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}
    head = ["ID", "Стадия", "Название лида", "Дата создания", "Источник", "Рабочий телефон"]
    sheet_file(tmp_path / "orders.xlsx", [["Дата", "Клиент", "Номер", "Сумма", "Текущее состояние", "Сумма отгрузки",
                                           "Телефон"],
                                          ["05.11.2026", "ООО Новый", "N-1", 5000, "Закрыт", 5000, "+7 900 111-11-11"],
                                          ["10.10.2026", "ООО Другой", "O-1", 0, "", 700, ""]])
    sheet_file(tmp_path / "leads.xlsx", [head, [101, "Заявки с сайта", "Заявка", datetime(2026, 11, 4), "Веб-сайт",
                                                "+7 900 111-11-11"],
                                         [201, "Не обработан", "Входящий звонок", datetime(2026, 11, 6), "Звонок",
                                          "+7 900 555-55-55"]], title="Лиды")
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign",
                     since=nov, until=date(2026, 11, 30), today=date(2026, 12, 1), log=lambda _: None)
        import_crm_folder(conn, tmp_path, log=lambda _: None)
    text = client.get("/sales", params={"month": "2026-11"}).text
    assert "собрана дашбордом из выгрузок лидов" in text and "Отгрузки 1С за ноябрь" in text
    assert "По заказам прошлых месяцев" in text and "5\xa0700" in text and "не построен" not in text


@needs_db
def test_possible_mailing_counts_in_email_effect(client, tmp_path):
    """Покупка товара из «Возможной рассылки» входит в итог рассылки и показана отдельно."""
    from analytics.config import load_settings
    from analytics.dashboard import pages
    from analytics.sync import import_crm_folder
    from tests.test_crm import sheet_file

    nov = date(2026, 11, 1)
    sheet_file(tmp_path / "orders.xlsx", [
        ["Дата", "Клиент", "Номер", "Сумма", "Номенклатура, артикул", "Рассылка", "Возможная рассылка (проверить цвет)",
         "Электронная почта"],
        ["03.11.2026", "ООО Ноль", "N-0", 50, "Лён белый", "Рассылка 03.11 Лён", "", "z@x.ru"],
        ["05.11.2026", "ООО А", "N-1", 100, "Лён белый", "", "", "a@x.ru"],
        ["06.11.2026", "ООО Б", "N-2", 200, "Лён серый", "", "Рассылка 03.11 Лён", "b@x.ru"]])
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(nov, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=nov, until=date(2026, 11, 30), today=date(2026, 12, 1),
                     log=lambda _: None)
        logs = []
        import_crm_folder(conn, tmp_path, log=logs.append)
        assert any("из них по «Возможной рассылке» (цвет не сверен): 1" in x for x in logs)
        f = pages.resolve_filters(conn, load_settings(), 42, "2026-11", None, date(2026, 12, 2))
        items = pages.email_data(conn, load_settings(), f)["items"]
    (row,) = items["rows"]
    assert (row["items"], row["possible_items"]) == (2, 1)
    assert (row["bought"]["orders"], row["bought"]["amount"]) == (3, 350.0)  # N-0, N-1 (лён белый) и N-2 (возможная)
    assert (row["possible"]["orders"], row["possible"]["amount"]) == (1, 200.0) and items["possible"]["orders"] == 1
    page = client.get("/email", params={"month": "2026-11"}).text
    assert "по «возможной»: 1" in page and "из них «возможных» 1" in page


@needs_db
def test_upload_page(client, tmp_path, monkeypatch):
    """Файлы с формы — в папку imports и сразу в разбор; итог по каждому файлу и чек-лист месяца."""
    import io

    import openpyxl

    monkeypatch.setenv("IMPORTS_DIR", str(tmp_path / "imports"))
    monkeypatch.setenv("REPORTS_DIR", str(tmp_path / "reports"))
    assert "Загрузить и разобрать" in client.get("/upload").text  # и в пустую базу
    nov = date(2026, 11, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(nov, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=nov, until=date(2026, 11, 30), today=date(2026, 12, 1),
                     log=lambda _: None)
    wb = openpyxl.Workbook()
    wb.active.append(["Дата", "Клиент", "Номер", "Сумма", "Сумма отгрузки", "Номенклатура", "Рассылка"])
    wb.active.append(["05.11.2026", "ООО Новый", "N-1", 5000, 5000, "Лён", "Рассылка 03.11 Лён"])
    buf = io.BytesIO()
    wb.save(buf)
    sent = client.post("/upload", data={"site": "42", "month": "2026-11", "target": "crm"},
                       files=[("files", ("Заказы ноября.xlsx", buf.getvalue(), "application/octet-stream")),
                              ("files", ("заметки.txt", b"x", "text/plain"))], follow_redirects=False)
    assert sent.status_code == 303 and "run=" in sent.headers["location"]
    assert (tmp_path / "imports" / "Заказы ноября.xlsx").exists()
    page = client.get(sent.headers["location"]).text
    assert "Что нашлось в файлах" in page and "заказы 1С — 1 заказов" in page
    assert "заметки.txt" in page and "нужен файл Excel" in page
    assert "Чек-лист: Ноябрь 2026" in page and "1 заказов на 5\xa0000 ₽" in page and "1 рассылок, 1 позиций" in page
    assert client.post("/upload", data={"site": "42"}, follow_redirects=False).headers["location"].endswith("msg=empty")
    blocked = client.post("/upload", headers={"origin": "https://evil.example"}, data={"site": "42"})
    assert blocked.status_code == 403


@needs_db
def test_lagged_mailing_marks_find_the_letter(client, tmp_path):
    """Отметка «— Заказ через N дней после рассылки»: рассылка октябрьская, письмо UniSender находится по её дате,
    ноябрьская покупка видна в октябре и строкой «покупки по рассылкам прошлого месяца» в ноябре."""
    from analytics import privacy
    from analytics.config import load_settings
    from analytics.dashboard import pages
    from analytics.sources.unisender import (
        Contact,
        Delivery,
        parse_campaign,
        parse_stats,
    )
    from analytics.sync import import_crm_folder
    from tests.test_crm import sheet_file

    oct_, nov = date(2026, 10, 1), date(2026, 11, 1)
    sheet_file(tmp_path / "orders.xlsx", [
        ["Дата", "Клиент", "Номер", "Сумма", "Номенклатура, артикул", "Рассылка", "Электронная почта"],
        ["03.11.2026", "ООО А", "N-1", 1000, "Бифлекс черный", "Бифлекс НИГРИТА — Заказ через 11 дней после рассылки", "a@x.ru"],
        ["05.11.2026", "ООО Б", "N-2", 2000, "Бифлекс синий", "Бифлекс НИГРИТА — Заказ через 13 дней после рассылки", "b@x.ru"]])
    h = privacy.email_hash
    with db.connect(TEST_DATABASE_URL) as conn:
        data = {("month", "total"): [(m, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {}) for m in (oct_, nov)]}
        sync_metrika(conn, FakeMetrikaClient([], data), 42, frozenset(), "lastsign", since=oct_,
                     until=date(2026, 11, 30), today=date(2026, 12, 1), log=lambda _: None)
        import_crm_folder(conn, tmp_path, log=lambda _: None)
        campaigns = [parse_campaign({"id": 301, "start_time": "2026-10-23 10:00:00", "list_id": 1,
                                     "subject": "Бифлекс НИГРИТА — новые цвета"}),
                     parse_campaign({"id": 302, "start_time": "2026-11-03 10:00:00", "list_id": 1, "subject": "Другое"})]
        db.save_unisender(conn, {1: "Оптовики"}, campaigns, [parse_stats(c.campaign_id, {}) for c in campaigns])
        db.replace_email_base(conn, [Contact(h(e), None, "active", (1,)) for e in ("a@x.ru", "b@x.ru", "c@x.ru")])
        db.save_recipients(conn, 301, [Delivery(h("a@x.ru"), "ok_read", 2), Delivery(h("c@x.ru"), "ok_delivered", 1)], [])
        f_oct = pages.resolve_filters(conn, load_settings(), 42, "2026-10", None, date(2026, 12, 2))
        f_nov = pages.resolve_filters(conn, load_settings(), 42, "2026-11", None, date(2026, 12, 2))
        oct_items = pages.email_data(conn, load_settings(), f_oct)["items"]
        nov_data = pages.email_data(conn, load_settings(), f_nov)
    (row,) = oct_items["rows"]
    assert (row["mailing"], row["day"]) == ("Бифлекс НИГРИТА", date(2026, 10, 23))
    assert [c["campaign_id"] for c in row["campaigns"]] == [301]
    assert (row["bought"]["orders"], row["received"]["orders"], row["opened_buyers"]["orders"]) == (2, 1, 1)
    assert nov_data["items"] is None or not nov_data["items"]["rows"]  # ноябрьских рассылок нет
    carry = nov_data["items_carry"]
    assert (carry["orders"], carry["amount"], carry["received"]) == (2, 3000.0, 1)
    page = client.get("/email", params={"month": "2026-11"}).text
    assert "по рассылкам прошлого месяца" in page and "«Бифлекс НИГРИТА» 23.10" in page


@needs_db
def test_smm_dzen_card_metrika_and_manual_followers(client, monkeypatch):
    from analytics import smm
    from tests.test_smm import FakeMetrika, FakeNet, settings_with

    nov = date(2026, 11, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(nov, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=nov, until=date(2026, 11, 30), today=date(2026, 12, 1),
                     log=lambda _: None)
        s = settings_with(telegram_channels=(), max_token="", vk_token="", youtube_api_key="", dzen_metrika_counter=1)
        smm.sync(conn, s, nov, date(2026, 12, 2), log=lambda _: None,
                 clients={"dzen": lambda: FakeNet("dzen", None, []), "dzen_metrika": lambda: FakeMetrika()})
    text = client.get("/smm", params={"month": "2026-11"}).text
    assert "Метрика канала за месяц" in text and "Как выбрать ткань" in text and "Подписчиков сейчас" in text
    sent = client.post("/smm/action", data={"site": "42", "action": "followers", "network": "dzen",
                                            "account": "oldos_textile", "followers": "1 250"}, follow_redirects=False)
    assert "msg=followers" in sent.headers["location"]
    with db.connect(TEST_DATABASE_URL) as conn:
        assert conn.execute("SELECT followers FROM smm_accounts WHERE network = 'dzen'").fetchone() == (1250,)
    bad = client.post("/smm/action", data={"site": "42", "action": "followers", "network": "dzen",
                                           "account": "oldos_textile", "followers": "много"}, follow_redirects=False)
    assert "msg=bad_followers" in bad.headers["location"]


@needs_db
def test_overview_skips_heavy_mailing_purchases(client, monkeypatch):
    """Обзору и рекомендациям не нужен расчёт «рассылка → покупка»: тяжёлые запросы не выполняются."""
    from analytics.dashboard import queries as q

    sep = date(2026, 9, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2),
                     log=lambda _: None)
        conn.execute("INSERT INTO mailing_items (mailing, mailing_date, item, item_norm) VALUES "
                     "('Лён', '2026-09-03', 'Лён', 'лён')")

    calls = []
    real = q.mail_item_orders
    monkeypatch.setattr(q, "mail_item_orders", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert client.get("/").status_code == 200 and client.get("/recs").status_code == 200
    assert calls == []
    client.get("/email", params={"month": "2026-09"})
    assert calls  # на странице E-mail расчёт есть


@needs_db
def test_report_computes_email_once(client, monkeypatch):
    """Отчёт за месяц берёт E-mail для «Главного», рекомендаций и раздела E-mail из одного расчёта."""
    from analytics.dashboard import queries as q

    sep = date(2026, 9, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2),
                     log=lambda _: None)
    calls = []
    real = q.email_campaigns
    monkeypatch.setattr(q, "email_campaigns", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert client.get("/report", params={"month": "2026-09"}).status_code == 200
    assert len(calls) == 2  # один расчёт E-mail: месяц и прошлый месяц
    client.get("/email", params={"month": "2026-09"})
    assert len(calls) == 4  # новый запрос — новый расчёт


@needs_db
def test_monthly_report_file(client, tmp_path, monkeypatch):
    aug, sep = date(2026, 8, 1), date(2026, 9, 1)
    data = {("month", "total"): [(aug, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {1: (10, 9)}),
                                 (sep, [], [1300, 900, 3000, 18.0, 2.6, 160.0], {1: (15, 14)})]}
    goals = [{"id": 1, "name": "Отправил контактные данные", "type": "contact_data_sent"}]
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient(goals, data), 42, frozenset({1}), "lastsign",
                     since=aug, until=date(2026, 9, 30), today=date(2026, 10, 2), log=lambda _: None)
    page = client.get("/report", params={"month": "2026-09"}).text
    assert "Показатели" in page and "Рекомендации" in page and "1\xa0300" in page

    from analytics.cli import make_reports
    from analytics.config import load_settings

    monkeypatch.setenv("REPORTS_DIR", str(tmp_path))
    saved = make_reports(load_settings(), sep, date(2026, 10, 6))
    assert [p.name for p in saved] == ["2026-09 example.ru.html"]
    html = saved[0].read_text(encoding="utf-8")
    assert "Отчёт за сентябрь 2026 — example.ru" in html and "<style>" in html and "1\xa0300" in html
    with db.connect(TEST_DATABASE_URL) as conn:
        assert conn.execute("SELECT status FROM sync_runs WHERE source = 'report'").fetchone() == ("ok",)
    assert make_reports(load_settings(), date(2026, 3, 1), date(2026, 10, 6)) == []  # за март данных нет


@needs_db
def test_email_month_without_orders(client):
    """Рассылки сентября с отчётами по адресам, а заказы 1С — только за октябрь: страница не падает, а говорит,
    что заказов за месяц нет; рассылка без заказов за её 14 дней не считается «без заказов»."""
    from analytics import privacy
    from analytics.sources.unisender import Delivery, parse_campaign, parse_stats

    sep = date(2026, 9, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2),
                     log=lambda _: None)
        early = parse_campaign({"id": 1, "start_time": "2026-09-05 10:00:00", "list_id": 1, "subject": "Флис"})
        late = parse_campaign({"id": 2, "start_time": "2026-09-25 10:00:00", "list_id": 1, "subject": "Мембраны"})
        db.save_unisender(conn, {1: "Оптовики"}, [early, late],
                          [parse_stats(1, {"sent": 10, "delivered": 10}), parse_stats(2, {"sent": 10, "delivered": 10})])
        h = privacy.email_hash("buyer@example.ru")
        for cid in (1, 2):
            db.save_recipients(conn, cid, [Delivery(h, "ok_read", 2), Delivery(privacy.email_hash("x@y.ru"), "ok_delivered", 1)],
                               [])
        conn.execute("INSERT INTO orders_1c (order_no, order_date, amount, status, email_hashes) VALUES"
                     " ('А-1', '2026-10-02', 1000, 'Закрыт', %s), ('А-2', '2026-10-30', 10, 'Закрыт', '{}')", ([h],))
    resp = client.get("/email?site=42&month=2026-09")
    assert resp.status_code == 200, resp.text[-2000:]
    assert "Заказов за сентябрь" in resp.text
    from analytics.config import load_settings
    from analytics.dashboard import pages
    with db.connect(TEST_DATABASE_URL) as conn:
        f = pages.resolve_filters(conn, load_settings(), 42, "2026-09", None, date(2026, 11, 19))
        mail = pages.email_data(conn, load_settings(), f)["mail"]
    rows = {r["campaign_id"]: r for r in mail["campaigns"]}
    # у рассылки 05.09 все 14 дней — до начала выгрузки заказов (с 01.10): её заказы неизвестны, а не нулевые;
    # у рассылки 25.09 известна только часть окна — в сравнение открывших и не открывших она не входит
    assert rows[1]["coverage"] == "none" and rows[2]["coverage"] == "partial"
    assert rows[2]["opened_ordered"] == 1 and mail["lift"] is None
    assert "нет выгрузки заказов" in resp.text


def test_guard_keeps_the_rest_of_the_page():
    from analytics.dashboard import guard
    from analytics.dashboard.app import templates

    problems = guard.start()
    html = templates.env.from_string('до {% guard "Таблица X" %}{{ 1 / 0 }}{% endguard %} после').render()
    assert html.startswith("до ") and html.endswith(" после")
    assert "Таблица X</strong> — не построен: ZeroDivisionError" in html
    assert guard.safe("Блок Y", lambda: 1 / 0, default=[]) == []
    assert [p.title for p in problems] == ["Таблица X", "Блок Y"]


@needs_db
def test_broken_section_does_not_break_other_pages(client, monkeypatch):
    """E-mail сломался: обзор и рекомендации строятся без него и пишут, что не построено; сам раздел показывает
    причину вместо «Internal Server Error», меню остаётся."""
    from analytics.dashboard import pages

    sep = date(2026, 9, 1)
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(sep, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=sep, until=date(2026, 9, 30), today=date(2026, 10, 2),
                     log=lambda _: None)

    def broken(*args, **kwargs):
        raise RuntimeError("сломалось")

    monkeypatch.setattr(pages, "email_data", broken)
    for path in ("/", "/recs", "/report"):
        page = client.get(path, params={"month": "2026-09"})
        assert page.status_code == 200, path
        assert "«E-mail» — RuntimeError: сломалось" in page.text, path
    email = client.get("/email", params={"month": "2026-09"})
    assert email.status_code == 200 and "Раздел не построен: RuntimeError: сломалось" in email.text
    assert "<h1>E-mail</h1>" in email.text
    assert 'href="/traffic' in email.text  # меню на месте


def mailing_positions_file(path):
    """Как «Заказы_по_позициям_рассылок»: листы «Совпадения», «Общий список», «Позиции рассылок»."""
    import openpyxl

    lotus, salmi = "МЕМБРАННАЯ ТКАНЬ ЛОТУС ВО ТПУ 3К/3К, 145г/м2 1,45м", "КУРТОЧНАЯ ТКАНЬ САЛМИ 22YSD"
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Совпадения"
    ws.append(["Заказ 1С", "Номенклатура 1С", "Цвет", "Количество для рассылки", "Цена из рассылки", "Сумма позиции, ₽",
               "Телефон", "Электронная почта", "Дата заказа", "Дата рассылки", "Когда оформлен заказ", "Рассылка",
               "Клиент / контрагент", "Источник количества"])
    rows = [
        ("АТЦБ-1", lotus, "черный", 246, 205, 50430, "17-344-51-40", "A@x.ru", "09.11.2026", "21.10.2026", "Мембранная ткань ЛОТУС", "Анна ИП"),
        ("АТЦБ-1", lotus, "серый", 1, 205, 205, "17-344-51-40", "A@x.ru", "09.11.2026", "21.10.2026", "Мембранная ткань ЛОТУС", "Анна ИП"),
        ("АТЦБ-2", lotus, "черный", 1, 205, 205, "Нет в исходном файле", "other@y.ru", "10.11.2026", "21.10.2026", "Мембранная ткань ЛОТУС", "Борис"),
        ("АТЦБ-3", lotus, "серый", 5, 205, 1000, "Нет в исходном файле", "d@x.ru", "25.10.2026", "21.10.2026", "Мембранная ткань ЛОТУС", "Дина ИП"),
        ("АТЦБ-4", salmi, "чёрный", 100, 122, 12200, "Нет в исходном файле", "a@x.ru", "12.11.2026", "29.10.2026", "Новые цвета САЛМИ", "Анна ИП"),
        ("АТЦБ-5", "КАТАФОТ 50мм прямоугольник", "жёлтый", 200, 26, 5200, "Представление=8(495)544 51-97",
         "Нет в исходном файле", "13.11.2026", "13.10.2026", "Акция на световозвращающие материалы", "Игнаткина ИП"),
        ("АТЦБ-7", lotus, "черный", 1, 205, 205, "", "a@x.ru", "05.12.2026", "21.10.2026", "Мембранная ткань ЛОТУС", "Анна ИП"),
    ]
    for no, item, color, qty, price, amount, phone, email, day, sent, mailing, client in rows:
        ws.append([no, item, color, qty, price, amount, phone, email, day, sent, "Заказ через N дней после рассылки",
                   mailing, client, "Продано"])
    ws = wb.create_sheet("Общий список")
    ws.append(["Заказ 1С", "Дата заказа", "Номенклатура 1С", "Цвет", "Сумма позиции, ₽", "Клиент / контрагент", "Электронная почта"])
    for no, day, item, color, amount, client, email in [
        ("АТЦБ-1", "09.11.2026", lotus, "черный", 50430, "Анна ИП", "a@x.ru"),
        ("АТЦБ-1", "09.11.2026", lotus, "серый", 205, "Анна ИП", "a@x.ru"),
        ("АТЦБ-1", "09.11.2026", "ФЛИС 280", "синий", 3000, "Анна ИП", "a@x.ru"),
        ("АТЦБ-6", "25.10.2026", "ФЛИС 280", "синий", 700, "Вера", "b@x.ru"),
    ]:
        ws.append([no, day, item, color, amount, client, email])
    ws = wb.create_sheet("Позиции рассылок")
    ws.append(["Рассылка", "Дата рассылки", "Номенклатура 1С", "Цвет", "Цена"])
    for mailing, sent, item in [("Мембранная ткань ЛОТУС", "21.10.2026", lotus),
                                ("Мембранная ткань ЛОТУС", "21.10.2026", "МЕМБРАНА ЛОТУС 2К"),
                                ("Новые цвета САЛМИ", "29.10.2026", salmi),
                                ("Акция на световозвращающие материалы", "13.10.2026", "КАТАФОТ 50мм прямоугольник")]:
        ws.append([mailing, sent, item, "", 205])
    wb.save(path)


@needs_db
def test_mailing_items_pivot(client, tmp_path):
    """Позиции рассылок × позиции заказов × отчёт о доставке: кто купил товар из рассылки, получил ли он письмо."""
    from analytics import privacy
    from analytics.config import load_settings
    from analytics.dashboard import pages
    from analytics.sources.unisender import (
        Contact,
        Delivery,
        parse_campaign,
        parse_stats,
    )
    from analytics.sync import import_crm_folder

    oct_ = date(2026, 10, 1)
    mailing_positions_file(tmp_path / "Заказы_по_позициям_рассылок.xlsx")
    h = privacy.email_hash
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(oct_, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=oct_, until=date(2026, 10, 31), today=date(2026, 11, 2),
                     log=lambda _: None)
        logs = []
        import_crm_folder(conn, tmp_path, log=logs.append)
        text = "\n".join(logs)
        assert "лист «Совпадения»: заказы" in text and "лист «Позиции рассылок»: позиции рассылок — 4 позиций в 3 рассылках" in text
        assert "номенклатура ← «Номенклатура 1С»" in text and "рассылка ← «Рассылка»" in text
        # у АТЦБ-1 позиции — с листа, где их больше (3 строки «Общего списка», а не 2 «Совпадений»)
        assert conn.execute("SELECT count(*) FROM order_lines WHERE order_no = 'АТЦБ-1'").fetchone()[0] == 3
        campaigns = [parse_campaign({"id": 201, "start_time": "2026-10-21 10:00:00", "list_id": 1, "subject": "Мембрана ЛОТУС — в наличии"}),
                     parse_campaign({"id": 202, "start_time": "2026-10-29 10:00:00", "list_id": 1, "subject": "САЛМИ: новые цвета"}),
                     parse_campaign({"id": 203, "start_time": "2026-10-21 12:00:00", "list_id": 2, "subject": "Тест ЛОТУС"})]
        db.save_unisender(conn, {1: "Оптовики", 2: "Сотрудники"}, campaigns, [parse_stats(c.campaign_id, {}) for c in campaigns])
        base = ["a@x.ru", "b@x.ru", "c@x.ru", "d@x.ru"] + [f"e{i}@x.ru" for i in range(20)]
        db.replace_email_base(conn, [Contact(h(e), None, "active", (1,)) for e in base])
        db.save_recipients(conn, 201, [Delivery(h("a@x.ru"), "ok_read", 2), Delivery(h("b@x.ru"), "ok_delivered", 1),
                                       Delivery(h("c@x.ru"), "ok_link_visited", 3)], [])
        db.save_recipients(conn, 202, [Delivery(h("a@x.ru"), "ok_delivered", 1), Delivery(h("d@x.ru"), "ok_delivered", 1)], [])
        db.save_recipients(conn, 203, [Delivery(h("d@x.ru"), "ok_read", 2)], [])  # список сотрудников — не в счёт
        # АТЦБ-6 — новый клиент со звонка (раздел «Продажи»): в общей таблице заказов — отдельно, не от рассылок
        conn.execute("INSERT INTO crm_call_orders (month, order_no, category, order_date, amount) VALUES"
                     " ('2026-10-01', 'АТЦБ-6', 'new', '2026-10-25', 700)")
        f = pages.resolve_filters(conn, load_settings(), 42, "2026-10", None, date(2026, 11, 19))
        data = pages.email_data(conn, load_settings(), f)
        items = data["items"]
    classes = {c["key"]: c["orders"] for c in data["mail"]["classes"]}
    assert classes["new_lead"] == 1 and classes["no_mail"] == 1 and data["mail"]["mail_orders"] == 0
    rows = {r["mailing"]: r for r in items["rows"]}
    lotus, salmi, promo = rows["Мембранная ткань ЛОТУС"], rows["Новые цвета САЛМИ"], rows["Акция на световозвращающие материалы"]
    assert [c["campaign_id"] for c in lotus["campaigns"]] == [201] and lotus["items"] == 2
    # купили ЛОТУС за 35 дней: АТЦБ-1 (получила и открыла письмо), АТЦБ-3 (в базе, письма не было), АТЦБ-2 (не из базы);
    # АТЦБ-7 — через 45 дней, не в счёт; ФЛИС из АТЦБ-1 — не товар рассылки
    assert (lotus["bought"]["orders"], lotus["bought"]["amount"]) == (3, 51840.0)
    assert (lotus["received"]["orders"], lotus["received"]["amount"], lotus["opened_buyers"]["orders"]) == (1, 50635.0, 1)
    assert (lotus["rest_base"]["orders"], lotus["outside"]["orders"]) == (1, 1)
    assert (lotus["delivered"], lotus["opened"]) == (3, 2)
    assert round(lotus["rate_r"], 1) == 33.3 and round(lotus["rate_n"], 2) == 4.76 and round(lotus["uplift"], 2) == 0.86
    assert (salmi["received"]["orders"], salmi["opened_buyers"]["orders"], salmi["received_14"]["orders"]) == (1, 0, 1)
    assert not promo["campaigns"] and promo["bought"]["orders"] == 1 and promo["rate_r"] is None
    page = client.get("/email", params={"month": "2026-10"}).text
    assert "не построен" not in page and "Не всё удалось построить" not in page
    assert "Рассылки октябрь 2026 и покупки товаров из них" in page and "письмо в UniSender не найдено" in page
    assert "51 840 ₽" in page.replace("\xa0", " ")
    assert "Товары из рассылок купили в 5" in page.replace("\xa0", " ")
    assert "Новые клиенты из лидов с сайта и звонков" in page and "Не связаны с рассылками" in page


@needs_db
def test_recipient_lists(client, tmp_path, monkeypatch):
    """EMAIL_LISTS=on: кто из сотрудников открыл письма (имена из файла сотрудников), кто из базы открывает, а кто нет."""
    import openpyxl

    from analytics import privacy
    from analytics.config import load_settings
    from analytics.sources.unisender import Delivery, parse_campaign, parse_stats
    from analytics.sync import import_crm_folder

    monkeypatch.setenv("EMAIL_LISTS", "on")
    oct_ = date(2026, 10, 1)
    h = privacy.email_hash
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "users (6)"
    ws.append(["Сотрудник", "E-Mail", "Мобильный телефон"])
    for row in (["Иванов Иван", "ivanov@oldos.ru", "+7 900 000-00-01"], ["Петрова Анна", "petrova@oldos.ru", ""],
                ["Сидоров Олег", "sidorov@oldos.ru", ""], ["Новиков Пётр", "novikov@oldos.ru", ""]):
        ws.append(row)
    wb.save(tmp_path / "пользователи битрикс.xlsx")
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient([], {("month", "total"): [(oct_, [], [1000, 800, 2500, 20.0, 2.5, 150.0], {})]}),
                     42, frozenset(), "lastsign", since=oct_, until=date(2026, 10, 31), today=date(2026, 11, 2),
                     log=lambda _: None)
        logs = []
        import_crm_folder(conn, tmp_path, log=logs.append, keep_contacts=True)
        assert any("сотрудники — 4; имена и адреса сохранены" in x for x in logs)
        campaigns = [parse_campaign({"id": 301, "start_time": "2026-10-05 10:00:00", "list_id": 2, "subject": "Новинки для отдела продаж"}),
                     parse_campaign({"id": 302, "start_time": "2026-10-06 10:00:00", "list_id": 1, "subject": "Мембраны"})]
        db.save_unisender(conn, {1: "Оптовики", 2: "Сотрудники"}, campaigns, [parse_stats(c.campaign_id, {}) for c in campaigns])
        db.save_recipients(conn, 301, [Delivery(h("ivanov@oldos.ru"), "ok_link_visited", 3),
                                       Delivery(h("petrova@oldos.ru"), "ok_delivered", 1),
                                       Delivery(h("sidorov@oldos.ru"), "ok_read", 2)], [])
        clients = [Delivery(h("buyer@x.ru"), "ok_read", 2, "buyer@x.ru"), Delivery(h("sleep@x.ru"), "ok_delivered", 1, "sleep@x.ru"),
                   Delivery(h("ivanov@oldos.ru"), "ok_read", 2, "ivanov@oldos.ru")]  # сотрудник в базе — не клиент
        db.save_recipients(conn, 302, clients, [])
        db.save_email_contacts(conn, [(d.email_hash, d.email) for d in clients])
        conn.execute("INSERT INTO orders_1c (order_no, order_date, amount, status, email_hashes) VALUES"
                     " ('А-1', '2026-10-10', 5000, 'Закрыт', %s)", ([h("buyer@x.ru")],))
        # клиенты, которых нет в базе рассылок: один с почтой и двумя заказами, другой только с телефоном
        conn.execute("INSERT INTO orders_1c (order_no, order_date, amount, status, client_hash, email_hashes, phone_hashes,"
                     " client_name, emails, phones) VALUES"
                     " ('Б-1', '2026-10-12', 1000, 'Закрыт', 'c-new', %s, '{}', 'ООО Новый', '{new@client.ru}', '{}'),"
                     " ('Б-2', '2026-10-20', 2000, 'Закрыт', 'c-new', %s, '{}', 'ООО Новый', '{new@client.ru}', '{}'),"
                     " ('Б-3', '2026-10-21', 700, 'Закрыт', NULL, '{}', %s, 'Физическое лицо', '{}', '{9174706444}')",
                     ([h("new@client.ru")], [h("new@client.ru")], [privacy.phone_hash("9174706444")]))
        assert load_settings().email_lists
    page = " ".join(client.get("/email", params={"month": "2026-10"}).text.split())
    assert "не построен" not in page and "Не всё удалось построить" not in page
    assert "Открывали хотя бы одно — <strong>2</strong> из 3" in page  # сотрудники: Иванов и Сидоров
    assert "Петрова Анна" in page and "Иванов Иван · перешёл по ссылке" in page
    assert "Есть в файле сотрудников, но письма не приходили — 1" in page and "Новиков Пётр" in page
    assert "buyer@x.ru" in page and "sleep@x.ru" in page and '<details class="list">' in page
    # база без сотрудников: получили buyer и sleep, открыл только buyer
    assert "получили 2 адресов (без сотрудников). Открывали хотя бы одно — <strong>1</strong>" in page
    assert "Клиенты, которых не нашли в базе рассылок — 2: с почтой в 1С — 1, без почты в 1С — 1" in page
    assert "ООО Новый" in page and "new@client.ru" in page and "+7 917 470-64-44" in page
    outside = client.get("/email/contacts.csv", params={"month": "2026-10", "kind": "outside"}).text
    assert outside.splitlines()[1:] == ["new@client.ru;ООО Новый;;2;3000;20.10.2026",
                                        ";Физическое лицо;+79174706444;1;700;21.10.2026"]
    csv_text = client.get("/email/contacts.csv", params={"month": "2026-10", "kind": "active"}).text
    assert "buyer@x.ru;1;1;0;06.10.2026;06.10.2026;1;5000;10.10.2026" in csv_text and "ivanov" not in csv_text
    monkeypatch.setenv("EMAIL_LISTS", "")
    page = client.get("/email", params={"month": "2026-10"}).text
    assert "Списки с адресами и именами выключены" in page and "buyer@x.ru" not in page and "Петрова" not in page
    assert "выключены" in client.get("/email/contacts.csv", params={"month": "2026-10", "kind": "active"}).text


def test_staff_file_is_recognised(tmp_path):
    import openpyxl

    from analytics import privacy
    from analytics.sources.crm_files import parse_file

    wb = openpyxl.Workbook()
    wb.active.title = "users (6)"
    wb.active.append(["Сотрудник", "E-Mail", "Мобильный телефон"])
    wb.active.append(["Иванов Иван", "Ivanov@Oldos.ru", "+7 900 000-00-01"])
    wb.save(tmp_path / "u.xlsx")
    f = parse_file(tmp_path / "u.xlsx")
    assert f.kind == "staff" and f.staff[0].name == "Иванов Иван"
    assert f.staff[0].email_hash == privacy.email_hash("ivanov@oldos.ru") and f.staff[0].phone_hash


@needs_db
def test_slow_query_and_busy_schema_do_not_hang():
    """Долгий запрос страницы прерывается и становится пометкой блока; занятая сборщиком схема не держит запуск."""
    import psycopg

    from analytics.dashboard import guard

    problems = guard.start()
    with db.connect(TEST_DATABASE_URL, statement_timeout_ms=100) as conn:
        assert guard.safe("Тяжёлый блок", lambda: conn.execute("SELECT pg_sleep(1)").fetchone(), default="—") == "—"
        assert conn.execute("SELECT 1").fetchone() == (1,)  # соединение после прерванного запроса работает
    assert problems and "дольше минуты" in problems[0].error
    with db.connect(TEST_DATABASE_URL) as holder, db.connect(TEST_DATABASE_URL) as conn, holder.transaction():
        holder.execute("SELECT pg_advisory_xact_lock(4207731)")  # сборщик обновляет схему
        with pytest.raises(psycopg.errors.LockNotAvailable):
            db.apply_schema(conn, lock_timeout="200ms")
