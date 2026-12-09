"""«Преза для совещания»: цифры для слайдов и файл PowerPoint (данные синтетические)."""

import io
import os
from datetime import UTC, date, datetime

import pytest
from pptx import Presentation

from analytics import db, presentation
from analytics.presentation import DeckData, Kpi, build_deck, versus
from analytics.sync import sync_metrika
from tests.fakes import FakeMetrikaClient, dim

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")
NOV, OCT, NOV_25 = date(2026, 11, 1), date(2026, 10, 1), date(2025, 11, 1)


def titles(body: bytes) -> list[str]:
    deck = Presentation(io.BytesIO(body))
    return [s.shapes.title.text_frame.text for s in deck.slides]


def all_text(body: bytes) -> str:
    deck = Presentation(io.BytesIO(body))
    out = []
    for s in deck.slides:
        for sh in s.shapes:
            if sh.has_text_frame:
                out.append(sh.text_frame.text)
            elif sh.has_table:
                out += [c.text_frame.text for row in sh.table.rows for c in row.cells]
    return "\n".join(out)


def charts(body: bytes) -> int:
    deck = Presentation(io.BytesIO(body))
    return sum(1 for s in deck.slides for sh in s.shapes if sh.has_chart)


def test_kpi_change_is_direction_aware():
    visits = Kpi("visits", "Визиты", "", "up", 120, 100, 150)
    assert visits.change(visits.prev) == 20 and visits.better(visits.prev) is True
    assert visits.better(visits.yoy) is False
    conv = Kpi("conversion", "Конверсия", "%", "up", 2.5, 2.0, None)
    assert conv.change(conv.prev) == 0.5  # доли — в процентных пунктах
    assert conv.better(conv.yoy) is None  # не с чем сравнить
    days = Kpi("dev_lead_days", "Срок", "", "down", 8, 10, None)
    assert days.better(days.prev) is True  # срок сократился — это плюс
    assert Kpi("x", "", "", "up", 5, 0, None).change(0) is None  # с нуля процентов не бывает


def test_versus_shows_only_growth_as_a_plus():
    assert versus("", 120, 100, OCT) == ("▲\xa020,0% к октябрю", True)
    # снижение — без стрелки и оценки, только цифра прошлого месяца
    assert versus("", 80, 100, OCT) == ("в октябре: 100", False)
    assert versus("", 100, 100, OCT) == ("на уровне октября", False)
    assert versus("₽", 5_000_000, None, OCT) == ("", False)


def deck_data(**kw) -> DeckData:
    base = dict(  # noqa: C408 — поля DeckData по именам
        site="example.ru", month=NOV, prev=OCT, year_ago=NOV_25, partial_until=None,
        generated=datetime(2026, 12, 9, 10, 0, tzinfo=UTC),
        kpis=[Kpi("visits", "Визиты на сайт", "", "up", 13000, 11000, 9000),
              Kpi("leads", "Визиты с заявкой", "", "up", 300, 320, 200, "Метрика", "«Трафик» → «Визиты с заявкой»"),
              Kpi("conversion", "Конверсия в заявку", "%", "up", 2.3, 2.9, 2.5),
              Kpi("revenue", "Выручка по заказам 1С", "₽", "up", 46_700_000, 37_900_000, None)],
        trends={"visits": [(date(2026, m, 1), 9000 + m * 300) for m in range(1, 12)],
                "leads": [(date(2026, m, 1), 200 + m) for m in range(1, 12)]},
        sources=[{"name": "Переходы из поисковых систем", "cur": 8000, "prev": 6000},
                 {"name": "Прямые заходы", "cur": 2000, "prev": 2100}],
        sales=None, email=None, social=None,
        pluses=[("Главное", "Визиты: 13 000, +18% к октябрю."), ("E-mail", "Открываемость +3 п.п.")],
    )
    return DeckData(**{**base, **kw})


def test_deck_slides_charts_and_year_comparison():
    body = build_deck(deck_data())
    t = titles(body)
    assert t[0] == "Ноябрь 2026"
    assert "Что выросло в ноябре" in t and "Плюсы месяца" in t
    assert t[-2] == "Ноябрь 2026 и ноябрь 2025"  # отдельный слайд: тот же месяц прошлого года
    assert t[-1] == "Откуда цифры"  # справка: источник каждой цифры и где она в дашборде
    assert charts(body) >= 4  # визиты и заявки по месяцам, источники, изменение к прошлому году
    text = all_text(body)
    assert "Открываемость +3 п.п." in text
    # выросшее — со стрелкой к прошлому месяцу; снизившееся — нейтрально, цифрой прошлого месяца
    assert "▲\xa018,2% к октябрю" in text and "в октябре: 320" in text
    # выручки год назад не было — в сравнение с прошлым годом не входит, остальное — входит
    assert "2 из 3" in text
    assert "Нет данных" not in text


