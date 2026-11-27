"""Arsenkin Tools: клиент API, разбор ответов, хранение выдачи и её использование в ассистенте SEO."""

import os
from datetime import date

import pytest

from analytics import db, seo, serp
from analytics.seo import Key, Snapshot
from analytics.sources import arsenkin
from analytics.sources.arsenkin import ArsenkinClient, ArsenkinError

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")


class Resp:
    def __init__(self, status, data):
        self.status_code, self.data = status, data
        self.text = str(data)

    def json(self):
        if isinstance(self.data, Exception):
            raise self.data
        return self.data


class FakeApi:
    """POST /set → task_id; /check → сначала «starting», потом «finish»; /get → готовый ответ."""

    def __init__(self, result, statuses=("starting", "finish"), first=None):
        self.result, self.statuses, self.first = result, list(statuses), first
        self.calls, self.headers = [], {}

    def post(self, url, json=None, timeout=None):
        path = url.rsplit("/", 1)[1]
        self.calls.append((path, json))
        if self.first:
            first, self.first = self.first, None
            return first
        if path == "set":
            return Resp(200, {"code": "SET_TASK_OK", "task_id": 3944})
        if path == "check":
            return Resp(200, {"status": self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]})
        return Resp(200, self.result)


TOP = {"result": {"request": {}, "result": {"collect": [
    [["https://ozon.ru/a", "https://oldos.ru/catalog/oxford/", "https://wildberries.ru/b", "https://tkani.ru/c"],
     ["https://oldos.ru/catalog/oxford/", "https://tkani.ru/c"]],
    [["https://tkani.ru/x", "https://market.yandex.ru/y"], []],
]}}}


def client(api):
    return ArsenkinClient("token", session=api, sleep=lambda _: None)


def test_client_waits_for_task_and_parses_top():
    api = FakeApi(TOP)
    got = client(api).top(["оксфорд 600d", "ткань пвх"], [(1, 213), (11, 1011969)], depth=20)
    assert api.headers["Authorization"] == "Bearer token"
    assert [c[0] for c in api.calls] == ["set", "check", "check", "get"]
    assert api.calls[0][1] == {"tools_name": "check-top", "data": {"queries": ["оксфорд 600d", "ткань пвх"], "is_snippet": False,
                                "noreask": True, "se": [{"type": 1, "region": 213}, {"type": 11, "region": 1011969}],
                                "depth": 20}}
    assert got[("оксфорд 600d", 1)][1] == "https://oldos.ru/catalog/oxford/" and got[("ткань пвх", 11)] == []
    assert arsenkin.position_of(got[("оксфорд 600d", 1)], "oldos.ru") == (2, "https://oldos.ru/catalog/oxford/")
    assert arsenkin.position_of(got[("ткань пвх", 1)], "oldos.ru") == (None, None)
    # словарь «запрос → поисковик → адреса» тоже понимаем
    alt = {"result": {"result": {"collect": {"ткань": {"1": [{"url": "https://a.ru/"}], "11": ["https://b.ru/"]}}}}}
    assert arsenkin.parse_top(alt, ["ткань"], [1, 11]) == {("ткань", 1): ["https://a.ru/"], ("ткань", 11): ["https://b.ru/"]}


def test_client_errors_are_explained():
    with pytest.raises(ArsenkinError, match="ARSENKIN_TOKEN"):
        ArsenkinClient("")
    with pytest.raises(ArsenkinError, match="не принял токен"):
        client(FakeApi(TOP, first=Resp(401, {}))).top(["x"], [(1, 213)])
    with pytest.raises(ArsenkinError, match="AUTH_ERROR"):
        client(FakeApi(TOP, first=Resp(200, {"code": "AUTH_ERROR", "msg": "token is revoked"}))).top(["x"], [(1, 213)])
    with pytest.raises(ArsenkinError, match="error"):
        client(FakeApi(TOP, statuses=["error"])).top(["x"], [(1, 213)])
    api = FakeApi(TOP, first=Resp(429, {}))  # лимит 30 запросов в минуту — подождать и повторить
    assert client(api).top(["оксфорд 600d", "ткань пвх"], [(1, 213), (11, 1)])
    assert [c[0] for c in api.calls][:2] == ["set", "set"]


def test_highlights_and_clusters_are_parsed():
    hl = {"result": {"result": {"оксфорд": [{"position": 1, "highlights": ["Оксфорд", "ткань оксфорд"]},
                                             {"position": 2, "bold": ["оксфорд", "600D"]}]}}}
    assert arsenkin.parse_highlights(hl, ["оксфорд"])["оксфорд"][:2] == ["оксфорд", "ткань оксфорд"]
    cl = {"result": {"clustering": {"clustered": {"оксфорд 600d": {"words": {"оксфорд 600d": {"ws": 900, "main": True},
                                                                             "ткань оксфорд 600": {"ws": 300}},
                                                                   "topurl": "https://oldos.ru/oxford/"}},
                                    "single": {"тарпаулин": {"ws": 500}}}}}
    clusters = arsenkin.parse_clusters(cl)
    assert clusters[0].name == "оксфорд 600d" and clusters[0].phrases[0] == ("оксфорд 600d", 900, True)
    assert clusters[1].phrases == [("тарпаулин", 500, True)]
    with pytest.raises(ArsenkinError):
        arsenkin.parse_clusters({"result": {}})


