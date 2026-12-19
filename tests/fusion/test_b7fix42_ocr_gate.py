"""B7fix42 · 融合门禁 12 条 OCR 意见的逐条钉住用例（D1–D3、D4–D6、D12 在钱端与注册表侧）。

口径：只用真实取值链与真实 HTTP 路由断言，不 mock 被测函数本身；本机起 OpenAI 兼容桩服务，
断言发出去的请求（Authorization / model），不 mock 客户端的取值。
"""

from __future__ import annotations

import logging

import pytest
from sqlalchemy import text

from admin import store, sysconfig
from fusion import db as fusion_db
from fusion.config import registry

from admin_billing_fixture import SUPER_EMAIL, auth_headers, billing_engine, client, super_account

MODEL_KEY = "TA_API_KEY"
KEY_ROW = "sysconfig.TA_API_KEY"


@pytest.fixture
def model_engine(billing_engine):
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


def save_model(client, headers, values):
    return client.put("/admin/api/config/model", json={"values": values}, headers=headers)


def rows_of(engine, sql, params=None):
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params or {}).fetchall()]


def break_ciphertext(engine):
    store.config_set(KEY_ROW, "not-a-fernet-token", secret=True, actor=SUPER_EMAIL, engine=engine)


def store_key(engine, plain: str = "sk-probe") -> None:
    """凭据只认库：探针用例要用的 Key 写进密文行，环境变量已不是来源。

    探针要真的拿两个模型名去测，所以顺手把名字也写进覆盖层：模型名已没有出厂默认值
    （2026-11-27 口径 B），未配置时探针按「不能为空」拒，测不到预算与 Key 那几件事。
    """
    from api.services import auth_service

    store.config_set(
        KEY_ROW, auth_service.encrypt_secret(plain), secret=True, actor=SUPER_EMAIL, engine=engine
    )
    registry.save_overrides({"TA_LLM_QUICK": "probe-quick", "TA_LLM_DEEP": "probe-deep"}, engine=engine)


# ── D1：解密失败不是「没有 Key」，运行层不许并成空 Key ────────────────

def test_d1_decrypt_error_is_not_a_missing_key():
    """ModelKeyDecryptError 与 ModelKeyMissing 是兄弟：接「没有 Key」的那条 except 接不到它。"""
    assert issubclass(registry.ModelKeyDecryptError, registry.ModelAccessError)
    assert not issubclass(registry.ModelKeyDecryptError, registry.ModelKeyMissing)
    assert issubclass(registry.ModelKeyReadError, registry.ModelKeyMissing)

    try:
        raise registry.ModelKeyDecryptError("坏密文")
    except registry.ModelKeyMissing:  # pragma: no cover - 这一条必须接不住
        raise AssertionError("解密失败被「没有 Key」那一档接走了")
    except registry.ModelKeyDecryptError as exc:
        assert str(exc) == "坏密文"


def test_d1_runtime_layer_raises_instead_of_filling_an_empty_key(model_engine, monkeypatch, caplog):
    """库里密文解不开：运行层显式按解密失败处置（打 error 日志 + 抛出），绝不返回 api_key=''。"""
    monkeypatch.setenv(MODEL_KEY, "sk-env-must-not-be-used")
    break_ciphertext(model_engine)
    with caplog.at_level(logging.ERROR, logger=registry.__name__):
        with pytest.raises(registry.ModelKeyDecryptError) as info:
            registry.model_runtime_layer(model_engine)
    assert "解密失败" in str(info.value)
    # 解密失败要在运行层显式留痕：这条日志就是「没有并进未配置」的现场证据
    assert "系统模型 Key 解密失败，本次运行层不写 api_key" in caplog.text
    assert "not-a-fernet-token" not in caplog.text
    # skip_key=True（用户自带 Key）不碰密文，坏密文不牵连这类调用
    layer = registry.model_runtime_layer(model_engine, skip_key=True)
    assert "api_key" not in layer


def test_d1_sync_runtime_defaults_keeps_the_old_key_untouched(model_engine, monkeypatch):
    """同步失败不许把 DEFAULT_CONFIG 里的 Key 改成空串：坏密文只报错，不产生「空 Key 已生效」。"""
    from tradingagents import default_config

    monkeypatch.setenv(MODEL_KEY, "sk-env-must-not-be-used")
    monkeypatch.setitem(default_config.DEFAULT_CONFIG, "api_key", "sk-previous")
    break_ciphertext(model_engine)
    with pytest.raises(registry.ModelKeyDecryptError):
        registry.sync_runtime_defaults(model_engine)
    assert default_config.DEFAULT_CONFIG["api_key"] == "sk-previous"


