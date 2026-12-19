"""B7fix43 · 融合门禁第 4 轮 12 条意见的逐条钉住用例（E1–E5、E11 在运营端与注册表侧）。

口径：走真实路由与真实取值链；凡是「不发外呼」的断言都由一个会被调到的桩计数器证明，
不是靠「没看到异常」推断。
"""

from __future__ import annotations

import sys
import threading
import time

import pytest
from sqlalchemy import text

from admin import store, sysconfig
from fusion import db as fusion_db
from fusion.config import registry

from admin_billing_fixture import SUPER_EMAIL, auth_headers, billing_engine, client, super_account

MODEL_KEY = "TA_API_KEY"
KEY_ROW = "sysconfig.TA_API_KEY"
MODEL_GROUP = "model"


@pytest.fixture
def model_engine(billing_engine):
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


@pytest.fixture(autouse=True)
def no_private_endpoint_switch(monkeypatch):
    """默认口径：内网 / 回环 / 链路本地一律拒绝。开关只在用例里显式打开过。"""
    monkeypatch.delenv(registry.ALLOW_PRIVATE_ENDPOINT_ENV, raising=False)


def save_model(client, headers, values):
    return client.put("/admin/api/config/model", json={"values": values}, headers=headers)


def probe_model(client, headers, values):
    return client.post("/admin/api/config/model/test", json={"values": values}, headers=headers)


def rows_of(engine, sql, params=None):
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params or {}).fetchall()]


def custom_values(base_url):
    return {
        "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
        "TA_BASE_URL": base_url,
        "TA_LLM_QUICK": "quick-model",
        "TA_LLM_DEEP": "deep-model",
        "TA_API_KEY": "sk-form-key",
    }


# ── E1：测试连接与保存共用一套校验，内网目标一律拒 ─────────────────────

@pytest.fixture
def outbound_calls(monkeypatch):
    """把「建客户端」这一步换成计数器：任何一次外呼都会在这里留痕（不靠异常推断）。"""
    from tradingagents.llm_clients import factory

    calls = []

    def fake_create(**kwargs):
        calls.append(kwargs)
        raise AssertionError("这条用例不该发起外呼")

    monkeypatch.setattr(factory, "create_llm_client", fake_create)
    return calls


def test_e1_metadata_address_is_refused_by_both_paths_with_one_message(
    model_engine, client, auth_headers, outbound_calls
):
    """169.254.169.254（云元数据）：保存与测试连接报同一句，且一个请求都不发、一行都不写。"""
    before = rows_of(model_engine, "SELECT `key`, value FROM fusion_config ORDER BY `key`")
    values = custom_values("http://169.254.169.254/latest/meta-data/")

    saved = save_model(client, auth_headers, values)
    probed = probe_model(client, auth_headers, values)

    assert saved.status_code == 400
    assert probed.status_code == 400
    assert saved.json()["detail"] == registry.BASE_URL_BLOCKED
    assert probed.json()["detail"] == registry.BASE_URL_BLOCKED
    # 反证材料：没有外呼、没有写库
    assert outbound_calls == []
    assert rows_of(model_engine, "SELECT `key`, value FROM fusion_config ORDER BY `key`") == before


@pytest.mark.parametrize(
    "target",
    [
        "http://169.254.169.254/latest/meta-data/",
        "http://127.0.0.1:8000/v1",
        "http://10.1.2.3/v1",
        "http://192.168.1.9/v1",
        "http://172.16.0.9/v1",
        "http://[::1]/v1",
        "http://localhost:8000/v1",
        "http://metadata.google.internal/computeMetadata/v1/",
        "http://printer.local/v1",
    ],
)
def test_e1_every_internal_target_is_refused_by_both_paths(model_engine, client, auth_headers, target):
    """内网段 / 回环 / 链路本地 / 本机名：两条路径都拒，且文案一字不差。"""
    values = custom_values(target)
    saved = save_model(client, auth_headers, values)
    probed = probe_model(client, auth_headers, values)
    assert saved.status_code == 400, target
    assert probed.status_code == 400, target
    assert saved.json()["detail"] == registry.BASE_URL_BLOCKED
    assert probed.json()["detail"] == probed.json()["detail"]
    assert saved.json()["detail"] == probed.json()["detail"]