def test_assistant_uses_serp():
    top = [{"position": i, "url": u, "domain": arsenkin.domain(u), "kind": serp.kind_of(arsenkin.domain(u))}
           for i, u in enumerate(["https://ozon.ru/a", "https://wildberries.ru/b", "https://market.yandex.ru/c",
                                  "https://tkani-plus.ru/d", "https://oldos.ru/e"], 1)]
    k = Key("оксфорд 600d", "оксфорд 600d", in_semantics=True, serp={
        "yandex": {"position": 5, "url": "https://oldos.ru/e", "date": date(2026, 11, 23), "depth": 20, "region": 213, "top": top},
        "highlights": {"words": ["оксфорд", "600d", "водоотталкивающая"], "date": date(2026, 11, 23)}})
    snap = Snapshot("https:oldos.ru:443", "oldos.ru", None, None, {k.norm: k}, competitor_domains={"tkani-plus.ru": "Ткани Плюс"})
    assert k.position == 5.0  # показов Вебмастера нет — точное место из выдачи
    text = seo._serp_observed(snap, k)
    assert "выдача Яндекса 23.11 (Arsenkin): место 5" in text and "маркетплейсов 3" in text and "Ткани Плюс" in text
    step = seo.serp_step(k, snap)
    assert "https://ozon.ru/a, https://wildberries.ru/b, https://market.yandex.ru/c" in step and "карточка на маркетплейсе" in step
    assert "водоотталкивающая" in seo.highlight_step(k)[0]
    absent = Key("ткань пвх", "ткань пвх", in_semantics=True,
                 serp={"yandex": {"position": None, "url": None, "date": date(2026, 11, 23), "depth": 20, "region": 213, "top": []}})
    assert absent.position is None and seo.lane_of(absent) == "gap"


@needs_db
def test_serp_storage_visibility_and_requests():
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        host = "https:oldos.ru:443"
        conn.execute("INSERT INTO seo_focus (host_id, norm, phrase) VALUES (%s, 'ткань пвх', 'Ткань ПВХ')", (host,))
        conn.execute("INSERT INTO semantic_keywords (norm, phrase, frequency) VALUES ('оксфорд 600d', 'оксфорд 600d', 900), "
                     "('ткань пвх', 'ткань пвх', 100), ('флис', 'флис', 50)")
        assert serp.choose_keys(conn, host, 2) == ["Ткань ПВХ", "оксфорд 600d"]  # сначала продвигаемые
        engines = serp.engines_of(213, 1011969)
        before = {("оксфорд 600d", 1): ["https://tkani.ru/c", "https://x.ru/", "https://oldos.ru/catalog/oxford/"],
                  ("ткань пвх", 1): ["https://tkani.ru/x"], ("оксфорд 600d", 11): ["https://oldos.ru/catalog/oxford/"],
                  ("ткань пвх", 11): []}
        serp.save_top(conn, before, engines, 20, date(2026, 11, 16))
        api = FakeApi(TOP)
        assert serp.run_top(conn, client(api), ["оксфорд 600d", "ткань пвх"], engines, 20, date(2026, 11, 23),
                            log=lambda _: None) == 8
        latest = serp.latest(conn, "oldos.ru")
        assert latest["оксфорд 600d"]["yandex"]["position"] == 2 and latest["оксфорд 600d"]["google"]["position"] == 1
        assert latest["ткань пвх"]["yandex"]["position"] is None and latest["ткань пвх"]["google"]["top"] == []
        st = serp.status(conn, "oldos.ru")["yandex"]
        assert (st["checked"], st["top3"], st["absent"]) == (2, 1, 1)
        domains = {d["domain"]: d for d in serp.top_domains(conn)}
        assert domains["tkani.ru"]["in_top"] == 2 and domains["tkani.ru"]["in_top_prev"] == 2
        assert domains["ozon.ru"]["kind"] == "marketplace"
        vis = serp.visibility(conn, ["tkani.ru"])["tkani.ru"]
        assert (vis["top10"], vis["top10_prev"]) == (2, 2)
        assert serp.top10_count(conn, "oldos.ru", "yandex", date(2026, 10, 1), date(2026, 12, 31), 3) == 1
        # по ключу «оксфорд»: 16.11 — 3-е место, 23.11 — 2-е
        assert serp.positions_between(conn, "oldos.ru", "оксфорд 600d", date(2026, 11, 1), date(2026, 11, 30)) == 2.5
        # кнопки: подсветки и кластеризация; ошибка одной задачи не мешает другой
        assert serp.request(conn, "highlights") and not serp.request(conn, "highlights")
        assert serp.request(conn, "clustering")
        hl_api = FakeApi({"result": {"result": {"Ткань ПВХ": [{"highlights": ["ПВХ"]}]}}})
        assert serp.process(conn, client(hl_api), host, 10, 20, 213, 0, date(2026, 11, 24), log=lambda _: None) == 2
        log = {r["kind"]: r for r in serp.requests_log(conn)}
        assert log["highlights"]["result"] == "подсветки по 1 ключам" and log["clustering"]["error"]
        assert serp.latest(conn, "oldos.ru")["ткань пвх"]["highlights"]["words"] == ["пвх"]
        assert serp.pending(conn) == []
