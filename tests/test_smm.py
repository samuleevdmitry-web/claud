"""SMM: разбор Telegram, ВКонтакте, YouTube, MAX и Дзена, сбор в базу, показатели месяца и для «Стратегии»."""

import dataclasses
import os
from datetime import UTC, date, datetime

import pytest

from analytics import db, smm, strategy
from analytics.config import load_settings
from analytics.sources import dzen, maxbot, telegram, vk, youtube
from analytics.sources.social import Account, Day, Post, SocialError, count, title_of

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")


class Resp:
    def __init__(self, status=200, data=None, text="", url=""):
        self.status_code, self.data, self.url = status, data, url
        self.text = text if text else str(data)

    def json(self):
        if self.data is None:
            raise ValueError("not json")
        return self.data

    def iter_content(self, _size):
        yield self.text.encode()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class Http:
    """Подмена requests.Session: обработчик по адресу и параметрам."""

    def __init__(self, handler):
        self.handler, self.calls, self.headers = handler, [], {}

    def get(self, url, params=None, timeout=None, **kw):
        self.calls.append((url, dict(params or {})))
        return self.handler(url, dict(params or {}))


def test_numbers_and_titles():
    assert [count(x) for x in ("1 234", "1.2K", "15 тыс.", "1,5M", "", None, 7, "нет")] == \
        [1234, 1200, 15000, 1500000, None, None, 7, None]
    assert title_of("\n  Новая коллекция   тканей \nподробнее") == "Новая коллекция тканей"
    assert telegram.channel_name("https://t.me/s/oldostextile/") == "oldostextile"
    assert telegram.channel_name("@oldostextile") == "oldostextile"
    assert vk.group_name("https://vk.com/oldostextile") == "oldostextile"
    assert youtube.channel_ref("https://www.youtube.com/@osoldos6388") == {"forHandle": "@osoldos6388"}
    assert youtube.channel_ref("UC" + "a" * 22) == {"id": "UC" + "a" * 22}
    assert dzen.channel_name("https://dzen.ru/oldos_textile?utm=1") == "oldos_textile"


PAGE = '<meta property="og:title" content="Олдос — ткани"><div class="tgme_page_extra">1 234 subscribers</div>'


def feed(ids, start_day=20):
    blocks = []
    for n, i in enumerate(ids):
        text = f'<div class="tgme_widget_message_text js-message_text" dir="auto">Пост {i}<br/>второй абзац</div>' \
            if i % 2 else '<a class="tgme_widget_message_photo_wrap"></a>'
        blocks.append(
            f'<div class="tgme_widget_message_wrap js-widget_message_wrap"><div class="tgme_widget_message" '
            f'data-post="oldostextile/{i}">{text}<span class="tgme_reaction"><i class="emoji">👍</i>3</span>'
            f'<span class="tgme_reaction"><i class="emoji">🔥</i>2</span><span class="tgme_widget_message_views">1.2K</span>'
            f'<a class="tgme_widget_message_date"><time datetime="2026-11-{start_day - n:02d}T10:00:00+00:00" '
            f'class="time">10:00</time></a></div></div>')
    return "<html>" + "".join(blocks) + "</html>"


def test_telegram_page_feed_and_paging():
    assert telegram.parse_page(PAGE) == ("Олдос — ткани", 1234)
    posts = telegram.parse_feed(feed([11, 10]), "oldostextile")
    assert [(p.post_id, p.title, p.views, p.likes) for p in posts] == [("11", "Пост 11", 1200, 5), ("10", "фото", 1200, 5)]
    assert posts[0].url == "https://t.me/oldostextile/11"

    def handler(url, params):
        if url.endswith("/s/oldostextile"):
            return Resp(text=feed([12, 11, 10], 20), url=url)
        if "before=10" in url:
            return Resp(text=feed([9, 8], 10), url=url)  # 10 и 9 ноября: дальше 15-го не листаем
        return Resp(text=PAGE, url=url)

    client = telegram.TelegramClient(session=Http(handler))
    acc = client.channel("https://t.me/oldostextile")
    assert (acc.account_id, acc.followers) == ("oldostextile", 1234)
    got = client.posts("oldostextile", date(2026, 11, 15))
    assert sorted(p.post_id for p in got) == ["10", "11", "12"]
    closed = telegram.TelegramClient(session=Http(lambda url, p: Resp(text=PAGE, url="https://t.me/oldostextile")))
    with pytest.raises(SocialError, match="закрыт предпросмотр"):
        closed.posts("oldostextile", date(2026, 11, 1))


