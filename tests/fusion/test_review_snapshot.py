"""复盘快照：先进先出配对、只读业务事实、重跑覆盖与逐笔可回溯。"""

from __future__ import annotations

import pytest

from sqlalchemy import inspect

from fusion.review import snapshot

import review_data


def _cases(engine):
    return snapshot.closed_trades("u1", "2026-09-01", "2026-09-30", engine=engine)


def test_closed_trades_match_hand_computed_readings(review_engine):
    review_data.seed_script(review_engine)
    rows = _cases(review_engine)
    payload = snapshot.evaluate(rows)
    stats = payload["metrics"]
    assert stats["trade_count"] == 5
    assert stats["win_count"] == 3
    assert stats["win_rate"] == 60.0
    assert stats["avg_return_pct"] == 4.0
    assert stats["profit_loss_ratio"] == 0.9333
    assert stats["max_win"] == 400.0
    assert stats["max_loss"] == -300.0
    assert stats["avg_holding_days"] == 4.2
    assert payload["unmatched_count"] == 1
    assert payload["accounts"] == {"sim": 5, "live": 0}


def test_weighted_cost_across_two_lots(review_engine):
    review_data.add_trade(review_engine, "600000", "buy", 100, 10.0, "2026-09-01")
    review_data.add_trade(review_engine, "600000", "buy", 100, 20.0, "2026-09-02")
    review_data.add_trade(review_engine, "600000", "sell", 200, 18.0, "2026-09-05")
    row = _cases(review_engine)[0]
    assert row["cost_price"] == 15.0
    assert row["return_pct"] == 20.0
    assert row["holding_days"] == 4


def test_sell_without_matching_buy_is_not_priced(review_engine):
    review_data.add_trade(review_engine, "512880", "sell", 1000, 1.05, "2026-09-09")
    row = _cases(review_engine)[0]
    assert row["matched"] is False
    assert row["return_pct"] is None
    assert snapshot.evaluate([row])["metrics"]["trade_count"] == 0


def test_run_writes_snapshot_and_attribution(review_engine):
    review_data.seed_script(review_engine)
    result = snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert result["status"] == "success"
    assert result["trade_count"] == 5
    assert result["attribution_count"] == 6
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["persisted"] is True
    assert body["snapshot_id"] == result["snapshot_id"]
    assert body["groups"]["strategy"]
    assert body["groups"]["analyst"]
    assert body["groups"]["market_phase"][0]["label"] == "未识别"
    assert "样本不足" not in body["summary"]


def test_rerun_replaces_instead_of_appending(review_engine):
    review_data.seed_script(review_engine)
    first = snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    second = snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert first["snapshot_id"] != second["snapshot_id"]
    rows = snapshot.db.fetch_all(
        "SELECT scope, COUNT(*) AS total FROM fusion_review_snapshot GROUP BY scope",
        engine=review_engine,
    )
    counts = {row["scope"]: row["total"] for row in rows}
    assert counts["all"] == 1
    assert counts["strategy"] == 1
    assert counts["analyst"] == 3
    assert counts["market_phase"] == 1
    left = snapshot.attributions("u1", engine=review_engine)
    assert left["count"] == 6
    assert {item["verdict"] for item in left["items"]} <= {"right", "wrong", "partial", "unknown"}


def test_review_never_writes_business_tables(review_engine):
    review_data.seed_script(review_engine)
    before = snapshot.db.fetch_all(
        "SELECT * FROM fusion_trade_log ORDER BY id", engine=review_engine
    )
    snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    after = snapshot.db.fetch_all(
        "SELECT * FROM fusion_trade_log ORDER BY id", engine=review_engine
    )
    assert before == after


def test_attribution_points_back_to_concrete_orders(review_engine):
    sold = review_data.seed_script(review_engine)
    snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    items = snapshot.attributions("u1", engine=review_engine)["items"]
    assert {item["trade_id"] for item in items} == set(sold.values())
    assert any(item["report_id"] == "r-600519" for item in items)
    assert any(item["report_id"] is None for item in items)


def test_summary_computes_live_when_no_snapshot(review_engine):
    review_data.seed_script(review_engine)
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["persisted"] is False
    assert body["snapshot_id"] is None
    assert body["metrics"]["trade_count"] == 5
    assert body["definitions"]["win_rate"]["label"] == "胜率"


def test_summary_switches_to_small_sample_note(review_engine):
    review_data.add_trade(review_engine, "600519", "buy", 100, 10.0, "2026-09-01")
    review_data.add_trade(review_engine, "600519", "sell", 100, 12.0, "2026-09-03")
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["sample_sufficient"] is False
    assert "只出指标、不出结论" in body["summary"]


