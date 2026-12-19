"""配置注册表：声明式默认值、掩码回传、覆盖层读写与运行期取值顺序。"""

from __future__ import annotations

import pytest

from fusion.config import get_config, loader, registry, reload_config

#: 出厂关闭的高危项（§13.2）：自动执行，运营端入口保留、可随时打开。
#: 实盘交易通道按 Boss 2026-11-22 裁定改为出厂开启，不再列入高危关闭项。
HIGH_RISK_SWITCHES = ("FUSION_AUTO_EXECUTE",)


def test_every_item_declares_type_and_default():
    assert registry.CONFIG_ITEMS
    assert all("default" in spec and "type" in spec for spec in registry.CONFIG_ITEMS.values())
    for spec in registry.CONFIG_ITEMS.values():
        assert spec["type"] in {"text", "password", "boolean", "integer", "number", "select", "multiselect"}
        assert spec["group"] in {group["key"] for group in registry.GROUPS}
        assert spec["description"]


def test_switch_defaults_keep_all_eight_on_except_auto_execute():
    """8 个功能开关未配置即开启；仅自动执行（高危项）出厂关闭；实采开关仍全开。"""
    switches = [key for key, spec in registry.CONFIG_ITEMS.items() if key.startswith("FUSION_ENABLE_")]
    assert len(switches) == 8
    for key in switches:
        assert registry.CONFIG_ITEMS[key]["default"] is (key not in HIGH_RISK_SWITCHES), key
        assert registry.CONFIG_ITEMS[key]["frontend_visible"] is False, key
    assert registry.CONFIG_ITEMS["FUSION_AUTO_EXECUTE"]["default"] is False
    assert registry.CONFIG_ITEMS["FUSION_AUTO_EXECUTE"]["frontend_visible"] is False
    # 出厂关闭不等于没有入口：自动执行仍在 switches 组里，且不是只读项
    for key in HIGH_RISK_SWITCHES:
        spec = registry.CONFIG_ITEMS[key]
        assert spec["group"] == "switches", key
        assert spec["type"] == "boolean", key
        assert spec.get("readonly", False) is False, key
        assert "关闭" in spec["description"], key
    # 实采开关不在 9 个双层键里，但同样默认开启，且对运营端可见（关闭时不发任何外部请求）
    for key in ("FUSION_NEWS_LIVE", "FUSION_SECTOR_LIVE", "FUSION_MARKET_LIVE"):
        assert registry.CONFIG_ITEMS[key]["default"] is True, key
        assert registry.CONFIG_ITEMS[key]["frontend_visible"] is True, key
    # 资金活跃度实采默认开启（Boss 2026-11-07 定稿）：控制台的资金活跃度由定时任务取数，
    # 开关默认关着就永远只有「暂无数据」一种读数。
    assert registry.CONFIG_ITEMS["FUSION_ACTIVITY_LIVE"]["default"] is True
    assert registry.CONFIG_ITEMS["FUSION_ACTIVITY_LIVE"]["frontend_visible"] is True


def test_high_risk_switch_default_off_in_loader():
    """出厂值口径（§13.2）：自动执行 false，其余 8 个功能开关（含实盘交易）true，运行模式仍 sim。"""
    for key in HIGH_RISK_SWITCHES:
        assert loader.DEFAULT_ENV[key] == "false", key
    for key, value in loader.DEFAULT_ENV.items():
        if key.startswith("FUSION_ENABLE_") and key not in HIGH_RISK_SWITCHES:
            assert value == "true", key
    assert loader.DEFAULT_ENV["FUSION_TRADE_MODE"] == "sim"


def test_registry_defaults_match_loader_defaults():
    for key, spec in registry.CONFIG_ITEMS.items():
        if spec["group"] == "model" or key not in loader.DEFAULT_ENV:
            continue
        expected = loader.DEFAULT_ENV[key]
        actual = spec["default"]
        if isinstance(actual, bool):
            assert expected == ("true" if actual else "false"), key
        elif isinstance(actual, float):
            assert float(expected) == actual, key
        else:
            assert str(actual) == expected, key