def test_vk_group_wall_and_stats():
    ts = lambda d: int(datetime(2026, 11, d, 12, tzinfo=UTC).timestamp())

    def handler(url, params):
        method = url.rsplit("/", 1)[1]
        if method == "groups.getById":
            return Resp(data={"response": {"groups": [{"id": 77, "name": "Олдос", "screen_name": "oldostextile",
                                                       "members_count": 532}]}})
        if method == "wall.get":
            return Resp(data={"response": {"count": 3, "items": [
                {"id": 1, "date": ts(1) - 86400 * 90, "is_pinned": 1, "text": "Закреп"},
                {"id": 5, "date": ts(20), "text": "Скидки на лён", "views": {"count": 300}, "likes": {"count": 12},
                 "comments": {"count": 2}, "reposts": {"count": 1}},
                {"id": 4, "date": ts(2) - 86400 * 40, "text": "Старый"}]}})
        if method == "stats.get":
            if params["access_token"] == "public":
                return Resp(data={"error": {"error_code": 15, "error_msg": "Access denied"}})
            return Resp(data={"response": [{"period_from": "2026-11-20", "visitors": {"visitors": 40, "views": 90},
                                            "reach": {"reach": 800}, "activity": {"subscribed": 3, "unsubscribed": 1}}]})
        raise AssertionError(method)

    client = vk.VkClient("admin", session=Http(handler), pause=0)
    acc = client.group("https://vk.com/oldostextile")
    assert (acc.account_id, acc.followers, acc.url) == ("77", 532, "https://vk.com/oldostextile")
    posts = client.posts(77, date(2026, 11, 1))
    assert [(p.post_id, p.views, p.likes, p.url) for p in posts] == [("5", 300, 12, "https://vk.com/wall-77_5")]
    (day,) = client.stats(77, date(2026, 11, 1), date(2026, 11, 30))
    assert (day.day, day.reach, day.visitors, day.subscribed) == (date(2026, 11, 20), 800, 40, 3)
    assert vk.VkClient("public", session=Http(handler), pause=0).stats(77, date(2026, 11, 1), date(2026, 11, 30)) is None
    bad = vk.VkClient("x", session=Http(lambda u, p: Resp(data={"error": {"error_code": 5, "error_msg": "auth"}})), pause=0)
    with pytest.raises(SocialError, match="VK_TOKEN"):
        bad.group("oldostextile")


def test_youtube_channel_and_videos():
    def handler(url, params):
        method = url.rsplit("/", 1)[1]
        if method == "channels":
            assert params["forHandle"] == "@osoldos6388"
            return Resp(data={"items": [{"id": "UCx", "snippet": {"title": "Олдос", "customUrl": "@osoldos6388"},
                                         "statistics": {"subscriberCount": "1500", "viewCount": "90000", "videoCount": "40"},
                                         "contentDetails": {"relatedPlaylists": {"uploads": "UUx"}}}]})
        if method == "playlistItems":
            return Resp(data={"items": [{"contentDetails": {"videoId": "v2", "videoPublishedAt": "2026-11-20T09:00:00Z"}},
                                        {"contentDetails": {"videoId": "v1", "videoPublishedAt": "2026-08-01T09:00:00Z"}}],
                              "nextPageToken": "next"})
        if method == "videos":
            assert params["id"] == "v2"
            return Resp(data={"items": [{"id": "v2", "snippet": {"title": "Обзор сатина", "publishedAt": "2026-11-20T09:00:00Z"},
                                         "statistics": {"viewCount": "350", "likeCount": "20", "commentCount": "4"},
                                         "contentDetails": {"duration": "PT45S"}}]})
        raise AssertionError(method)

    client = youtube.YoutubeClient("k", session=Http(handler))
    acc, uploads = client.channel("https://youtube.com/@osoldos6388")
    assert (acc.followers, uploads, acc.extra["views_total"]) == (1500, "UUx", 90000)
    (video,) = client.videos(uploads, date(2026, 11, 1))
    assert (video.views, video.likes, video.comments, video.kind) == (350, 20, 4, "short")
    quota = youtube.YoutubeClient("k", session=Http(lambda u, p: Resp(403, {"error": {"errors": [{"reason": "quotaExceeded"}]}})))
    with pytest.raises(SocialError, match="квота"):
        quota.channel("@osoldos6388")