@pytest.mark.parametrize(
    "values_factory",
    [
        lambda: custom_values("ftp://files.example.com/v1"),
        lambda: custom_values(""),
        lambda: custom_values("随便一段文字"),
        lambda: custom_values("http://169.254.169.254/"),
        lambda: {"TA_LLM_PROVIDER": "my-own-gateway", "TA_LLM_QUICK": "q", "TA_LLM_DEEP": "d"},
        lambda: {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_LLM_QUICK": "   ", "TA_LLM_DEEP": "d"},
        lambda: {"TA_LLM_PROVIDER": "deepseek", "TA_BASE_URL": "https://evil.example.com/v1"},
    ],
)
def test_e1_both_paths_report_the_same_text_for_the_same_input(model_engine, client, auth_headers, values_factory):
    """同一份校验的两条出口：同一个输入，保存与测试连接必须回同一句文案。"""
    values = values_factory()
    saved = save_model(client, auth_headers, values)
    probed = probe_model(client, auth_headers, values)
    assert saved.status_code == 400
    assert probed.status_code == 400
    assert saved.json()["detail"] == probed.json()["detail"]


def test_e1_the_private_endpoint_switch_is_the_only_way_through(model_engine, client, auth_headers, monkeypatch):
    """自建网关在同一内网时走显式开关；开关只管「网段」，格式那条照旧不许破。"""
    values = custom_values("http://10.1.2.3/v1")
    assert save_model(client, auth_headers, values).status_code == 400

    monkeypatch.setenv(registry.ALLOW_PRIVATE_ENDPOINT_ENV, "1")
    assert save_model(client, auth_headers, values).status_code == 200
    # 开了开关也不接受非 http(s)：两条规则各管一段，不互相顶掉
    assert save_model(client, auth_headers, custom_values("ftp://10.1.2.3/v1")).status_code == 400


def test_e1_base_url_rules_are_one_implementation():
    """规则本身只有一处：format 与网段各自一句文案，布尔入口由它派生。"""
    assert registry.base_url_problem("https://api.openai.com/v1") is None
    assert registry.base_url_problem("ftp://api.openai.com/v1") == registry.BASE_URL_INVALID
    assert registry.base_url_problem("http://169.254.169.254/") == registry.BASE_URL_BLOCKED
    assert registry.base_url_valid("https://api.openai.com/v1") is True
    assert registry.base_url_valid("http://127.0.0.1:9/v1") is False
    # 单个函数里两条规则，别处不再有第二套判定
    source = __import__("inspect").getsource(registry)
    assert source.count("def base_url_problem(") == 1
    assert source.count("def base_url_valid(") == 1
    assert "def _blocked_host_problem(" in source


# ── E2：准入判定与逐项校验用同一份键清单 ────────────────────────────

def test_e2_the_gate_and_the_validation_share_one_key_list():
    """键名只有一份：``MODEL_GROUP_RULES`` 既是准入键集，也是逐项校验的清单。"""
    import inspect

    assert sysconfig.MODEL_GROUP_KEYS == tuple(sysconfig.MODEL_GROUP_RULES)
    assert set(sysconfig.MODEL_NAME_KEYS) == {"TA_LLM_QUICK", "TA_LLM_DEEP"}
    assert set(sysconfig.MODEL_NAME_KEYS) <= set(sysconfig.MODEL_GROUP_KEYS)
    assert sysconfig.MODEL_GROUP_RULES["TA_API_KEY"] == "secret"
    source = inspect.getsource(sysconfig)
    # 旧的那份「另抄一遍键名」不复存在：模型名的键名只在清单里出现
    assert 'tuple(_MODEL_DISPLAY_FIELD) + ("TA_API_KEY",)' not in source
    assert source.count('MODEL_NAME_KEYS: Tuple[str, ...] = tuple(') == 1


@pytest.mark.parametrize(
    "only_values",
    [
        {"TA_LLM_PROVIDER": "my-own-gateway"},
        {"TA_BASE_URL": "http://169.254.169.254/"},
        {"TA_LLM_QUICK": "   "},
        {"TA_LLM_DEEP": "   "},
    ],
)
def test_e2_every_listed_key_really_runs_the_group_check(model_engine, client, auth_headers, only_values):
    """清单里每一项提交上来都要真的被判一次：漏判一项就等于那一项免检。"""
    save_model(
        client,
        auth_headers,
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "https://gw.example.com/v1"},
    )
    payload = {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, **only_values}
    assert save_model(client, auth_headers, payload).status_code == 400