def test_sensitive_items_are_flagged_and_masked_in_describe():
    secrets = [key for key, spec in registry.CONFIG_ITEMS.items() if spec["secret"]]
    assert "FUSION_TUSHARE_TOKEN" in secrets and "TA_API_KEY" in secrets
    groups = registry.describe(include_admin=True)
    flat = {item["key"]: item for group in groups for item in group["items"]}
    assert flat["FUSION_TUSHARE_TOKEN"]["value"] == ""
    assert registry.MASK == "••••••••"


def test_secret_value_never_returns_plaintext():
    registry.save_overrides({"FUSION_TUSHARE_TOKEN": "t" * 24})
    groups = registry.describe(include_admin=True)
    flat = {item["key"]: item for group in groups for item in group["items"]}
    assert flat["FUSION_TUSHARE_TOKEN"]["value"] == registry.MASK
    assert flat["FUSION_TUSHARE_TOKEN"]["configured"] is True
    assert "t" * 24 not in str(groups)
    # 用户端视图里连键名都不出现：打码之外再加一条「不下发」的强断言。
    user_keys = {item["key"] for group in registry.describe() for item in group["items"]}
    assert "FUSION_TUSHARE_TOKEN" not in user_keys


def test_overrides_roundtrip_and_clear():
    assert registry.load_overrides() == {}
    saved = registry.save_overrides({"FUSION_MARKET_ARBR_PERIOD": "40", "FUSION_ENABLE_SECTOR": "true"})
    assert saved == 2
    overrides = registry.load_overrides()
    assert overrides["FUSION_MARKET_ARBR_PERIOD"] == "40"
    assert overrides["FUSION_ENABLE_SECTOR"] == "true"
    assert registry.latest_updated_at()
    values = registry.resolve()
    assert values["FUSION_MARKET_ARBR_PERIOD"] == 40
    assert values["FUSION_ENABLE_SECTOR"] is True
    assert registry.clear_overrides() == 2
    assert registry.load_overrides() == {}


def test_env_does_not_override_database_layer(monkeypatch):
    """环境变量只对凭据键生效：普通配置项以数据库覆盖层为准（.env 只放密钥与基础设施）。"""
    registry.save_overrides({"FUSION_MONITOR_INTERVAL_SEC": "120"})
    assert registry.resolve()["FUSION_MONITOR_INTERVAL_SEC"] == 120
    monkeypatch.setenv("FUSION_MONITOR_INTERVAL_SEC", "30")
    assert registry.resolve()["FUSION_MONITOR_INTERVAL_SEC"] == 120


def test_override_layer_reaches_runtime_config(monkeypatch):
    """覆盖层两个方向都要能改变运行期取值；清掉覆盖层后回到「未配置＝开」。"""
    monkeypatch.delenv("FUSION_ENABLE_MACRO", raising=False)
    registry.save_overrides({"FUSION_ENABLE_MACRO": "false"})
    reload_config()
    assert get_config().enabled("macro") is False
    registry.save_overrides({"FUSION_ENABLE_MACRO": "true"})
    reload_config()
    assert get_config().enabled("macro") is True
    registry.clear_overrides()
    reload_config()
    assert get_config().enabled("macro") is True


def test_describe_groups_follow_fixed_order():
    groups = registry.describe()
    assert [group["key"] for group in groups] == ["model", "switches"]
    # 模型接入改为运营端可维护（B7 缺陷 4）：组不再只读，密钥项仍是密文项
    assert groups[0]["readonly"] is False
    model_items = {item["key"]: item for item in groups[0]["items"]}
    assert model_items["TA_API_KEY"]["secret"] is True
    assert model_items["TA_API_KEY"]["readonly"] is False
    # 其余四项同批放开：运营端要能改模型名与 Base URL（缺陷 6）
    assert {key for key, item in model_items.items() if item["readonly"]} == set()
    # 预设厂商的 Base URL 仍只读：由九项预设提供，只有自定义 OpenAI 兼容可手填
    assert registry.editable_base_url("deepseek") is False
    assert registry.editable_base_url(registry.PRESET_CUSTOM) is True
    # 功能开关组：9 个双层开关 + 1 个全局开关（运营端二次验证）+ 6 个实采开关
    assert len(groups[1]["items"]) == 16
    # 运营视图把运营专属各组加回原位，顺序与注册表一致。
    operator = registry.describe(include_admin=True)
    assert [group["key"] for group in operator] == [
        "model",
        "data",
        "notify",
        "trading",
        "suppliers",
        "longhubang",
        "sector",
        "macro",
        "monitor",
        "admin",
        "quota",
        "switches",
    ]
    by_key = {group["key"]: group for group in operator}
    assert [item["key"] for item in by_key["admin"]["items"]] == sorted(registry.ADMIN_ONLY_KEYS)
    assert len(by_key["switches"]["items"]) == 16