def test_max_channels_and_posts():
    ms = lambda d: int(datetime(2026, 11, d, 10, tzinfo=UTC).timestamp() * 1000)

    def handler(url, params):
        if "platform-api2" in url:
            raise maxbot.requests.ConnectionError("нет")  # старый адрес API
        if url.endswith("/chats"):
            return Resp(data={"chats": [{"chat_id": -5, "type": "channel", "title": "Олдос", "participants_count": 210,
                                         "link": "https://max.ru/oldos"},
                                        {"chat_id": 9, "type": "chat", "title": "Менеджеры", "participants_count": 4}]})
        if "before" not in params:
            return Resp(data={"messages": [{"timestamp": ms(20), "body": {"mid": "m3", "text": "Новинки"}, "stat": {"views": 90}},
                                           {"timestamp": ms(18), "body": {"mid": "m2", "attachments": [{"type": "image"}]},
                                            "stat": {"views": 70}}]})
        return Resp(data={"messages": [{"timestamp": ms(2), "body": {"mid": "m1", "text": "Старое"}, "stat": {"views": 5}}]})

    http = Http(handler)
    client = maxbot.MaxClient("t", session=http)
    assert http.headers["Authorization"] == "t"
    (acc,) = client.channels([])
    assert (acc.account_id, acc.followers, acc.title) == ("-5", 210, "Олдос")
    posts = client.posts(acc.account_id, date(2026, 11, 10))
    assert sorted((p.post_id, p.title, p.views) for p in posts) == [("m2", "фото", 70), ("m3", "Новинки", 90)]
    with pytest.raises(SocialError, match="MAX_CHANNELS"):
        client.channels(["другой"])


def test_dzen_channel_and_export(tmp_path):
    assert dzen.parse_channel('<meta property="og:title" content="Олдос"><script>{"subscribers":417}</script>') == \
        ("Олдос", 417)
    assert dzen.parse_channel("<div>2,1 тыс. подписчиков</div>")[1] == 2100
    path = tmp_path / "dzen 2026-11.csv"
    path.write_text("Название;Дата публикации;Показы;Время просмотра;Дочитывания;Просмотры;Лайки;Комментарии;Ссылка\n"
                    "Как выбрать ткань;12.11.2026;5000;30;300;800;25;3;https://dzen.ru/a/abc123\n"
                    "Лён или хлопок;20.11.2026;3000;20;150;400;10;1;https://dzen.ru/a/def456\n", encoding="utf-8")
    parsed = dzen.parse_export(path)
    assert [(p.post_id, p.views, p.likes, p.extra.get("reads")) for p in parsed.posts] == \
        [("abc123", 800, 25, 300), ("def456", 400, 10, 150)]
    days = tmp_path / "days.csv"
    days.write_text("Дата;Подписчики;Подписки;Отписки\n2026-11-01;400;5;1\n2026-11-30;417;20;3\n", encoding="utf-8")
    d = dzen.parse_export(days)
    assert [(x.day, x.followers, x.subscribed) for x in d.days][-1] == (date(2026, 11, 30), 417, 20)
    junk = tmp_path / "junk.csv"
    junk.write_text("a;b\n1;2\n", encoding="utf-8")
    assert dzen.parse_export(junk) is None


class FakeNet:
    """Клиент одной сети для smm.sync."""

    def __init__(self, network, followers, posts, fail=None, days=None):
        self.network, self.followers, self.post_list, self.fail, self.days = network, followers, posts, fail, days

    def _check(self):
        if self.fail:
            raise SocialError(self.fail)

    def _acc(self, key):
        return Account(self.network, key, f"Олдос {self.network}", f"https://example/{key}", self.followers)

    def channel(self, ref):
        self._check()
        acc = self._acc(ref)
        return (acc, "UU") if self.network == "youtube" else acc

    def group(self, ref):
        self._check()
        return self._acc("77")

    def channels(self, wanted):
        self._check()
        return [self._acc("-5")]

    def posts(self, *args):
        if self.post_list == "group-key":
            raise vk.VkError("Group authorization failed: method is unavailable with group auth", 27)
        return self.post_list

    def videos(self, *args):
        return self.post_list

    def stats(self, *args):
        return self.days


