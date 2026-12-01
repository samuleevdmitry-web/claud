"""Стратегия: стартовое содержание, факт по кварталам из данных, правка, удаление с возвратом, KPI."""

import os
from datetime import date

import pytest

from analytics import db, strategy

TEST_DATABASE_URL = os.environ.get("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not TEST_DATABASE_URL, reason="TEST_DATABASE_URL не задан")


def test_targets_and_kpi_score():
    assert strategy.target_value("+15%", 200) == pytest.approx(230)
    assert strategy.target_value("-10%", 200) == pytest.approx(180)
    assert strategy.target_value("1 200", None) == 1200 and strategy.target_value("+15%", None) is None
    assert strategy.done_value("1") == 1 and strategy.done_value("50%") == 0.5 and strategy.done_value("") is None
    blocks = [{"body": {"weight": "60"}, "rows": [{"body": {"weight": "30", "done": "1"}}, {"body": {"weight": "30", "done": "0"}}]},
              {"body": {"weight": "40"}, "rows": [{"body": {"weight": "40", "done": "50%"}}]}]
    total = strategy.kpi_summary(blocks)
    assert total["weight"] == 100 and total["score"] == pytest.approx(60 * 0.5 + 40 * 0.5)
    assert strategy.quarter_range(2027, "q4") == (date(2027, 10, 1), date(2027, 12, 31))


@needs_db
def test_seed_edit_and_quarter_facts():
    with db.connect(TEST_DATABASE_URL) as conn:
        conn.execute("DROP SCHEMA public CASCADE; CREATE SCHEMA public;")
        db.apply_schema(conn)
        assert strategy.seed(conn, 2027) and not strategy.seed(conn, 2027)  # только один раз
        # дополнение: цели по задачам WEEEK — в канал «Сайт и B2B-портал», тоже один раз
        assert strategy.seed_addons(conn, 2027) == ["weeek_dev", "smm"] and strategy.seed_addons(conn, 2027) == []
        items = strategy.items(conn, 2027)
        site = next(i for i in items if i["kind"] == "channel" and i["title"].startswith("Сайт и B2B-портал"))
        dev_goals = [i["body"]["metric"] for i in items if i["kind"] == "metric" and i["parent_id"] == site["item_id"]
                     and i["body"]["metric"].startswith("dev_")]
        assert dev_goals == ["dev_done", "dev_bugs_done", "dev_lead_days", "dev_open_end"]
        assert next(i for i in items if i["body"].get("metric") == "dev_lead_days")["body"]["direction"] == "down"
        kinds = {k: sum(1 for i in items if i["kind"] == k) for k in strategy.KINDS}
        assert kinds["goal"] >= 4 and kinds["channel"] >= 8 and kinds["kpi_block"] >= 4 and kinds["metric"] >= 15
        sales = next(i for i in items if i["kind"] == "channel" and i["title"].startswith("Продажи"))
        orders = next(i for i in items if i["kind"] == "metric" and i["parent_id"] == sales["item_id"]
                      and i["body"]["metric"] == "orders")
        # заказы 1С: I кв. 2026 — 100, I кв. 2027 — 120; план «+10%» к тому же кварталу прошлого года
        conn.cursor().executemany("INSERT INTO orders_1c (order_no, order_date, amount, status) VALUES (%s, %s, %s, %s)",
                                  [(f"A{i}", date(2026, 2, 1), 1000, "Закрыт") for i in range(100)]
                                  + [(f"B{i}", date(2027, 2, 1), 1000, "Закрыт") for i in range(120)]
                                  + [("C1", date(2027, 2, 1), 1000, "Отменён")])
        (row,) = strategy.metric_rows(conn, 2027, [orders], {}, date(2027, 5, 10))
        q1, q2 = row["quarters"][0], row["quarters"][1]
        assert (q1["base"], q1["plan"], q1["fact"]) == (100, pytest.approx(110), 120)
        assert q1["pct"] == pytest.approx(120 / 110 * 100) and not q1["running"]
        assert q2["running"] and row["quarters"][3]["future"]
        # правка, своё поле, удаление с возвратом
        assert strategy.save(conn, sales["item_id"], {"title": "Продажи", "goal": "Новая цель", "unknown": "x"})
        field = strategy.add(conn, 2027, "field", "Бюджет", sales["item_id"], {"value": "1 млн"})
        strategy.delete(conn, sales["item_id"])
        alive = {i["item_id"] for i in strategy.items(conn, 2027)}
        assert sales["item_id"] not in alive and field not in alive
        strategy.delete(conn, sales["item_id"], restore=True)
        back = next(i for i in strategy.items(conn, 2027) if i["item_id"] == sales["item_id"])
        assert back["body"]["goal"] == "Новая цель" and "unknown" not in back["body"]
        # KPI II квартала — копия I квартала, без отметок о выполнении
        assert strategy.copy_period(conn, 2027, "q1", "q2") > 0
        q2_blocks = [i for i in strategy.items(conn, 2027) if i["kind"] == "kpi_block" and i["body"]["period"] == "q2"]
        assert len(q2_blocks) == len([i for i in strategy.items(conn, 2027)
                                      if i["kind"] == "kpi_block" and i["body"]["period"] == "q1"])
        with pytest.raises(ValueError):
            strategy.add(conn, 2027, "kpi_item", "без блока", None)