def test_d1_missing_key_still_degrades_to_an_empty_string(model_engine, monkeypatch):
    """同一层里「真的没有 Key」照旧置空：D1 只把解密失败分出去，不放宽缺省口径。"""
    monkeypatch.delenv(MODEL_KEY, raising=False)
    layer = registry.model_runtime_layer(model_engine)
    assert layer["api_key"] == ""


# ── D2：解密调用本身抛异常时也要有人兜底 ─────────────────────────────

def test_d2_a_decrypt_crash_is_reported_as_a_decrypt_error(model_engine, monkeypatch):
    """解密函数自己炸（缺 Fernet key / 构造失败）不再裸奔：上屏同一条解密失败口径 + 根因。"""
    from api.services import auth_service

    store.config_set(KEY_ROW, "any-cipher", secret=True, actor=SUPER_EMAIL, engine=model_engine)

    def boom(value):
        raise RuntimeError("fernet key missing")

    monkeypatch.setattr(auth_service, "decrypt_secret", boom)
    with pytest.raises(registry.ModelKeyDecryptError) as info:
        registry.model_access(model_engine)
    text = str(info.value)
    assert "解密失败" in text
    assert "根因：fernet key missing" in text
    assert isinstance(info.value, registry.ModelAccessError)


def test_d2_the_route_answers_400_not_500_when_decryption_crashes(model_engine, client, auth_headers, monkeypatch):
    """接住之后仍走 400 那条既有出口：解密炸掉不再变成未处理的 500。"""
    from api.services import auth_service

    store.config_set(KEY_ROW, "any-cipher", secret=True, actor=SUPER_EMAIL, engine=model_engine)

    def boom(value):
        raise RuntimeError("fernet key missing")

    monkeypatch.setattr(auth_service, "decrypt_secret", boom)
    # 探针要有模型名才走到 Key 那一步：只提交两个名字，别让「不能为空」先挡下
    response = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_LLM_QUICK": "probe-quick", "TA_LLM_DEEP": "probe-deep"}},
        headers=auth_headers,
    )
    assert response.status_code == 400
    assert "解密失败" in response.json()["detail"]


# ── D3：模块级口径与模型组、解密失败模式对齐 ─────────────────────────

def test_d3_module_docstring_states_both_layer_orders(model_engine, monkeypatch):
    """模块声明把「普通项库里优先」「模型接入四项库里优先」「凭据只认库」三条口径写全。"""
    doc = registry.__doc__ or ""
    assert "普通项" in doc and "``fusion_config`` 覆盖层 > 本文件默认值" in doc
    assert "模型接入四项" in doc and "库里覆盖层 > .env" in doc
    assert "只认 ``admin_config`` 的 ``sysconfig.<KEY>`` 密文行" in doc and "不回落环境变量" in doc


def test_d3_the_documented_orders_are_the_ones_the_code_uses(model_engine, monkeypatch):
    """两条口径用真实取值核对：普通项 env 不压过库（只认凭据键），模型接入四项库里压过 .env。"""
    monkeypatch.setenv("FUSION_FETCH_TIMEOUT_SEC", "21")
    monkeypatch.setenv("TA_LLM_QUICK", "env-quick")
    registry.save_overrides(
        {"FUSION_FETCH_TIMEOUT_SEC": "99", "TA_LLM_QUICK": "db-quick"}, engine=model_engine
    )
    values = registry.resolve(model_engine)
    assert values["FUSION_FETCH_TIMEOUT_SEC"] == 99
    assert values["TA_LLM_QUICK"] == "db-quick"
    assert registry.model_config_values(model_engine)["quick_think_llm"] == "db-quick"


# ── D4：预设没提供端点时不把空串写进运行层 ───────────────────────────

def test_d4_a_preset_without_an_endpoint_does_not_land_as_an_empty_string(model_engine):
    """Anthropic / Google 的 Base URL 由协议自带：运行层给 None，不写空串当「已配置的端点」。"""
    registry.save_overrides({"TA_LLM_PROVIDER": "anthropic"}, engine=model_engine)
    assert registry.model_config_values(model_engine)["base_url"] == ""
    layer = registry.model_runtime_layer(model_engine, skip_key=True)
    assert layer["backend_url"] is None
    assert layer["backend_url"] != ""

    registry.save_overrides({"TA_LLM_PROVIDER": "google"}, engine=model_engine)
    assert registry.model_runtime_layer(model_engine, skip_key=True)["backend_url"] is None