def post(pid, day, views, likes=None):
    return Post(pid, datetime(2026, 11, day, 9, tzinfo=UTC), f"Пост {pid}", f"https://x/{pid}", views, likes)


def settings_with(**kw):
    base = {"telegram_channels": ("oldostextile",), "max_token": "t", "max_channels": (), "vk_token": "v",
            "vk_groups": ("oldostextile",), "youtube_api_key": "k", "youtube_channels": ("@osoldos6388",),
            "dzen_channels": ("oldos_textile",), "dzen_metrika_counter": None}
    return dataclasses.replace(load_settings(), **{**base, **kw})


@needs_db
def test_sync_month_and_strategy_metrics(tmp_path):
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        s = settings_with()

        def nets(tg, vk_followers, fail_dzen=None):
            return {"telegram": lambda: FakeNet("telegram", tg, [post("1", 3, 100, 5), post("2", 20, 300, 10)]),
                    "max": lambda: FakeNet("max", 50, [post("m1", 21, 40)]),
                    "vk": lambda: FakeNet("vk", vk_followers, [post("5", 22, 200, 8)],
                                          days=[Day(date(2026, 11, 22), reach=500, visitors=60, subscribed=4)]),
                    "youtube": lambda: FakeNet("youtube", 1500, [post("v2", 25, 350, 20)]),
                    "dzen": lambda: FakeNet("dzen", None, [], fail=fail_dzen)}

        logs = []
        assert smm.sync(conn, s, date(2026, 11, 1), date(2026, 11, 30), log=logs.append,
                        clients=nets(1000, 500, fail_dzen="Дзен показал проверку")) == 5
        dz = conn.execute("SELECT error FROM smm_accounts WHERE network = 'dzen'").fetchone()
        assert "проверку" in dz[0] and any("ошибок 1" in x for x in logs)
        # декабрь: подписчиков стало больше; ошибка Дзена ушла
        smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 1), log=lambda _: None, clients=nets(1040, 510))
        assert conn.execute("SELECT error FROM smm_accounts WHERE network = 'dzen'").fetchone() == (None,)
        change = smm.followers_change(conn, date(2026, 12, 1), date(2026, 12, 31))
        assert change["telegram", "oldostextile"] == {"end": 1040, "change": 40, "since": None}
        nov = smm.month_stats(conn, date(2026, 11, 1), date(2026, 11, 30))
        tg = nov["telegram", "oldostextile"]
        assert (tg["posts"], tg["views"], tg["avg_views"]) == (2, 400, 200)
        assert tg["er"] == pytest.approx(15 / 400 * 100)
        assert nov["vk", "oldostextile"]["reach"] == 500
        top = smm.top_posts(conn, date(2026, 11, 1), date(2026, 11, 30))
        assert [p["post_id"] for p in top][:2] == ["v2", "2"]
        rows = smm.trend(conn, date(2026, 12, 1), months=2)
        assert rows[0]["posts"]["telegram"] == 2 and rows[1]["followers"]["telegram"] == 1040
        # переходы на сайт из соцсетей — по Метрике
        conn.cursor().executemany("""
            INSERT INTO metrika_traffic (counter_id, audience, grain, period_start, slice, dim_key, dim_label, visits,
                                         users, pageviews)
            VALUES (42, 'humans', 'month', '2026-11-01', %s, %s, %s, %s, 1, 1)
        """, [("social", "vkontakte", "ВКонтакте", 30), ("messenger", "telegram", "Telegram", 12),
              ("recommendation", "zen", "Дзен", 7), ("social", "odnoklassniki", "Одноклассники", 9)])
        traffic = smm.site_traffic(conn, 42, "humans", date(2026, 11, 1), date(2026, 11, 1))
        assert {n: v["visits"] for (_, n), v in traffic.items()} == {"vk": 30, "telegram": 12, "dzen": 7}
        q4 = (date(2026, 10, 1), date(2026, 12, 31))
        ctx = {"counter_id": 42, "audience": "humans"}
        assert strategy.METRICS["smm_followers"].compute(conn, ctx, *q4) == 1040 + 50 + 510 + 1500
        assert strategy.METRICS["smm_followers_vk"].compute(conn, ctx, *q4) == 510
        assert strategy.METRICS["smm_posts"].compute(conn, ctx, *q4) == 5
        assert strategy.METRICS["smm_views"].compute(conn, ctx, *q4) == 990
        assert strategy.METRICS["smm_visits"].compute(conn, ctx, *q4) == 49
        assert strategy.METRICS["smm_posts"].compute(conn, ctx, date(2025, 1, 1), date(2025, 3, 31)) == 0
        # все сети с ошибкой — ошибка всего сбора
        broken = {k: (lambda k=k: FakeNet(k, 1, [], fail=f"{k} упал")) for k in smm.NETWORKS}
        with pytest.raises(SocialError, match="telegram упал"):
            smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 2), log=lambda _: None, clients=broken)
        # выгрузка Дзена из imports/dzen
        folder = tmp_path / "dzen"
        folder.mkdir()
        (folder / "stat.csv").write_text("Название;Дата публикации;Просмотры;Лайки;Ссылка\n"
                                         "Как выбрать ткань;12.11.2026;800;25;https://dzen.ru/a/abc\n", encoding="utf-8")
        assert smm.import_folder(conn, folder, "oldos_textile", date(2026, 12, 1), log=lambda _: None) == 1
        assert smm.import_folder(conn, folder, "oldos_textile", date(2026, 12, 1), log=lambda _: None) == 0  # уже загружен
        assert conn.execute("SELECT views FROM smm_posts WHERE network = 'dzen' AND post_id = 'abc'").fetchone() == (800,)
        # ключ сообщества: стена не читается, подписчики сохраняются, в карточке — подсказка
        smm.sync(conn, settings_with(telegram_channels=(), max_token="", youtube_api_key="", dzen_channels=()),
                 date(2026, 12, 1), date(2026, 12, 3), log=lambda _: None,
                 clients={"vk": lambda: FakeNet("vk", 515, "group-key")})
        row = conn.execute("SELECT followers, error, extra->>'note' FROM smm_accounts WHERE network = 'vk'").fetchone()
        assert row[0] == 515 and row[1] is None and "сервисный ключ" in row[2]
        assert smm.request(conn) and not smm.request(conn) and smm.pending(conn)
        smm.finish_requests(conn, "публикаций обновлено: 5", None)
        assert smm.last_request(conn)["result"] == "публикаций обновлено: 5" and not smm.pending(conn)