def test_catalog_lists_metadata_without_values():
    catalog = registry.catalog()
    assert len(catalog) == len(registry.CONFIG_ITEMS)
    assert all("value" not in entry for entry in catalog)
    assert {entry["key"] for entry in catalog} == set(registry.CONFIG_ITEMS)


def test_unknown_key_lookup_returns_none():
    assert registry.item("FUSION_NOT_EXIST") is None
    assert registry.is_secret("FUSION_NOT_EXIST") is False
    assert registry.mask_value(None) == ""
    assert registry.mask_value("x") == registry.MASK


def test_activity_live_switch_is_registered_and_visible():
    """资金活跃度实采项：开关组、布尔、默认开启、运营端可见，且在配置表单里出现。"""
    spec = registry.CONFIG_ITEMS["FUSION_ACTIVITY_LIVE"]
    assert spec["group"] == "switches"
    assert spec["type"] == "boolean"
    assert spec["default"] is True
    assert spec["frontend_visible"] is True
    assert spec["description"]

    form = {item["key"]: item for group in registry.describe() for item in group["items"]}
    assert form["FUSION_ACTIVITY_LIVE"]["value"] is True
    assert form["FUSION_ACTIVITY_LIVE"]["readonly"] is False


def test_activity_live_appears_in_registry_describe():
    """配置源（``registry.describe``）要带出这一项，运营端才看得见、改得了。

    原读路径 ``/v1/fusion/config`` 已随 I-9 下架（无前端调用，运营端改走
    ``admin/api/config``），改为直接核对同一数据源。
    """
    registry.clear_overrides()
    reload_config()
    flat = {
        item["key"]: item
        for group in registry.describe(include_admin=True)
        for item in group["items"]
    }
    assert "FUSION_ACTIVITY_LIVE" in flat
    assert flat["FUSION_ACTIVITY_LIVE"]["value"] is True
    assert flat["FUSION_ACTIVITY_LIVE"]["readonly"] is False


def test_activity_live_database_value_survives_registration():
    """线上已写库的显式关值必须照旧生效：登记注册表不得覆盖或忽略覆盖层。"""
    assert registry.resolve()["FUSION_ACTIVITY_LIVE"] is True
    registry.save_overrides({"FUSION_ACTIVITY_LIVE": "false"})
    try:
        assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE", False) is False
        assert registry.resolve()["FUSION_ACTIVITY_LIVE"] is False
    finally:
        registry.clear_overrides()
        reload_config()
    assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE", False) is True


def test_activity_live_defaults_on_and_reads_the_stored_off_value():
    """库里没有该行时取内置默认（开启）；库里写了 false 就照读 False。"""
    registry.clear_overrides()
    reload_config()
    assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE", False) is True
    # 未显式传 default 时同样落到内置默认值（开启）：兜底值与注册表同一个口径。
    assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE") is True
    registry.save_overrides({"FUSION_ACTIVITY_LIVE": "false"})
    try:
        assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE", False) is False
        assert registry.resolve()["FUSION_ACTIVITY_LIVE"] is False
    finally:
        registry.clear_overrides()
        reload_config()
    assert get_config(reload=True).get_bool("FUSION_ACTIVITY_LIVE", False) is True


#: 原「注册了但运行期无人读取」的配置键集合：批次 2A 已把九项逐个收口——六项无消费者的
#: 死键删掉，``FUSION_AUTO_FAILOVER`` 接线到取数链、``FUSION_CREDENTIAL_ECHO`` 由运营端
#: ``echo_enabled()`` 消费；最后一项 ``FUSION_MACRO_FORECAST`` 归独立项 I-2，本期（W22）
#: 收口开关状态：标 ``unavailable`` + 写明理由，集合随之清空。集合本身与机制保留。
PENDING_EFFECT_KEYS: tuple[str, ...] = ()


