"""Конкуренты: разбор страниц, изменения между снимками, sitemap, упоминания, проверка целиком на подставных сайтах."""

import base64
import gzip
import os
from datetime import date

import pytest

from analytics import competitors, db
from analytics.sources import web

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")

PAGE = """<html><head><title>Ткани оптом — Пример</title><meta name="description" content="Оксфорд, мембрана">
<script>var x = "не текст";</script><style>.a{}</style></head><body>
<h1>Ткани оптом</h1><nav><a href="/a">Каталог</a> <a href="/b">Доставка</a></nav>
<div>Оксфорд 600D — 250 руб. за метр</div><p>Мембрана от 1 290 ₽</p><p>12.11.2026</p></body></html>"""


class Resp:
    def __init__(self, status, body, url):
        self.status_code, self.body, self.url = status, body, url

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def iter_content(self, size):
        yield self.body


class FakeWeb:
    def __init__(self, pages):
        self.pages = pages
        self.calls = []

    def get(self, url, timeout=None, stream=False, allow_redirects=True):
        self.calls.append(url)
        status, body = self.pages.get(url, (404, b"not found"))
        return Resp(status, body.encode() if isinstance(body, str) else body, url)


def test_page_is_parsed_without_scripts():
    p = web.parse_page(200, "https://ex.ru/", PAGE.encode())
    assert p.title == "Ткани оптом — Пример" and p.description == "Оксфорд, мембрана" and p.h1 == "Ткани оптом"
    assert "не текст" not in "\n".join(p.lines) and p.links == 2
    assert p.prices == [250.0, 1290.0]


def test_changes_ignore_dates_and_find_prices():
    old = web.parse_page(200, "https://ex.ru/", PAGE.encode())
    prev = {"status": 200, "title": old.title, "description": old.description, "h1": old.h1, "text_hash": old.text_hash,
            "lines": old.lines, "prices": old.prices}
    new_html = PAGE.replace("250 руб.", "270 руб.").replace("12.11.2026", "13.11.2026").replace(
        "Ткани оптом — Пример", "Ткани оптом и в розницу").replace("</body>", "<p>Новинка: тарпаулин 650 г/м²</p></body>")
    kinds = {k: (summary, details) for k, summary, details in
             competitors.page_changes(prev, web.parse_page(200, "https://ex.ru/", new_html.encode()))}
    assert set(kinds) == {"title", "text", "prices"}
    added = kinds["text"][1]["added"]
    assert any("тарпаулин" in x for x in added) and not any(x == "13.11.2026" for x in added)  # дата — не изменение
    assert kinds["prices"][1] == {"appeared": [270.0], "gone": [250.0]}
    assert competitors.page_changes(None, old) == []  # первый снимок — запоминаем, не сравниваем