def test_configured_and_missing():
    s = settings_with(max_token="", vk_token="", youtube_api_key="", dzen_channels=())
    assert smm.configured(s) == {"telegram": ("oldostextile",)}
    assert set(smm.missing(s)) == {"max", "vk", "youtube", "dzen"} and "VK_TOKEN" in smm.missing(s)["vk"]
    assert smm.network_of("max", "MAX") == "max" and smm.network_of("maxim", "") is None
    assert smm.network_of("youtube", "YouTube") == "youtube" and smm.network_of("zen", "Дзен") == "dzen"


def test_telegram_retries_and_proxy():
    """t.me не ответил — запрос повторяется; все попытки неудачны — понятная ошибка с подсказкой про прокси."""
    calls = []

    def flaky(url, params):
        calls.append(url)
        if len(calls) < 3:
            raise telegram.requests.ConnectionError("нет связи")
        return Resp(text=PAGE, url=url)

    client = telegram.TelegramClient(session=Http(flaky), pause=0)
    assert client.channel("oldostextile").followers == 1234 and len(calls) == 3

    def down(url, params):
        raise telegram.requests.ConnectionError("нет связи")

    with pytest.raises(SocialError, match="3 попытки; t.me бывает недоступен.*TELEGRAM_PROXY"):
        telegram.TelegramClient(session=Http(down), pause=0).channel("oldostextile")
    via = telegram.TelegramClient(proxy="socks5h://host.docker.internal:10808")
    assert via.session.proxies["https"] == "socks5h://host.docker.internal:10808"