def test_pending_effect_keys_are_empty_after_macro_forecast_handoff():
    """I-2（W22）收口后集合为空：唯一项 ``FUSION_MACRO_FORECAST`` 改标 ``unavailable``，
    不再走「已接线但暂未生效」的 pending 口径。断言钉住 ``frozenset()``，不为空即回归。"""
    assert len(registry.PENDING_EFFECT_KEYS) == 0
    assert set(registry.PENDING_EFFECT_KEYS) == set(PENDING_EFFECT_KEYS)
    assert registry.PENDING_EFFECT_KEYS == frozenset()


def test_macro_forecast_is_unavailable_not_pending():
    """宏观指标预测：本期只收口开关状态——不在 ``PENDING_EFFECT_KEYS``，且 item 标不可配置。

    Boss 2026-11-14 批复（§13.1 D-5①）明确反对「只从 ``PENDING_EFFECT_KEYS`` 删键」，
    要求标 ``unavailable`` 并写明理由；预测算法归二期（``docs/二期需求.md``）。理由文案
    不许谎报「已接线」：本项当前没有任何数据源，故必须标成不可配置。
    """
    assert "FUSION_MACRO_FORECAST" not in registry.PENDING_EFFECT_KEYS
    spec = registry.CONFIG_ITEMS["FUSION_MACRO_FORECAST"]
    assert spec["unavailable"] is True
    assert spec["unavailable_reason"]
    assert "二期" in spec["unavailable_reason"]


def test_every_pending_key_exists_in_config_items():
    """逐个 ``in`` 校验：键名拼错会静默匹配不上，标注就永远不出现。"""
    for key in PENDING_EFFECT_KEYS:
        assert key in registry.CONFIG_ITEMS, key


def test_fetch_timeout_is_not_pending():
    """``FUSION_FETCH_TIMEOUT_SEC`` 已被取数超时真实消费，不许标 pending。"""
    assert "FUSION_FETCH_TIMEOUT_SEC" in registry.CONFIG_ITEMS
    assert "FUSION_FETCH_TIMEOUT_SEC" not in registry.PENDING_EFFECT_KEYS


def test_pending_keys_stay_visible_and_writable():
    """B 方案：pending 项不删、不隐藏、不改只读。"""
    for key in PENDING_EFFECT_KEYS:
        spec = registry.CONFIG_ITEMS[key]
        assert spec.get("frontend_visible", True) is not False, key
        assert not spec.get("readonly"), key
        assert not spec.get("secret"), key


#: 代码一直在读、此前没进注册表的 11 个运行期配置键及其业务分组。
RUNTIME_KEYS = {
    "FUSION_TRADE_MODE": "trading",
    "FUSION_TRADE_MAX_ORDER": "trading",
    "FUSION_TRADE_MAX_DAILY": "trading",
    "FUSION_AUTO_POSITION_SIZE_PCT_MAX": "trading",
    "FUSION_AUTO_DAILY_ORDER_LIMIT": "trading",
    "FUSION_DATA_CHAIN": "suppliers",
    "FUSION_LONGHUBANG_CHAIN": "longhubang",
    "FUSION_LONGHUBANG_TOP_N": "longhubang",
    "FUSION_SECTOR_CHAIN": "sector",
    "FUSION_SECTOR_TOP_N": "sector",
    "FUSION_MACRO_STALE_DAYS": "macro",
    "FUSION_MONITOR_SESSION": "monitor",
}


def test_runtime_keys_are_registered_in_their_business_group():
    """逐键核对：登记在业务分组里、非凭据、可写、运营端可见。"""
    for key, group in RUNTIME_KEYS.items():
        spec = registry.CONFIG_ITEMS[key]
        assert spec["group"] == group, key
        assert spec["secret"] is False, key
        assert spec["readonly"] is False, key
        assert spec["frontend_visible"] is True, key
        assert spec["description"], key