def test_e2_a_key_only_submit_is_not_skipped_by_the_gate(model_engine, client, auth_headers):
    """只提交 Key 也是本组的一次保存：库里那份不可用的自定义端点照样要判（E2 报的现象）。"""
    save_model(
        client,
        auth_headers,
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "https://gw.example.com/v1"},
    )
    # 把库里那条端点改成默认口径下不被接受的地址（模拟历史遗留值）
    from fusion.config import registry as registry_module

    registry_module.save_overrides({"TA_BASE_URL": "http://169.254.169.254/"}, engine=model_engine)
    response = save_model(client, auth_headers, {MODEL_KEY: "sk-only-key"})
    assert response.status_code == 400
    assert response.json()["detail"] == registry.BASE_URL_BLOCKED


# ── E3：configured 取「库里有没有密文」，不从掩码值反推 ───────────────

def test_e3_a_stored_key_is_reported_as_configured_behind_the_mask(model_engine):
    """库里写入密文 → 公共 payload 的 configured 为 true，value 仍是掩码。"""
    store.config_set(KEY_ROW, "cipher-value", secret=True, actor=SUPER_EMAIL, engine=model_engine)

    assert registry.model_key_configured(model_engine) is True
    # 明文不外流：resolve() 对 TA_API_KEY 仍是空串
    assert registry.resolve(model_engine)[MODEL_KEY] == ""

    groups = {group["key"]: group for group in registry.describe(engine=model_engine, include_admin=True)}
    item = {row["key"]: row for row in groups[MODEL_GROUP]["items"]}[MODEL_KEY]
    assert item["configured"] is True
    assert item["value"] == registry.MASK
    assert item["secret"] is True


def test_e3_no_cipher_means_not_configured_even_when_env_has_one(model_engine, monkeypatch):
    """configured 只说库里这台有没有密文：.env 里有 Key 既不改变配置状态，也不再是取值兜底。"""
    monkeypatch.setenv(MODEL_KEY, "sk-from-env")
    assert registry.model_key_configured(model_engine) is False
    groups = {group["key"]: group for group in registry.describe(engine=model_engine, include_admin=True)}
    item = {row["key"]: row for row in groups[MODEL_GROUP]["items"]}[MODEL_KEY]
    assert item["configured"] is False
    # 取值链只认库：.env 的 Key 不参与，库里没有就是未配置
    with pytest.raises(registry.ModelKeyMissing):
        registry.system_model_key(model_engine)


def test_e3_the_admin_console_view_sees_the_same_flag(model_engine):
    """运营端视图走的就是 describe：接口下发的 configured 与密文行一致，不是恒 false。"""
    groups = {group["key"]: group for group in registry.describe(engine=model_engine, include_admin=True)}
    before = {row["key"]: row for row in groups[MODEL_GROUP]["items"]}[MODEL_KEY]["configured"]
    store.config_set(KEY_ROW, "cipher-value", secret=True, actor=SUPER_EMAIL, engine=model_engine)
    after = {
        row["key"]: row
        for group in registry.describe(engine=model_engine, include_admin=True)
        if group["key"] == MODEL_GROUP
        for row in group["items"]
    }[MODEL_KEY]["configured"]
    assert before is False
    assert after is True


# ── E4：运行期默认配置「换引用」，读侧永远拿到完整的一份 ──────────────