@needs_db
def test_failed_network_is_retried_without_waiting_a_day():
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        s = settings_with(max_token="", vk_token="", youtube_api_key="", dzen_channels=())
        conn.execute("""INSERT INTO smm_accounts (network, account_id, title, followers, checked_at, error, error_at) VALUES
            ('telegram', 'oldostextile', 'Олдос', 867, now() - interval '20 hours', 'Telegram: нет соединения',
             now() - interval '3 hours')""")
        assert smm.failed_networks(conn) == {"telegram"}
        done = smm.retry_failed(conn, s, date(2026, 12, 2), log=lambda _: None,
                                clients={"telegram": lambda: FakeNet("telegram", 870, [post("1", 30, 50)])})
        assert done == {"telegram"}
        assert conn.execute("SELECT followers, error FROM smm_accounts").fetchone() == (870, None)
        assert smm.failed_networks(conn) == set()
        # свежая ошибка (меньше 2 часов) — ещё не повторяем
        conn.execute("UPDATE smm_accounts SET error = 'x', error_at = now() - interval '10 minutes'")
        assert smm.failed_networks(conn) == set()


@needs_db
def test_vk_community_key_keeps_followers():
    """Ключ сообщества: groups.getById работает, а wall.get и stats.get отвечают кодом 5 «method is unavailable with
    group auth» — это не «ключ не принят»: подписчики сохраняются, в карточке — подсказка про ключ."""
    def handler(url, params):
        method = url.rsplit("/", 1)[1]
        if method == "groups.getById":
            return Resp(data={"response": {"groups": [{"id": 77, "name": "Олдос", "screen_name": "oldostextile",
                                                       "members_count": 532}]}})
        return Resp(data={"error": {"error_code": 5,
                                    "error_msg": "User authorization failed: method is unavailable with group auth."}})

    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        s = settings_with(telegram_channels=(), max_token="", youtube_api_key="", dzen_channels=())
        smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 2), log=lambda _: None,
                 clients={"vk": lambda: vk.VkClient("group-key", session=Http(handler), pause=0)})
        row = conn.execute("SELECT followers, error, extra->>'note', extra->>'stats' FROM smm_accounts").fetchone()
        assert row[0] == 532 and row[1] is None and "ключ сообщества" in row[2] and row[3] == "false"


class FakeMetrika:
    """Метрика канала Дзена: по дням, по месяцам и страницы месяца."""

    def __init__(self, fail=None):
        self.fail, self.calls = fail, []

    def report(self, counter, metrics, dimensions, d1, d2, filters=None, top=None, accuracy="full"):
        from analytics.sources.metrika import MetrikaError, Report

        self.calls.append((dimensions[0], d1, d2))
        if self.fail:
            raise MetrikaError(self.fail)
        if dimensions == ["ym:s:date"]:
            return Report([{"dimensions": [{"name": "2026-11-20"}], "metrics": [40, 90]}], False)
        if dimensions == ["ym:s:startOfMonth"]:
            return Report([{"dimensions": [{"name": "2026-11-01"}], "metrics": [300, 250, 900, 75.5]}], False)
        if d1.month != 11:
            return Report([], False)
        return Report([{"dimensions": [{"name": "/a/abc"}, {"name": "Как выбрать ткань"}], "metrics": [500, 400]},
                       {"dimensions": [{"name": "/oldos_textile"}, {"name": "Олдос"}], "metrics": [200, 150]}], False)


