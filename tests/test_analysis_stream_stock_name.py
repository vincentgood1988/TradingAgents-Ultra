"""分析流报告事件带股票名：可查到时用中文名，查不到退回代码。"""

from unittest.mock import patch


def _emit_report_events(tracker):
    from api import main as main_mod

    events = []
    with patch.object(
        main_mod,
        "_emit_job_event",
        side_effect=lambda job_id, event, data: events.append((event, data)),
    ):
        tracker._emit_report_chunked("job-1", "market_report", "第一段\n\n第二段")
    return events


def test_report_chunk_events_carry_cached_stock_name():
    from api import main as main_mod

    original_map = main_mod._cn_stock_map
    original_reverse = main_mod._cn_stock_reverse_map
    try:
        main_mod._cn_stock_map = {"大悦城": "000031.SZ"}
        main_mod._cn_stock_reverse_map = {"000031.SZ": "大悦城"}

        name = main_mod._resolve_stock_display_name("000031.SZ")
        assert name == "大悦城"

        tracker = main_mod.AgentProgressTracker([], "job-1", name=name)
        events = _emit_report_events(tracker)

        assert events
        assert all(event == "agent.report.chunk" for event, _ in events)
        assert all(data["name"] == "大悦城" for _, data in events)
        assert [data["is_complete"] for _, data in events] == [False, False, True]
    finally:
        main_mod._cn_stock_map = original_map
        main_mod._cn_stock_reverse_map = original_reverse


def test_report_chunk_events_fall_back_to_symbol():
    from api import main as main_mod

    original_map = main_mod._cn_stock_map
    original_reverse = main_mod._cn_stock_reverse_map
    try:
        main_mod._cn_stock_map = {"大悦城": "000031.SZ"}
        main_mod._cn_stock_reverse_map = {"000031.SZ": "大悦城"}

        name = main_mod._resolve_stock_display_name("688999.SH")
        assert name == "688999.SH"

        tracker = main_mod.AgentProgressTracker([], "job-1", name=name)
        events = _emit_report_events(tracker)

        assert events
        assert all(data["name"] == "688999.SH" for _, data in events)
    finally:
        main_mod._cn_stock_map = original_map
        main_mod._cn_stock_reverse_map = original_reverse