def test_e4_a_writer_never_mutates_a_snapshot_that_was_handed_out(model_engine, monkeypatch):
    """写侧构造新 dict 换引用：已经交出去的旧快照一个键都不动。"""
    from tradingagents import default_config

    # 记下「此刻已经被交出去的那一份」：测试结束时按它还原
    handed_out = default_config.DEFAULT_CONFIG
    monkeypatch.setattr(default_config, "DEFAULT_CONFIG", handed_out)
    monkeypatch.setattr(
        registry,
        "model_runtime_layer",
        lambda engine=None, skip_key=False: {"quick_think_llm": "e4-quick", "deep_think_llm": "e4-deep"},
    )

    registry.sync_runtime_defaults(model_engine)

    assert default_config.DEFAULT_CONFIG is not handed_out
    assert default_config.DEFAULT_CONFIG["quick_think_llm"] == "e4-quick"
    # 旧对象不能被原地改：拿到过它的人不会「读到一半新一半旧」
    assert handed_out.get("quick_think_llm") != "e4-quick"


def test_e4_a_reader_never_sees_a_half_updated_snapshot(model_engine, monkeypatch):
    """一边反复写、一边反复读快照：读到的键值永远属于同一代（原地 update 会读到混代）。"""
    from tradingagents import default_config

    # 写宽一点 + 拉低 GIL 切换间隔：原地 update 的窗口才有机会被读侧踩到
    keys = [f"e4_key_{index}" for index in range(400)]
    state = {"gen": 0}

    def fake_layer(engine=None, *, skip_key=False):
        gen = state["gen"]
        return {key: f"g{gen}" for key in keys}

    monkeypatch.setattr(registry, "model_runtime_layer", fake_layer)
    monkeypatch.setattr(default_config, "DEFAULT_CONFIG", dict(default_config.DEFAULT_CONFIG))

    def writer():
        for _ in range(300):
            state["gen"] += 1
            registry.sync_runtime_defaults(model_engine)

    torn = []
    switch_interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-6)
    thread = threading.Thread(target=writer, daemon=True)
    thread.start()
    try:
        while thread.is_alive():
            try:
                snapshot = dict(default_config.DEFAULT_CONFIG)
            except RuntimeError as exc:  # 原地改时连「拷一份」都可能炸
                torn.append(str(exc))
                continue
            seen = {snapshot.get(key) for key in keys}
            if len(seen) > 1:
                torn.append(sorted(map(str, seen)))
    finally:
        thread.join(timeout=10)
        sys.setswitchinterval(switch_interval)

    assert torn == []
    assert state["gen"] == 300


# ── E5：同一个竞态的写入侧入口（保存）也不许把旧快照写回去 ─────────────

def test_e5_a_stale_snapshot_cannot_overwrite_a_newer_save(model_engine, monkeypatch):
    """两个保存并发：先读到旧快照的那一个不许把对方刚写的值在内存里改回去。

    造法：让第一份运行层取值在读库之后停 150ms（模拟慢读），第二份保存在这段时间里落地；
    没有写入锁时，第一份会拿着自己那份旧快照最后落地 —— 库里 deep 是 d1、运行期却是旧值。
    """
    from tradingagents import default_config

    real_layer = registry.model_runtime_layer
    slow_once = {"armed": True}

    def slow_layer(engine=None, *, skip_key=False):
        layer = real_layer(engine, skip_key=skip_key)
        if slow_once["armed"]:
            slow_once["armed"] = False
            time.sleep(0.15)
        return layer

    monkeypatch.setattr(registry, "model_runtime_layer", slow_layer)

    def save_quick():
        sysconfig.save_group(MODEL_GROUP, {"TA_LLM_QUICK": "q1"}, actor=SUPER_EMAIL, engine=model_engine)

    def save_deep():
        time.sleep(0.03)
        sysconfig.save_group(MODEL_GROUP, {"TA_LLM_DEEP": "d1"}, actor=SUPER_EMAIL, engine=model_engine)

    first = threading.Thread(target=save_quick)
    second = threading.Thread(target=save_deep)
    first.start()
    second.start()
    first.join(timeout=10)
    second.join(timeout=10)

    stored = registry.model_config_values(model_engine)
    assert (stored["quick_think_llm"], stored["deep_think_llm"]) == ("q1", "d1")
    # 运行期默认配置必须与库一致：后落地的那份不能拿旧快照把 deep 改回去
    assert default_config.DEFAULT_CONFIG["quick_think_llm"] == stored["quick_think_llm"]
    assert default_config.DEFAULT_CONFIG["deep_think_llm"] == stored["deep_think_llm"]