def test_summary_marks_empty_when_no_closed_trades(review_engine):
    """空区间：状态标 empty 并给说明，笔数为 0，算不出来的指标留空而不是填 0。"""
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["status"] == "empty"
    assert body["trade_count"] == 0
    assert body["win_count"] == 0
    assert body["note"] == snapshot.EMPTY_TRADES_NOTE
    assert body["metrics"]["win_rate"] is None
    assert body["metrics"]["avg_return_pct"] is None
    assert body["metrics"]["profit_loss_ratio"] is None
    assert body["persisted"] is False
    assert body["snapshot_id"] is None


def test_empty_summary_note_shares_feedback_wording(review_engine):
    """总览与反哺建议在空区间上用同一句话，两处口径不各写一套。"""
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    advice = snapshot.feedback("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert advice["status"] == "empty"
    assert body["note"] == advice["note"] == snapshot.EMPTY_TRADES_NOTE


def test_summary_stays_success_when_trades_exist(review_engine):
    """有成交时仍是 success，空值分支不得把有数据的情况一起改成 empty。"""
    review_data.seed_script(review_engine)
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["status"] == "success"
    assert body["trade_count"] == 5
    assert body["metrics"]["win_rate"] == 60.0
    assert "note" not in body


def _stored_snapshots(engine):
    """库里落下的 ``scope='all'`` 快照行，按编号升序；用来确认走的是哪条分支。"""
    snapshot.ensure_schema(engine=engine)
    return snapshot.db.fetch_all(
        "SELECT id, trade_count FROM fusion_review_snapshot WHERE scope = 'all' ORDER BY id",
        engine=engine,
    )


def test_summary_reads_snapshot_as_empty_when_run_stored_no_trades(review_engine):
    """端到端：0 成交也照常落快照，之后读快照这一路同样要标 empty。

    走完 run → summary 的完整链路：手里那条快照的 trade_count 为 0，读它就得是空态，
    但快照确实存在过，编号照常给回来。
    """
    ran = snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    stored = _stored_snapshots(review_engine)
    assert len(stored) == 1
    assert stored[0]["trade_count"] == 0
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["status"] == "empty"
    assert body["note"] == snapshot.EMPTY_TRADES_NOTE
    assert body["trade_count"] == 0
    assert body["win_count"] == 0
    assert body["persisted"] is True
    assert body["snapshot_id"] == ran["snapshot_id"]
    assert body["snapshot_id"] is not None


def test_summary_reads_snapshot_as_success_when_trades_exist(review_engine):
    """同一快照分支不得一刀切成 empty：有成交的快照读回来仍是 success。"""
    review_data.seed_script(review_engine)
    ran = snapshot.run("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["persisted"] is True
    assert body["snapshot_id"] == ran["snapshot_id"]
    assert body["status"] == "success"
    assert body["trade_count"] == 5
    assert body["metrics"]["win_rate"] == 60.0
    assert "note" not in body


def test_summary_marks_empty_live_when_no_snapshot_stored(review_engine):
    """现算分支回归：没有快照、也没有成交时仍是 empty 并带同一句说明。"""
    assert _stored_snapshots(review_engine) == []
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["status"] == "empty"
    assert body["note"] == snapshot.EMPTY_TRADES_NOTE
    assert body["persisted"] is False
    assert body["snapshot_id"] is None


def test_summary_stays_success_live_when_no_snapshot_stored(review_engine):
    """现算分支回归：没有快照但有成交时是 success，返回体里不多出 note。"""
    review_data.seed_script(review_engine)
    assert _stored_snapshots(review_engine) == []
    body = snapshot.summary("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["status"] == "success"
    assert body["trade_count"] == 5
    assert body["persisted"] is False
    assert "note" not in body


def test_reversed_range_is_rejected(review_engine):
    with pytest.raises(ValueError):
        snapshot.run("u1", "2026-09-30", "2026-09-01", engine=review_engine)


def test_unknown_scope_is_rejected(review_engine):
    with pytest.raises(ValueError):
        snapshot.run("u1", "2026-09-01", "2026-09-30", scope="symbol", engine=review_engine)


def test_trade_trail_marks_open_buys(review_engine):
    review_data.seed_script(review_engine)
    trail = snapshot.trade_trail(
        "u1", "2026-09-01", "2026-09-30", include_open=True, engine=review_engine
    )
    assert trail["total"] == 11
    assert sum(1 for item in trail["items"] if not item["closed"]) == 5
    closed = [item for item in trail["items"] if item["closed"]]
    assert all(item["verdict_label"] in ("命中", "未命中", "部分命中", "无法归因") for item in closed)


def test_feedback_only_suggests(review_engine):
    review_data.seed_script(review_engine)
    body = snapshot.feedback("u1", "2026-09-01", "2026-09-30", engine=review_engine)
    assert body["applied"] is False
    assert body["status"] == "success"
    assert body["suggestions"] == [] or all(
        item["action"] in ("raise", "lower", "filter") for item in body["suggestions"]
    )
    assert "fusion_config" not in inspect(review_engine).get_table_names()