def test_d4_a_preset_with_an_endpoint_still_carries_its_url(model_engine):
    """有端点的预设一字不改：OpenAI 仍拿到预设表里的地址。"""
    registry.save_overrides({"TA_LLM_PROVIDER": "openai"}, engine=model_engine)
    layer = registry.model_runtime_layer(model_engine, skip_key=True)
    assert layer["backend_url"] == registry.preset("openai")["base_url"]


def test_d4_sync_and_the_api_layer_see_none_instead_of_an_empty_string(model_engine, monkeypatch):
    """同步进 DEFAULT_CONFIG 与 api 层的出口同形：拿到的是 None，客户端才不会把它当成端点。"""
    from api.main import _system_model_layer
    from tradingagents import default_config

    monkeypatch.delenv("TA_API_KEY", raising=False)
    registry.save_overrides({"TA_LLM_PROVIDER": "anthropic"}, engine=model_engine)
    registry.sync_runtime_defaults(model_engine)
    assert default_config.DEFAULT_CONFIG["backend_url"] is None
    assert _system_model_layer(skip_key=True)["backend_url"] is None


# ── D5：部分提交不再整组跳过校验 ─────────────────────────────────────

def test_d5_a_key_only_save_still_runs_the_group_check(model_engine, client, auth_headers):
    """库里留着一条不可用的自定义端点时，只改 Key 的保存也必须被判红，而不是整组跳过。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "gateway-without-scheme"},
        engine=model_engine,
    )
    response = save_model(client, auth_headers, {MODEL_KEY: "sk-key-only"})
    assert response.status_code == 400
    assert response.json()["detail"] == sysconfig.BASE_URL_INVALID
    assert rows_of(model_engine, "SELECT value FROM admin_config WHERE `key` = :key", {"key": KEY_ROW}) == []


def test_d5_a_key_only_save_is_accepted_when_model_names_were_never_configured(
    model_engine, client, auth_headers
):
    """模型名没配过时只改 Key 的保存照常生效：未配置是合法状态，闸在发起分析处。

    旧口径靠出厂默认模型名让这条保存过关；2026-11-27 删掉默认值后，「生效值为空」
    不再等于「配置坏了」——运营清一把平台 Key 只提交 ``TA_API_KEY``，不能被名字挡下。
    「提交了空名字必须报错」那条（不是「还没配」，是把名字清空）仍由下一条用例钉住。
    """
    response = save_model(client, auth_headers, {MODEL_KEY: "sk-key-only"})
    assert response.status_code == 200, response.text
    values = registry.model_config_values(model_engine)
    assert (values["quick_think_llm"], values["deep_think_llm"]) == ("", "")
    assert registry.model_access(model_engine)["api_key"] == "sk-key-only"


def test_d5_a_submitted_blank_model_name_keeps_its_message(model_engine, client, auth_headers):
    """提交了空名字照旧报同一句：口径没有因为「按生效值判」而改变。"""
    response = save_model(client, auth_headers, {"TA_LLM_QUICK": "   "})
    assert response.status_code == 400
    assert response.json()["detail"] == "「常规模型 · 轻量任务」不能为空"


# ── D6：测试连接的总时长由一份预算封顶 ───────────────────────────────

class _FakeProbeLLM:
    def invoke(self, prompt):
        return "pong"


class _FakeProbeClient:
    def get_llm(self):
        return _FakeProbeLLM()


def test_d6_the_two_probes_share_one_budget(model_engine, monkeypatch):
    """第一个模型吃掉整份预算后，第二个不再发起调用：总时长不再叠成两次超时。"""
    calls = []

    def fake_create(provider, model, base_url, api_key, timeout, max_retries):
        calls.append({"model": model, "timeout": timeout})
        return _FakeProbeClient()

    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", fake_create)
    store_key(model_engine)
    ticks = iter([0.0, 0.0, 100.0])
    monkeypatch.setattr(sysconfig, "_MONOTONIC", lambda: next(ticks))

    result = sysconfig.probe_model({}, budget=60.0, engine=model_engine)

    assert [call["model"] for call in calls] == [result["results"][0]["model"]]
    assert calls[0]["timeout"] == 60.0
    assert result["results"][0]["content"] == "pong"
    assert result["results"][1]["error"] == sysconfig.PROBE_BUDGET_EXHAUSTED.format(budget=60.0)
    assert result["results"][1]["http_status"] is None


def test_d6_the_second_probe_gets_only_the_remaining_budget(model_engine, monkeypatch):
    """预算还有剩时按剩余额度收窄超时：两次调用的超时加起来不超过一份预算。"""
    calls = []

    def fake_create(provider, model, base_url, api_key, timeout, max_retries):
        calls.append(timeout)
        return _FakeProbeClient()

    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", fake_create)
    store_key(model_engine)
    ticks = iter([0.0, 0.0, 40.0])
    monkeypatch.setattr(sysconfig, "_MONOTONIC", lambda: next(ticks))

    sysconfig.probe_model({}, timeout=60.0, budget=60.0, engine=model_engine)
    assert calls == [60.0, 20.0]


def test_d6_the_route_hands_the_endpoint_a_single_budget(model_engine, client, auth_headers, monkeypatch):
    """路由把总预算传下去：接口侧不再按「每个模型各 60 秒」跑。"""
    from api.admin import config as admin_config_api

    seen = {}

    def fake_probe(values, *, prompt="你好", budget=None, engine=None):
        seen["values"] = dict(values)
        seen["budget"] = budget
        return {
            "prompt": prompt,
            "preset": "openai",
            "protocol": "OpenAI",
            "provider": "openai",
            "base_url": "https://api.openai.com/v1",
            "api_key_source": "env",
            "results": [],
        }

    monkeypatch.setattr(sysconfig, "probe_model", fake_probe)
    response = client.post("/admin/api/config/model/test", json={"values": {"TA_LLM_QUICK": "q"}}, headers=auth_headers)
    assert response.status_code == 200
    assert seen["values"] == {"TA_LLM_QUICK": "q"}
    assert seen["budget"] == admin_config_api.MODEL_TEST_BUDGET_SEC
    assert 0 < admin_config_api.MODEL_TEST_BUDGET_SEC <= 60


# ── D12：只提交 Key 的清除必须照常生效（回归钉住） ─────────────────────

def test_d12_clearing_the_key_with_a_key_only_submit_is_accepted(model_engine, client, auth_headers, monkeypatch):
    """清密钥只发 {TA_API_KEY: ''}：空组、已存 Key 两种起始状态都必须 200，且库值真的清掉。"""
    # .env 里的同名 Key 不再是兜底：清空之后就是「未配置」。
    monkeypatch.setenv(MODEL_KEY, "sk-env-after-clear")

    fresh = save_model(client, auth_headers, {MODEL_KEY: ""})
    assert fresh.status_code == 200, fresh.text
    assert fresh.json()["skipped"] == []

    saved = save_model(
        client,
        auth_headers,
        {MODEL_KEY: "sk-live-to-clear", "TA_LLM_QUICK": "gpt-4o-mini", "TA_LLM_DEEP": "gpt-4o"},
    )
    assert saved.status_code == 200, saved.text
    assert registry.model_access(model_engine)["api_key_source"] == "admin_config"

    cleared = save_model(client, auth_headers, {MODEL_KEY: ""})
    assert cleared.status_code == 200, cleared.text
    body = cleared.json()
    assert body["skipped"] == []
    items = {item["key"]: item for item in body["group"]["items"]}
    assert items[MODEL_KEY]["configured"] is False
    with pytest.raises(registry.ModelKeyMissing):
        registry.model_access(model_engine)


def test_d6_a_tiny_remainder_counts_as_exhausted_instead_of_being_rounded_up(model_engine, monkeypatch):
    """剩余额度不足 1 秒时不发起调用：抬高下限会让总时长越过预算，正是这条预算要拦的叠加。"""
    calls = []

    def fake_create(provider, model, base_url, api_key, timeout, max_retries):
        calls.append(timeout)
        return _FakeProbeClient()

    monkeypatch.setattr("tradingagents.llm_clients.factory.create_llm_client", fake_create)
    store_key(model_engine)
    ticks = iter([0.0, 0.0, 59.5])
    monkeypatch.setattr(sysconfig, "_MONOTONIC", lambda: next(ticks))

    result = sysconfig.probe_model({}, budget=60.0, engine=model_engine)
    assert len(calls) == 1
    assert calls[0] == 60.0
    assert result["results"][1]["error"] == sysconfig.PROBE_BUDGET_EXHAUSTED.format(budget=60.0)