def test_e5_the_save_entry_swaps_the_snapshot_instead_of_mutating_it(model_engine, client, auth_headers):
    """保存这条入口同样不许原地改：交出去过的那一份保持原样，新状态在新对象里。"""
    from tradingagents import default_config

    handed_out = default_config.DEFAULT_CONFIG
    try:
        assert save_model(
            client,
            auth_headers,
            {"TA_LLM_QUICK": "q2", "TA_LLM_DEEP": "d2"},
        ).status_code == 200
        assert default_config.DEFAULT_CONFIG is not handed_out
        assert default_config.DEFAULT_CONFIG["quick_think_llm"] == "q2"
        assert handed_out.get("quick_think_llm") != "q2"
    finally:
        default_config.DEFAULT_CONFIG = handed_out


# ── E11：历史预设值的兜底不再用语义错的调用 ─────────────────────────

def test_e11_the_fallback_does_not_pass_a_preset_id_as_a_provider(model_engine, monkeypatch):
    """库里是九项以外的历史值：兜底不许再调 infer_preset()（它的第一参数是 provider）。"""
    store_values = {"TA_LLM_PROVIDER": "some-legacy-gateway"}

    def boom(*args, **kwargs):  # pragma: no cover - 这条必须接不住
        raise AssertionError("infer_preset 的参数语义是 provider，不该拿预设 id 调它")

    monkeypatch.setattr(registry, "infer_preset", boom)
    registry.save_overrides(store_values, engine=model_engine)

    values = registry.model_config_values(model_engine)
    assert values["preset"] == "openai"


def test_e11_the_base_url_still_wins_over_the_plain_fallback(model_engine):
    """反查优先：历史值推不出预设时，能靠 Base URL 认出来的预设仍要认出来。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": "some-legacy-gateway", "TA_BASE_URL": "https://api.deepseek.com/v1"},
        engine=model_engine,
    )
    assert registry.model_config_values(model_engine)["preset"] == "deepseek"


def test_e11_no_semantic_wrong_call_left_in_the_module():
    """源码里不许再出现「把预设值当 provider 传」的那句调用。"""
    import inspect

    source = inspect.getsource(registry)
    assert "preset(infer_preset(" not in source


# ── E4 补：换引用之后，构造图的地方必须显式传 config ─────────────────

def test_e4_graph_construction_never_relies_on_the_import_time_default():
    """``DEFAULT_CONFIG`` 换引用后，导入时绑定的旧对象会落后。

    ``tradingagents/graph/trading_graph.py:67`` 的 ``self.config = config or DEFAULT_CONFIG`` 是仍在
    导入时绑定的那一处（``api/main.py`` 已改成用的时候读模块属性，见 ``test_b7fix49_default_config_read_path``）；
    只要所有构造点都显式传 ``config=``，这个兜底就不会被用到，「保存即生效」也就只依赖每请求合成的那份 config。
    """
    import pathlib
    import re

    root_dir = pathlib.Path(__file__).resolve().parents[2]
    call_sites = []
    for relative in ("api/main.py", "api/services/backtest_service.py", "tradingagents/graph/trading_graph.py"):
        text = (root_dir / relative).read_text(encoding="utf-8")
        for hit in re.finditer(r"TradingAgentsGraph\((.*?)\n\s*\)", text, re.S):
            call_sites.append((relative, hit.group(1)))

    assert call_sites, "没找到任何 TradingAgentsGraph(...) 构造点，正则或代码结构变了"
    for relative, body in call_sites:
        assert "config=" in body, f"{relative} 的构造点没显式传 config：{body}"