def test_runtime_keys_default_to_the_value_the_loader_already_uses():
    """登记值必须等于读取层既有默认值，否则等于偷偷改运行期口径。"""
    for key in RUNTIME_KEYS:
        assert str(registry.CONFIG_ITEMS[key]["default"]) == loader.DEFAULT_ENV[key], key


def test_empty_chain_defaults_mean_follow_the_builtin_chain():
    """链为空的语义是「沿用内置链」，兜底链是代码级默认，不是配置默认值。"""
    assert registry.CONFIG_ITEMS["FUSION_LONGHUBANG_CHAIN"]["default"] == ""
    assert registry.CONFIG_ITEMS["FUSION_SECTOR_CHAIN"]["default"] == ""


def test_registration_does_not_change_what_the_modules_read():
    """默认输入下各模块读到的值与登记前一致：登记只加元数据，不改读数。"""
    from fusion.longhubang import fetch as lhb_fetch
    from fusion.macro import snapshot as macro_snapshot
    from fusion.monitor import tick
    from fusion.sector import heat as sector_heat
    from fusion.trading import gates

    registry.clear_overrides()
    reload_config()
    state = gates.state_from_config(get_config())
    assert state["mode"] == "sim"
    assert state["max_order"] == 500000.0
    assert state["max_daily"] == 500000.0
    assert state["position_pct_max"] == 20.0
    assert state["daily_order_limit"] == 10
    assert tick.configured_sessions() == loader.DEFAULT_ENV["FUSION_MONITOR_SESSION"]
    assert tick.configured_sessions() == "0915-1130,1300-1500"
    assert macro_snapshot.stale_limit_days() == 30
    assert lhb_fetch.load_top_n() == 20
    assert sector_heat.load_top_n() == 20
    # 链声明为空 → 运行时沿用内置链；登记成兜底链会把「空即沿用」改成硬默认。
    assert lhb_fetch.load_chain() == lhb_fetch.DEFAULT_CHAIN
    assert sector_heat.load_chain() == sector_heat.DEFAULT_CHAIN


def test_sector_chain_and_macro_forecast_are_the_only_unavailable_items():
    """全注册表只有两项标不可配置：板块供应商链（档 B）与宏观指标预测（I-2 · 档 A）。

    板块链（Boss 2026-11-20 拍板）：行情「东财→同花顺→新浪」是 ``heat.BOARD_LOADERS``
    的装配顺序（三源），资金流「东财→同花顺」是 ``heat.FLOW_LOADERS`` 的装配顺序（两源，
    没有新浪）；而取数循环写死 ``("sector_board", "sector_flow")`` 两个槽位、从不读
    chain —— 所以这一项配了也不生效。

    宏观指标预测（Boss 2026-11-14 批复 §13.1 D-5①，I-2）：宏观页当前没有预测数据，预测
    算法归二期；本期只收口开关状态，标不可配置而不删键。

    标注只加这两项的两个字段：类型、默认值、可写标记一律不动，也不把它们塞进
    ``PENDING_EFFECT_KEYS``（那个集合的口径是「已接线但暂未生效」，现已清空）。
    """
    spec = registry.CONFIG_ITEMS["FUSION_SECTOR_CHAIN"]
    assert spec["unavailable"] is True
    assert "东财→同花顺→新浪" in spec["unavailable_reason"]
    assert "不可配置" in spec["unavailable_reason"]
    assert spec["type"] == "text"
    assert spec["default"] == ""
    assert spec["readonly"] is False
    assert "FUSION_SECTOR_CHAIN" not in registry.PENDING_EFFECT_KEYS
    macro = registry.CONFIG_ITEMS["FUSION_MACRO_FORECAST"]
    assert macro["unavailable"] is True
    assert macro["unavailable_reason"]
    assert "FUSION_MACRO_FORECAST" not in registry.PENDING_EFFECT_KEYS
    marked = sorted(key for key, item in registry.CONFIG_ITEMS.items() if item.get("unavailable"))
    assert marked == ["FUSION_MACRO_FORECAST", "FUSION_SECTOR_CHAIN"]


