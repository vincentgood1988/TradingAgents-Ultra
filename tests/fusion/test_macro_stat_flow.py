"""W3 宏观增强：底座数据流只产上下文，不改既有分析逻辑。"""

from __future__ import annotations

from pathlib import Path

from fusion import db as fusion_db
from fusion.macro import nbs_api, snapshot
from tradingagents.dataflows.fusion import macro_stat_flow


def test_format_context_prefixes_header_once():
    payload = snapshot.compose(series=nbs_api.demo_series(), demo=True)
    text = macro_stat_flow.format_cycle_context(payload)
    assert text.startswith(macro_stat_flow.CONTEXT_HEADER)
    assert text.count(macro_stat_flow.CONTEXT_HEADER) == 1
    assert "投资时钟：复苏" in text


def test_format_context_handles_empty_snapshot():
    assert macro_stat_flow.format_cycle_context({}) == ""


def test_load_context_reads_snapshot_store(macro_engine):
    payload = snapshot.compose(series=nbs_api.demo_series(), demo=True)
    snapshot.record(payload, engine=macro_engine)
    previous = fusion_db.get_engine()
    fusion_db.set_engine(macro_engine)
    try:
        text = macro_stat_flow.load_cycle_context()
        assert "康波长波：萧条末期" in text
        assert macro_stat_flow.cycle_snapshot()["clock_quadrant"] == "复苏"
    finally:
        fusion_db.set_engine(previous)


def test_load_context_without_snapshot_is_empty(macro_engine):
    previous = fusion_db.get_engine()
    fusion_db.set_engine(macro_engine)
    try:
        assert macro_stat_flow.load_cycle_context() == ""
        assert macro_stat_flow.cycle_snapshot() == {}
    finally:
        fusion_db.set_engine(previous)


def test_flow_module_keeps_static_imports_out_of_base_namespace():
    source = Path(macro_stat_flow.__file__).read_text(encoding="utf-8")
    assert "from fusion" not in source
    assert "import fusion" not in source


def test_macro_analyst_is_untouched_by_flow():
    source = Path(macro_stat_flow.__file__).read_text(encoding="utf-8")
    assert "macro_analyst" in source
    assert "prompt" in source
