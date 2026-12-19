"""全项目唯一取数链配置项单测：注册表登记、候选同源、空值回出厂链、运营端下发清单。

本文件只测「配置登记 + 页面下发」，不碰任何业务取数路径：全局链用例把进程级配置快照
换成固定取值，不读库、不读环境；运营端用例只读分组的静态声明与注册表元数据，不连库。
"""

from __future__ import annotations

from admin import sysconfig
from fusion.adapters.chain import CHAIN_ORDER, FACTORY_CHAIN, global_chain
from fusion.config import loader as config_loader
from fusion.config.loader import FusionConfig
from fusion.config.registry import CONFIG_ITEMS, DATA_CHAIN_KEY, DATA_CHAIN_OPTIONS


def _pin_config(monkeypatch, **values):
    """把进程级配置快照换成固定取值，避开真实环境与库里的覆盖层。"""
    config = FusionConfig({key: str(value) for key, value in values.items()})
    monkeypatch.setattr(config_loader, "_CONFIG_CACHE", config)
    return config


# ---------------------------------------------------------------------------
# 一、注册表登记
# ---------------------------------------------------------------------------

def test_registry_declares_the_global_chain_item():
    assert DATA_CHAIN_KEY == "FUSION_DATA_CHAIN"
    spec = CONFIG_ITEMS[DATA_CHAIN_KEY]
    assert spec["type"] == "multiselect"
    assert spec["default"] == ""
    assert spec["group"] == "suppliers"


def test_options_are_the_ten_positions_plus_the_factory_sources():
    assert tuple(DATA_CHAIN_OPTIONS) == tuple(CHAIN_ORDER) + tuple(FACTORY_CHAIN)
    assert CONFIG_ITEMS[DATA_CHAIN_KEY]["options"] is DATA_CHAIN_OPTIONS


# ---------------------------------------------------------------------------
# 二、全局链解析：未配置 / 空串都回出厂链，配了就按配置
# ---------------------------------------------------------------------------

def test_global_chain_unconfigured_returns_factory(monkeypatch):
    _pin_config(monkeypatch)
    assert global_chain() == FACTORY_CHAIN


def test_global_chain_empty_string_returns_factory(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="")
    assert global_chain() == FACTORY_CHAIN


def test_global_chain_configured_subset_follows_the_saved_order(monkeypatch):
    _pin_config(monkeypatch, FUSION_DATA_CHAIN="sina,eastmoney")
    assert global_chain() == ("sina", "eastmoney")


# ---------------------------------------------------------------------------
# 三、运营端：suppliers 分区多一张唯一链卡，三张旧卡只留业务参数
# ---------------------------------------------------------------------------

def _supplier_cards():
    return sorted(
        (group for group in sysconfig.GROUPS if group["section"] == "suppliers"),
        key=lambda group: group["order"],
    )


def test_suppliers_section_has_one_global_chain_card():
    card = sysconfig.group_spec("data_chain")
    assert card["label"] == "数据源降级链"
    assert card["kind"] == "datasource"
    assert card["section"] == "suppliers"
    assert card["keys"] == (DATA_CHAIN_KEY,)
    assert [group["key"] for group in _supplier_cards()] == [
        "data_chain",
        "longhubang",
        "sector",
        "macro",
    ]


def test_global_chain_card_sends_the_positions_and_factory_sources_as_options():
    item = sysconfig.item_spec(DATA_CHAIN_KEY)
    assert item["type"] == "multiselect"
    assert [option["value"] for option in item["options"]] == list(DATA_CHAIN_OPTIONS)


def test_legacy_supplier_cards_keep_only_their_business_parameters():
    assert sysconfig.group_spec("longhubang")["keys"] == ("FUSION_LONGHUBANG_TOP_N",)
    assert sysconfig.group_spec("sector")["keys"] == ("FUSION_SECTOR_TOP_N",)
    assert sysconfig.group_spec("macro")["keys"] == ("FUSION_MACRO_STALE_DAYS",)