@needs_db
def test_dzen_from_metrika_counter_and_manual_followers():
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        s = settings_with(telegram_channels=(), max_token="", vk_token="", youtube_api_key="", dzen_metrika_counter=93731401)
        fake = FakeMetrika()
        smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 2), log=lambda _: None,
                 clients={"dzen": lambda: FakeNet("dzen", None, []), "dzen_metrika": lambda: fake})
        metrika_calls = fake.calls
        # первая загрузка — история за 2 года, хотя сбор соцсетей пришёл только за вчера
        assert ("ym:s:date", date(2024, 12, 2), date(2026, 12, 2)) in metrika_calls
        m = smm.metrika_month(conn, "dzen", "oldos_textile", date(2026, 11, 1))
        assert (m["visits"], m["users"], m["pageviews"]) == (300, 250, 900)
        pages = smm.top_pages(conn, "dzen", "oldos_textile", date(2026, 11, 1))
        assert [(p["url"], p["kind"], p["pageviews"]) for p in pages] == [("/a/abc", "статья", 500), ("/oldos_textile", "канал", 200)]
        assert pages[0]["link"] == "https://dzen.ru/a/abc"
        assert conn.execute("SELECT views, visitors FROM smm_daily WHERE network = 'dzen' AND day = '2026-11-20'").fetchone() == (90, 40)
        # следующие сборы — с начала прошлого месяца
        again = FakeMetrika()
        smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 2), log=lambda _: None,
                 clients={"dzen": lambda: FakeNet("dzen", None, []), "dzen_metrika": lambda: again})
        assert ("ym:s:date", date(2026, 11, 1), date(2026, 12, 2)) in again.calls
        assert strategy.METRICS["smm_dzen_views"].compute(conn, {}, date(2026, 10, 1), date(2026, 12, 31)) == 900
        # подписчиков Дзен не отдаёт — вводятся вручную, снимок на сегодня
        smm.set_followers(conn, "dzen", "oldos_textile", 417, date(2026, 12, 2))
        assert smm.followers_on(conn, date(2026, 12, 2))[("dzen", "oldos_textile")] == 417
        # нет доступа к счётчику — понятная подсказка в карточке, остальное не ломается
        smm.sync(conn, s, date(2026, 12, 1), date(2026, 12, 2), log=lambda _: None,
                 clients={"dzen": lambda: FakeNet("dzen", None, []), "dzen_metrika": lambda: FakeMetrika("HTTP 403: Access denied")})
        note = conn.execute("SELECT extra->>'metrika_error' FROM smm_accounts WHERE network = 'dzen'").fetchone()[0]
        assert "нет доступа к счётчику 93731401" in note


def test_check_dzen_metrika_prints_access(monkeypatch, capsys):
    """`python -m analytics check`: доступ к счётчику Дзена и цифры за 30 дней; без группировок — без параметра."""
    from analytics import cli
    from analytics.sources.metrika import MetrikaClient

    sent = []

    def fake_get(self, path, params=None):
        sent.append((path, dict(params or {})))
        if path.startswith("/management"):
            return {"counter": {"name": "Дзен Олдос", "site": "dzen.ru/oldos_textile"}}
        return {"data": [{"dimensions": [], "metrics": [120, 340]}], "total_rows": 1}

    monkeypatch.setattr(MetrikaClient, "_get", fake_get)
    cli.check_dzen_metrika(settings_with(dzen_metrika_counter=93731401))
    out = capsys.readouterr().out
    assert "Счётчик 93731401 «Дзен Олдос»" in out and "доступ есть" in out and "визитов 120, просмотров 340" in out
    assert "dimensions" not in sent[-1][1]


@needs_db
def test_new_networks_are_collected_without_waiting_a_day():
    """Ключ ВКонтакте только что добавили, счётчик Дзена задан: сборщик забирает их сразу, а не завтра; загрузили
    (даже пусто) — больше не повторяет каждые 15 минут."""
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        s = settings_with(telegram_channels=(), max_token="", youtube_api_key="", dzen_metrika_counter=93731401,
                          yandex_token="t")
        conn.execute("INSERT INTO smm_accounts (network, account_id, title, checked_at) VALUES "
                     "('dzen', 'oldos_textile', 'Олдос', now())")  # Дзен уже собирался — без Метрики
        assert smm.new_networks(conn, s) == {"vk", "dzen"}
        empty = FakeMetrika()
        empty.report = lambda *a, **k: __import__("analytics.sources.metrika", fromlist=["Report"]).Report([], False)
        done = smm.retry_failed(conn, s, date(2026, 12, 2), log=lambda _: None,
                                clients={"vk": lambda: FakeNet("vk", 532, []), "dzen": lambda: FakeNet("dzen", None, []),
                                         "dzen_metrika": lambda: empty})
        assert done == {"vk", "dzen"}
        assert smm.new_networks(conn, s) == set()  # Метрика загружена (пусто) — не повторяем
        assert smm.new_networks(conn, settings_with(dzen_metrika_counter=1, yandex_token="")) <= {"telegram", "max",
                                                                                                    "youtube"}