def test_deck_without_last_year_still_has_the_year_slide():
    kpis = [Kpi("visits", "Визиты на сайт", "", "up", 13000, 11000, None)]
    body = build_deck(deck_data(kpis=kpis, pluses=[], sources=[], trends={}))
    t = titles(body)
    assert t[-2] == "Ноябрь 2026 и ноябрь 2025" and "Плюсы месяца" not in t
    assert "За ноябрь 2025 в дашборде нет данных" in all_text(body)


@pytest.fixture
def client(monkeypatch):
    from fastapi.testclient import TestClient

    from analytics.dashboard.app import app

    for name, value in {"DATABASE_URL": TEST_DATABASE_URL or "", "METRIKA_COUNTERS": "42", "METRIKA_MAPS_COUNTERS": "",
                        "WEBMASTER_HOSTS": "", "METRIKA_LEAD_GOALS": "1"}.items():
        monkeypatch.setenv(name, value)
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
    return TestClient(app)


def seed_metrika() -> None:
    """13 месяцев Метрики: визиты ноября 2026 — 2000 (год назад — 1000), визитов с заявкой — 47."""
    organic = dim("Переходы из поисковых систем", "organic")
    months = [date(2025 + (10 + i) // 12, (10 + i) % 12 + 1, 1) for i in range(13)]  # ноя 2025 … ноя 2026
    data = {("month", "total"): [], ("month", "source"): []}
    for i, m in enumerate(months):
        visits = 1000 + 50 * i + (400 if m == NOV else 0)
        leads = 20 + i + (15 if m == NOV else 0)
        data[("month", "total")].append((m, [], [visits, visits - 100, visits * 3, 20.0, 2.5, 150.0], {1: (leads, leads)}))
        data[("month", "source")].append((m, [organic], [visits // 2, visits // 3, visits, 15.0, 2.6, 160.0], {1: (5, 5)}))
    goals = [{"id": 1, "name": "Отправка формы", "type": "form"}]
    with db.connect(TEST_DATABASE_URL) as conn:
        sync_metrika(conn, FakeMetrikaClient(goals, data), 42, frozenset({1}), "lastsign", since=months[0],
                     until=date(2026, 11, 30), today=date(2026, 12, 9), log=lambda _: None)


@needs_db
def test_report_button_downloads_deck_with_pluses_only(client, monkeypatch):
    seed_metrika()
    page = client.get("/report", params={"month": "2026-11"}).text
    assert "Преза для совещания" in page and "/report/deck?site=42&amp;month=2026-11" in page
    # кнопки — в шапке страницы, оформлены; стили — с отпечатком версии, чтобы браузер не взял старые из кэша
    header = page[page.index('<header class="topbar">'):page.index("</header>")]
    assert 'class="action-button primary"' in header and "Печать или PDF" in header
    assert "dashboard.css?v=" in page and "loading.js?v=" in page

    # в отчёте есть и минусы, и вопросы — в презентацию попадают только плюсы
    from analytics import insights as ins
    from analytics.dashboard import pages
    real = pages.traffic

    def with_minus(*a, **k):
        out = real(*a, **k)
        out["summary"] = ins.Summary(out["summary"].groups + [("minus", "Минусы", ["Минус для проверки"]),
                                                              ("question", "Вопросы", ["Вопрос для проверки"])])
        return out
    monkeypatch.setattr(pages, "traffic", with_minus)

    r = client.get("/report/deck", params={"site": 42, "month": "2026-11"})
    assert r.status_code == 200, r.text
    assert r.headers["content-type"].startswith("application/vnd.openxmlformats-officedocument.presentationml")
    assert "filename*=UTF-8''" in r.headers["content-disposition"] and "itogi-2026-11.pptx" in r.headers["content-disposition"]
    t = titles(r.content)
    assert t[0] == "Ноябрь 2026" and "Сайт: визиты и визиты с заявкой" in t and "Откуда пришли посетители" in t
    assert "Ноябрь 2026 и ноябрь 2025" in t
    text = all_text(r.content)
    assert "Минус для проверки" not in text and "Вопрос для проверки" not in text
    assert charts(r.content) >= 4
    # визиты ноября к ноябрю 2025: 2000 против 1000 — в таблице сравнения
    assert "1\xa0000" in text and "2\xa0000" in text and "▲\xa0100,0%" in text


@needs_db
def test_deck_on_empty_database(client):
    r = client.get("/report/deck", params={"month": "2026-11"})
    assert r.status_code == 404 and "нет" in r.text


def test_filename_is_russian():
    assert presentation.deck_filename(deck_data()) == "Итоги ноября 2026 — example.ru.pptx"


def table_rows(body: bytes, name: str) -> list[list[str]]:
    deck = Presentation(io.BytesIO(body))
    for s in deck.slides:
        for sh in s.shapes:
            if sh.has_table and sh.name == name:
                return [[c.text_frame.text for c in row.cells] for row in sh.table.rows]
    return []


def test_partial_month_is_neither_growth_nor_in_year_comparison():
    """Вебмастер отдал ноябрь не целиком: рост «к октябрю» по неполному месяцу — не плюс и не в сравнении с годом."""
    clicks = Kpi("search_clicks", "Клики из поиска Яндекса", "", "up", 5000, 1000, 1000, "Вебмастер",
                 "«Поиск» → «Клики»", partial="Вебмастер: данные по 25.11")
    assert clicks.better(clicks.prev) is None
    body = build_deck(deck_data(kpis=deck_data().kpis + [clicks]))
    text = all_text(body)
    assert "▲\xa0400,0%" not in text  # ни на карточках, ни в сравнении с годом
    assert "2 из 3" in text  # в сравнении с прошлым годом — те же три показателя
    rows = table_rows(body, "Источники цифр")
    assert ["Клики из поиска Яндекса", "Вебмастер", "5\xa0000", "1\xa0000",
            "«Поиск» → «Клики» · Вебмастер: данные по 25.11"] in rows


@needs_db
def test_deck_numbers_match_the_dashboard(client, tmp_path, monkeypatch):
    """«Заявки с сайта» в презентации — лиды Битрикс24 с сайта, как на «Продажах»; визиты с заявкой из Метрики —
    отдельной строкой и той же цифрой, что в отчёте. Это две разные цифры, и названы они по-разному."""
    from analytics import crm_raw
    from analytics.dashboard import pages
    from analytics.sync import import_crm_folder
    from tests.test_crm import sheet_file

    seed_metrika()
    monkeypatch.setattr(crm_raw, "MIN_MONTH_ORDERS", 1)
    head = ["ID", "Стадия", "Название лида", "Дата создания", "Источник", "Рабочий телефон"]
    sheet_file(tmp_path / "orders.xlsx", [["Дата", "Клиент", "Номер", "Сумма", "Текущее состояние", "Телефон"],
                                          ["05.11.2026", "ООО Новый", "N-1", 5000, "Закрыт", "+7 900 111-11-11"]])
    sheet_file(tmp_path / "leads.xlsx", [head] + [
        [100 + i, "Заявки с сайта", "Заявка", datetime(2026, 11, 4 + i), "Веб-сайт", f"+7 900 111-11-1{i}"]
        for i in range(3)] + [[201, "Не обработан", "Входящий звонок", datetime(2026, 11, 6), "Звонок",
                               "+7 900 555-55-55"]], title="Лиды")
    with db.connect(TEST_DATABASE_URL) as conn:
        import_crm_folder(conn, tmp_path, log=lambda _: None)
        stats = pages.crm_stats(conn, NOV)
    assert stats["forms"] == 3 and stats["calls"] == 1

    r = client.get("/report/deck", params={"site": 42, "month": "2026-11"})
    assert r.status_code == 200, r.text
    rows = {row[0]: row for row in table_rows(r.content, "Источники цифр")}
    assert rows["Заявки с сайта"][1:3] == ["Битрикс24", "3"]
    assert rows["Звонки"][1:3] == ["Битрикс24", "1"]
    assert rows["Визиты с заявкой"][1:3] == ["Метрика", "47"]
    assert rows["Визиты на сайт"][1:4] == ["Метрика", "2\xa0000", "1\xa0550"]

    # те же цифры — в дашборде: визиты с заявкой в отчёте, лиды с сайта — на «Продажах»
    report = client.get("/report", params={"site": 42, "month": "2026-11"}).text
    assert "Визиты с заявкой" in report and ">47<" in report.replace(" ", "")
    assert "с сайта 3, звонков 1" in client.get("/sales", params={"month": "2026-11"}).text
    t = titles(r.content)
    assert "Продажи: заявки, звонки и новые клиенты" in t
