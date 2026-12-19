"""运行期默认配置的读路径：写侧换引用之后，取用点必须在用的时候读模块属性。

钉两件事：
① 保存写进一个可辨识的新值 → ``api/main.py`` 装配请求配置那条读路径拿到新值，不是导入时绑定的旧对象；
   系统层在这里被置空，就是为了不让「装配时再取一遍库」把这条读路径遮掉；
② 那个「导入时绑下来」的旧对象本身仍原样不动，退回旧写法时这条用例必须判红。
"""

from __future__ import annotations

import pytest

from admin_billing_fixture import billing_engine  # noqa: F401 - 夹具在同名模块里复用
from fusion import db as fusion_db
from fusion.config import registry

SENTINEL = "b7fix49-quick"


@pytest.fixture
def model_engine(billing_engine):  # noqa: F811 - 依赖上面导入的同名夹具
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def test_the_api_read_path_sees_the_value_written_by_sync_runtime_defaults(model_engine, monkeypatch):
    """存进一个新值之后，装配请求配置拿到新值；导入时绑下来的旧对象仍是旧值。"""
    from tradingagents import default_config
    from api import main as api_main

    # 快照一份给测试收尾还原，顺便当作「导入时绑定」的旧对象：它必须原样不动
    monkeypatch.setattr(default_config, "DEFAULT_CONFIG", dict(default_config.DEFAULT_CONFIG))
    bound_at_import = default_config.DEFAULT_CONFIG
    assert bound_at_import["quick_think_llm"] != SENTINEL  # 新值得可辨识，别和原值撞上

    monkeypatch.setattr(
        registry,
        "model_runtime_layer",
        lambda engine=None, skip_key=False: {"quick_think_llm": SENTINEL},
    )
    # 系统层置空：模型名只可能从默认配置那一份带进来，库里的值不许把这条读路径遮掉
    monkeypatch.setattr(api_main, "_system_model_layer", lambda *args, **kwargs: {})
    registry.sync_runtime_defaults(model_engine)

    config = api_main._build_runtime_config({})
    assert config["quick_think_llm"] == SENTINEL, "读路径还在用导入时绑定的旧对象"
    # 旧对象没被顺手改掉，也不会被当成新值
    assert bound_at_import["quick_think_llm"] != SENTINEL


def test_the_api_module_holds_no_import_time_copy_of_the_defaults():
    """``api/main.py`` 里不许再出现「导入时把 DEFAULT_CONFIG 绑成模块名」的写法。"""
    import pathlib

    source = pathlib.Path(__file__).resolve().parents[2].joinpath("api/main.py").read_text(encoding="utf-8")
    assert "from tradingagents.default_config import DEFAULT_CONFIG" not in source
    assert "deepcopy(tradingagents_default_config.DEFAULT_CONFIG)" in source