def test_read_path_exposes_unavailable_marker_and_reason():
    """融合配置读路径要带「不可配置」标记与理由，且所有项都带这两个键。

    写路径已按注册表标记拒收（``fusion/config/validate.py``），运营端公开项
    （``admin/sysconfig.py``）也带了这两键；缺的只是 ``_public_item`` 这一处白名单。

    实测口径：``sector`` 组的 ``console`` 是 ``admin``，该项**不下发**用户端视图
    （``describe()`` 只有 model / switches 两组），它出现在 ``describe(include_admin=True)``
    —— 即 ``GET /v1/fusion/config?include_admin=true`` 与 PUT 回包的 items。
    """
    flat = {item["key"]: item for group in registry.describe(include_admin=True) for item in group["items"]}
    chain = flat["FUSION_SECTOR_CHAIN"]
    assert chain["unavailable"] is True
    assert chain["unavailable_reason"]
    assert "不可配置" in chain["unavailable_reason"]
    # 普通项同样带这两个键，值为 False / None：不能只在有值时加键，否则前端类型会变成可选。
    plain = flat["FUSION_SECTOR_TOP_N"]
    assert plain["unavailable"] is False
    assert plain["unavailable_reason"] is None
    assert all("unavailable" in item and "unavailable_reason" in item for item in flat.values())
    # 用户端视图（``describe()``）里的项没有不可配置标记，两键仍是 False / None。
    user_items = [item for group in registry.describe() for item in group["items"]]
    assert user_items
    assert all(item["unavailable"] is False and item["unavailable_reason"] is None for item in user_items)


def test_macro_chain_merges_the_legacy_primary_and_fallbacks_on_read():
    """宏观新键没配过时，由旧的主源 + 降级链合成；新键一旦存在（含空串）就以它为准。"""
    assert registry.macro_chain_value({}) == "macro_official,akshare,nbs"
    assert registry.macro_chain_value({
        "FUSION_MACRO_PRIMARY": "nbs",
        "FUSION_MACRO_FALLBACKS": "astock,akshare",
    }) == "nbs,astock,akshare"
    assert registry.macro_chain_value({
        "FUSION_MACRO_PRIMARY": "",
        "FUSION_MACRO_FALLBACKS": "akshare",
    }) == "akshare"
    assert registry.macro_chain_value({"FUSION_MACRO_CHAIN": "nbs,akshare"}) == "nbs,akshare"
    assert registry.macro_chain_value({"FUSION_MACRO_CHAIN": ""}) == ""


def test_longhubang_chain_is_ordered_multiselect_and_the_legacy_pair_stays_for_compat():
    """龙虎榜整条链是有序多选（候选由运营端按运行期注册表现取）；旧主备两键只为存量兼容保留。"""
    chain = registry.CONFIG_ITEMS["FUSION_LONGHUBANG_CHAIN"]
    assert chain["type"] == "multiselect"
    assert registry.CONFIG_ITEMS["FUSION_LONGHUBANG_PRIMARY"]["type"] == "select"
    assert registry.CONFIG_ITEMS["FUSION_LONGHUBANG_FALLBACKS"]["type"] == "multiselect"
    assert registry.CONFIG_ITEMS[registry.MACRO_CHAIN_KEY]["type"] == "multiselect"
    assert registry.CONFIG_ITEMS[registry.MACRO_CHAIN_KEY]["options"] == registry.MACRO_PROVIDER_OPTIONS


def test_longhubang_chain_merges_the_legacy_primary_and_fallbacks_on_read():
    """龙虎榜新键没配过时由旧的主源 + 降级链合成；新键一旦存在（含空串）就以它为准。"""
    assert registry.longhubang_chain_value({}) == "lhb_exchange,lhb_akshare,lhb_tushare"
    assert registry.longhubang_chain_value({
        "FUSION_LONGHUBANG_PRIMARY": "lhb_tushare",
        "FUSION_LONGHUBANG_FALLBACKS": "lhb_akshare",
    }) == "lhb_tushare,lhb_akshare"
    assert registry.longhubang_chain_value({"FUSION_LONGHUBANG_CHAIN": "lhb_tushare"}) == "lhb_tushare"
    assert registry.longhubang_chain_value({"FUSION_LONGHUBANG_CHAIN": ""}) == ""