def test_sitemap_index_and_gzip():
    child = gzip.compress(b'<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9"><url><loc>https://ex.ru/a</loc></url>'
                          b"<url><loc>https://ex.ru/b</loc></url></urlset>")
    fake = FakeWeb({
        "https://ex.ru/robots.txt": (200, "User-agent: *\nDisallow: /private\nSitemap: https://ex.ru/sm.xml\n"),
        "https://ex.ru/sm.xml": (200, ('<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                       "<sitemap><loc>https://ex.ru/sm1.xml.gz</loc></sitemap></sitemapindex>")),
        "https://ex.ru/sm1.xml.gz": (200, child),
    })
    robots = web.Robots(fake)
    assert not robots.allowed("https://ex.ru/private/x") and robots.allowed("https://ex.ru/catalog")
    web.PAUSE = 0
    assert web.sitemap(fake, robots, "https://ex.ru/") == ["https://ex.ru/a", "https://ex.ru/b"]


def test_mentions_from_rss_and_yandex():
    rss = ("<rss><channel><item><title>Текстиль Плюс открыл склад</title><link>https://news.ru/1</link>"
           "<pubDate>Tue, 24 Nov 2026 10:00:00 GMT</pubDate><description>&lt;b&gt;Склад&lt;/b&gt; в Казани</description>"
           "</item></channel></rss>").encode()
    (m,) = web.parse_rss(rss, "google_news")
    assert m.url == "https://news.ru/1" and m.snippet == "Склад в Казани" and m.published.day == 24
    xml = ('<?xml version="1.0" encoding="utf-8"?><yandexsearch><response><results><grouping><group><doc>'
           "<url>https://forum.ru/t/5</url><title>Отзывы о <hlword>Текстиль Плюс</hlword></title>"
           "<modtime>20261120T101500</modtime><passages><passage>ткани хорошие</passage></passages>"
           "</doc></group></grouping></results></response></yandexsearch>").encode()
    (y,) = web.parse_yandex_xml(xml)
    assert y.title == "Отзывы о Текстиль Плюс" and y.snippet == "ткани хорошие" and y.published.day == 20
    nothing = b'<yandexsearch><response><error code="15">Sorry, there are no results</error></response></yandexsearch>'
    assert web.parse_yandex_xml(nothing) == []
    with pytest.raises(web.WebError):
        web.parse_rss(b"<html>captcha</html>", "bing")
    assert base64.b64decode(base64.b64encode(xml)) == xml


@needs_db
def test_check_finds_changes_new_pages_and_mentions():
    web.PAUSE = 0
    site = {
        "https://ex.ru/robots.txt": (200, "User-agent: *\nDisallow:\n"),
        "https://ex.ru/": (200, PAGE),
        "https://ex.ru/sitemap.xml": (200, ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                            "<url><loc>https://ex.ru/a</loc></url></urlset>")),
    }
    fake = FakeWeb(site)
    found = [web.Mention("https://ex.ru/news", "свой сайт", "", None, "yandex"),
             web.Mention("https://forum.ru/t/5", "Отзывы о Текстиль Плюс", "", None, "yandex")]
    def blocked(q):
        raise web.WebError("news.google.com: не удалось установить защищённое соединение")

    sources = {"yandex": lambda q: found, "google_news": blocked}
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        cid = competitors.add(conn, "Текстиль Плюс", "ex.ru", "Textile Plus")
        assert competitors.active(conn, only_requested=True)  # новый — проверяется сразу
        assert competitors.check(conn, fake, sources, None, [225], date(2026, 11, 24), log=lambda _: None) == 1
        assert competitors.active(conn, only_requested=True) == []
        # недоступный источник упоминаний — не ошибка проверки конкурента, а состояние источника
        assert conn.execute("SELECT last_error FROM competitors").fetchone()[0] is None
        status = {x["source"]: x for x in competitors.sources_status(conn)}
        assert status["yandex"]["error"] is None and status["yandex"]["found"] == 4  # 2 названия × 2 результата
        assert "защищённое соединение" in status["google_news"]["error"] and status["google_news"]["ok_at"] is None
        # источник выключили — его состояние со страницы уходит
        competitors.request_check(conn)
        competitors.check(conn, fake, {"yandex": lambda q: found}, None, [225], date(2026, 11, 24), log=lambda _: None)
        assert [x["source"] for x in competitors.sources_status(conn)] == ["yandex"]
        assert competitors.changes(conn, cid) == []  # первая проверка только запоминает
        # на следующий день: новая страница в sitemap, цена и title поменялись
        site["https://ex.ru/"] = (200, PAGE.replace("250 руб.", "270 руб.").replace("Пример", "Пример 2"))
        site["https://ex.ru/sitemap.xml"] = (200, ('<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">'
                                                   "<url><loc>https://ex.ru/a</loc></url><url><loc>https://ex.ru/new</loc>"
                                                   "</url></urlset>"))
        competitors.check(conn, fake, sources, None, [225], date(2026, 11, 25), log=lambda _: None)
        kinds = {x["kind"] for x in competitors.changes(conn, cid)}
        assert {"title", "prices", "sitemap"} <= kinds
        assert [u["url"] for u in competitors.new_urls(conn, cid, date(2026, 11, 25))] == ["https://ex.ru/new"]
        assert [m["url"] for m in competitors.mentions(conn, cid)] == ["https://forum.ru/t/5"]  # свой сайт — не упоминание
        (row,) = competitors.overview(conn, date(2026, 11, 25))
        assert row["changes"] >= 3 and row["urls"] == 2 and row["urls_new"] == 1 and row["mentions"] == 1
        # у прошлого снимка текст не хранится
        texts = conn.execute("SELECT cardinality(lines) FROM competitor_snapshots ORDER BY fetched_at").fetchall()
        assert texts[0][0] == 0 and texts[-1][0] > 0
