"""模型接入取值链验收（B7 缺陷 4–7）：Key 可写、优先级单一、保存即生效、连通性自检。

用例里的模型调用都打到本机起的 OpenAI 兼容桩服务上，断言的是**真正发出去的请求**
（Authorization 头、请求体里的 model 字段、路径），不 mock 客户端的取值。
"""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from sqlalchemy import text

from admin import store, sysconfig
from fusion import db as fusion_db
from fusion.config import registry
from tradingagents.llm_clients.factory import create_llm_client

from admin_billing_fixture import SUPER_EMAIL, auth_headers, billing_engine, client, super_account

MODEL_KEY = "TA_API_KEY"
KEY_ROW = "sysconfig.TA_API_KEY"


@pytest.fixture(autouse=True)
def allow_loopback_stub(monkeypatch):
    """本文件的模型调用都打到 127.0.0.1 上的桩服务：显式打开内网端点开关。

    默认口径是**拒绝**内网 / 回环地址（见 ``registry.base_url_problem``），
    那一条在 ``test_b7fix43_ocr_gate.py`` 里反向钉住：不设开关时 169.254.169.254 与
    127.0.0.1 一律 400、且不发任何外呼。这里打开只为了让桩服务收得到真实请求。
    """
    monkeypatch.setenv(registry.ALLOW_PRIVATE_ENDPOINT_ENV, "1")


# ── 本机 OpenAI 兼容桩服务 ───────────────────────────────────

class _Handler(BaseHTTPRequestHandler):
    def do_POST(self):  # noqa: N802 - http.server 的约定名
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        record = {
            "path": self.path,
            "authorization": self.headers.get("Authorization"),
            "body": json.loads(raw.decode("utf-8") or "{}"),
        }
        stub = self.server.stub
        stub.requests.append(record)
        status, payload = stub.reply(record)
        data = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):  # noqa: D401 - 静音桩服务的访问日志
        return None


class Stub:
    """可切换响应的桩：默认 200 回一条 chat.completion，也可指定 401 / 400。"""

    def __init__(self) -> None:
        self.requests = []
        self.status = 200
        self.error_message = "Incorrect API key provided: sk-fake"
        self.content = "你好，我是平台兜底模型。"

    def reply(self, record):
        if self.status == 200:
            return 200, {
                "id": "chatcmpl-stub",
                "object": "chat.completion",
                "created": 0,
                "model": record["body"].get("model", "stub-model"),
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": self.content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 1, "completion_tokens": 1, "total_tokens": 2},
            }
        return self.status, {
            "error": {"message": self.error_message, "type": "invalid_request_error", "code": "invalid_api_key"}
        }


@pytest.fixture
def stub():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    server.stub = Stub()
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.stub, f"http://127.0.0.1:{server.server_address[1]}/v1"
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.fixture
def model_engine(billing_engine):
    """把融合配置层（fusion_config）与运营端库（admin_config）钉在同一个临时库上。"""
    fusion_db.set_engine(billing_engine)
    fusion_db.ensure_schema(registry.DDL, billing_engine)
    try:
        yield billing_engine
    finally:
        fusion_db.set_engine(None)


#: 模型名没有出厂默认值了（2026-11-27 口径 B）：提交模型组时必须显式给出这两项。
#: 主题与模型名无关的保存（只改 Key / 厂商 / 地址）也带上它们——真实表单里这两格同样要填。
FORM_MODEL_NAMES = {"TA_LLM_QUICK": "gpt-test-quick", "TA_LLM_DEEP": "gpt-test-deep"}


def save_model(client, headers, values):
    return client.put("/admin/api/config/model", json={"values": values}, headers=headers)


def model_group(client, headers):
    return client.get("/admin/api/config/model", headers=headers).json()["group"]


def rows_of(engine, sql, params=None):
    with engine.begin() as conn:
        return [dict(row._mapping) for row in conn.execute(text(sql), params or {}).fetchall()]


def custom_preset(base_url):
    """九项预设里的第 9 项：只有它的 Base URL 可手填。"""
    return {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": base_url}


# ── 缺陷 4：Key 写进库里，页面只回掩码 ───────────────────────

def test_model_key_is_written_as_ciphertext_with_the_operator_on_record(model_engine, client, auth_headers):
    response = save_model(client, auth_headers, {"TA_API_KEY": "sk-live-db-0001", **FORM_MODEL_NAMES})
    assert response.status_code == 200, response.text
    row = rows_of(
        model_engine,
        "SELECT value, is_secret, updated_by, updated_at FROM admin_config WHERE `key` = :key",
        {"key": KEY_ROW},
    )[0]
    assert row["is_secret"] == 1
    assert row["updated_by"] == SUPER_EMAIL
    assert row["updated_at"]
    assert "sk-live-db-0001" not in row["value"]
    items = {item["key"]: item for item in model_group(client, auth_headers)["items"]}
    assert items["TA_API_KEY"]["value"] == sysconfig.MASK
    assert items["TA_API_KEY"]["configured"] is True
    assert items["TA_API_KEY"]["readonly"] is False
    assert items["TA_API_KEY"]["secret"] is True
    audit = rows_of(
        model_engine,
        "SELECT actor, action, target FROM admin_audit_log WHERE action = 'admin.sysconfig.update'",
    )
    assert audit[-1]["actor"] == SUPER_EMAIL


def test_mask_placeholder_keeps_the_saved_key(model_engine, client, auth_headers):
    save_model(client, auth_headers, {"TA_API_KEY": "sk-live-db-0002", **FORM_MODEL_NAMES})
    before = rows_of(model_engine, "SELECT value FROM admin_config WHERE `key` = :key", {"key": KEY_ROW})[0]["value"]
    save_model(
        client, auth_headers, {"TA_API_KEY": sysconfig.MASK, "TA_LLM_QUICK": "gpt-4.1-mini", "TA_LLM_DEEP": "gpt-test-deep"}
    )
    after = rows_of(model_engine, "SELECT value FROM admin_config WHERE `key` = :key", {"key": KEY_ROW})[0]["value"]
    assert after == before


def test_clearing_the_key_leaves_it_unconfigured_even_when_env_has_one(
    model_engine, client, auth_headers, monkeypatch
):
    """清空密钥 = 未配置：``.env`` 里的同名 Key 不再是兜底。"""
    monkeypatch.setenv("TA_API_KEY", "sk-env-0003")
    save_model(client, auth_headers, {"TA_API_KEY": "sk-live-db-0003", **FORM_MODEL_NAMES})
    stored = registry.model_access(model_engine)
    assert (stored["api_key"], stored["api_key_source"]) == ("sk-live-db-0003", "admin_config")
    assert save_model(client, auth_headers, {"TA_API_KEY": "", **FORM_MODEL_NAMES}).status_code == 200
    with pytest.raises(registry.ModelKeyMissing) as info:
        registry.model_access(model_engine)
    assert "未配置模型 Key" in str(info.value)
    items = {item["key"]: item for item in model_group(client, auth_headers)["items"]}
    assert items["TA_API_KEY"]["configured"] is False


# ── 缺陷 5：优先级只有一处实现 ───────────────────────────────

def test_the_db_key_wins_over_env_on_the_wire(model_engine, client, auth_headers, stub, monkeypatch):
    handler, base_url = stub
    monkeypatch.setenv("TA_API_KEY", "sk-env-must-lose")
    save_model(client, auth_headers, {"TA_API_KEY": "sk-db-wins", **FORM_MODEL_NAMES, **custom_preset(base_url)})
    result = sysconfig.probe_model({}, engine=model_engine)
    assert [item["content"] for item in result["results"]] == ["你好，我是平台兜底模型。"] * 2
    assert {request["authorization"] for request in handler.requests} == {"Bearer sk-db-wins"}
    assert "sk-env-must-lose" not in json.dumps(handler.requests)


def test_env_key_is_ignored_when_the_db_has_none(model_engine, stub, monkeypatch):
    """凭据只认数据库：库里没有 Key 时，``.env`` 的同名变量不发请求、也不报已配置。"""
    handler, base_url = stub
    monkeypatch.setenv("TA_API_KEY", "sk-env-only")
    registry.save_overrides(
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": base_url, **FORM_MODEL_NAMES},
        engine=model_engine,
    )
    with pytest.raises(registry.ModelKeyMissing):
        sysconfig.probe_model({}, engine=model_engine)
    assert handler.requests == []


def test_missing_key_is_reported_instead_of_sending_an_empty_request(model_engine, monkeypatch):
    monkeypatch.delenv("TA_API_KEY", raising=False)
    registry.save_overrides(FORM_MODEL_NAMES, engine=model_engine)
    with pytest.raises(registry.ModelKeyMissing) as info:
        registry.model_access(model_engine)
    assert "未配置模型 Key" in str(info.value)
    with pytest.raises(sysconfig.ModelKeyMissing):
        sysconfig.probe_settings({}, engine=model_engine)


def test_broken_ciphertext_is_reported_and_never_falls_back_to_env(
    model_engine, client, auth_headers, stub, monkeypatch
):
    handler, base_url = stub
    monkeypatch.setenv("TA_API_KEY", "sk-env-must-not-be-used")
    save_model(client, auth_headers, {**FORM_MODEL_NAMES, **custom_preset(base_url)})
    store.config_set(KEY_ROW, "not-a-fernet-token", secret=True, actor=SUPER_EMAIL, engine=model_engine)
    with pytest.raises(registry.ModelKeyDecryptError) as info:
        registry.model_access(model_engine)
    assert "解密失败" in str(info.value)
    response = client.post(
        "/admin/api/config/model/test", json={"values": dict(FORM_MODEL_NAMES)}, headers=auth_headers
    )
    assert response.status_code == 400
    assert "解密失败" in response.json()["detail"]
    assert handler.requests == []


def test_user_key_still_beats_the_system_key(model_engine, client, auth_headers, monkeypatch):
    from sqlalchemy.orm import Session

    from admin_account_fixture import insert_user
    from api.main import _build_runtime_config
    from api.services import auth_service

    monkeypatch.setenv("TA_API_KEY", "sk-env-layer")
    save_model(client, auth_headers, {"TA_API_KEY": "sk-system-layer", **FORM_MODEL_NAMES})
    user_id = insert_user(model_engine, email="trader@example.com")
    with Session(model_engine) as db:
        auth_service.upsert_user_llm_config(db, user_id, api_key="sk-user-layer")
        db.commit()
        config = _build_runtime_config({}, user_id=user_id, db=db)
    assert config["api_key"] == "sk-user-layer"
    anonymous = _build_runtime_config({})
    assert anonymous["api_key"] == "sk-system-layer"


# ── 缺陷 6：模型名与 BaseURL 保存即生效 ──────────────────────

def test_saved_models_and_base_url_take_effect_on_the_next_call(model_engine, client, auth_headers, stub):
    # 写侧是「构造新 dict 后整体换引用」（B7fix43 E4），所以断言一律取模块属性，不绑旧对象
    from tradingagents import default_config

    handler, base_url = stub
    response = save_model(
        client,
        auth_headers,
        {
            "TA_API_KEY": "sk-live-0006",
            "TA_LLM_QUICK": "quick-new",
            "TA_LLM_DEEP": "deep-new",
            **custom_preset(base_url),
        },
    )
    assert response.status_code == 200, response.text
    values = registry.model_config_values(model_engine)
    assert (values["quick_think_llm"], values["deep_think_llm"], values["base_url"]) == (
        "quick-new",
        "deep-new",
        base_url,
    )
    assert (
        default_config.DEFAULT_CONFIG["quick_think_llm"],
        default_config.DEFAULT_CONFIG["deep_think_llm"],
    ) == ("quick-new", "deep-new")
    result = sysconfig.probe_model({}, engine=model_engine)
    assert [item["model"] for item in result["results"]] == ["quick-new", "deep-new"]
    assert [request["body"]["model"] for request in handler.requests] == ["quick-new", "deep-new"]
    assert {request["path"] for request in handler.requests} == {"/v1/chat/completions"}


@pytest.mark.parametrize("bad", ["ftp://files.example.com/v1", "", "随便一段文字"])
def test_base_url_must_be_http_or_https(model_engine, client, auth_headers, bad):
    response = save_model(
        client, auth_headers, {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": bad}
    )
    assert response.status_code == 400
    assert "http(s)://" in response.json()["detail"]


def test_preset_base_url_is_read_only_and_only_custom_is_editable(model_engine, client, auth_headers):
    rejected = save_model(
        client, auth_headers, {"TA_LLM_PROVIDER": "deepseek", "TA_BASE_URL": "https://evil.example.com/v1"}
    )
    assert rejected.status_code == 400
    assert "只有「自定义 OpenAI 兼容」" in rejected.json()["detail"]
    assert save_model(client, auth_headers, {"TA_LLM_PROVIDER": "deepseek", **FORM_MODEL_NAMES}).status_code == 200
    preset_items = {item["key"]: item for item in model_group(client, auth_headers)["items"]}
    assert preset_items["TA_BASE_URL"]["readonly"] is True
    assert preset_items["TA_BASE_URL"]["value"] == "https://api.deepseek.com/v1"
    assert save_model(
        client,
        auth_headers,
        {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM, "TA_BASE_URL": "http://127.0.0.1:9/v1", **FORM_MODEL_NAMES},
    ).status_code == 200
    custom_items = {item["key"]: item for item in model_group(client, auth_headers)["items"]}
    assert custom_items["TA_BASE_URL"]["readonly"] is False


def test_provider_must_be_one_of_the_nine_presets(model_engine, client, auth_headers):
    response = save_model(client, auth_headers, {"TA_LLM_PROVIDER": "my-own-gateway"})
    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "只能是" in detail
    assert "custom-openai" in detail


def test_empty_model_name_is_rejected(model_engine, client, auth_headers):
    response = save_model(client, auth_headers, {"TA_LLM_QUICK": "   "})
    assert response.status_code == 400
    assert "常规模型 · 轻量任务" in response.json()["detail"]


# ── 缺陷 7：连通性自检 ──────────────────────────────────────

def test_connection_test_reports_a_fake_key_as_401(model_engine, client, auth_headers, stub):
    handler, base_url = stub
    handler.status = 401
    handler.error_message = "Incorrect API key provided: sk-fake"
    body = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_API_KEY": "sk-fake", **FORM_MODEL_NAMES, **custom_preset(base_url)}},
        headers=auth_headers,
    ).json()
    assert [item["http_status"] for item in body["results"]] == [401, 401]
    assert all("Incorrect API key provided" in item["error"] for item in body["results"])
    assert all(item["content"] is None for item in body["results"])


def test_connection_test_reports_a_wrong_base_url_as_400(model_engine, client, auth_headers, stub):
    handler, base_url = stub
    handler.status = 400
    handler.error_message = "Bad request: unknown endpoint"
    body = client.post(
        "/admin/api/config/model/test",
        json={
            "values": {
                "TA_API_KEY": "sk-ok",
                **FORM_MODEL_NAMES,
                "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
                "TA_BASE_URL": base_url.replace("/v1", "/wrong/v1"),
            }
        },
        headers=auth_headers,
    ).json()
    assert [item["http_status"] for item in body["results"]] == [400, 400]
    assert "unknown endpoint" in body["results"][0]["error"]
    assert {request["path"] for request in handler.requests} == {"/wrong/v1/chat/completions"}


def test_connection_test_reports_an_unreachable_host_as_a_connection_error(model_engine, client, auth_headers):
    body = client.post(
        "/admin/api/config/model/test",
        json={
            "values": {
                "TA_API_KEY": "sk-ok",
                **FORM_MODEL_NAMES,
                "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
                "TA_BASE_URL": "http://127.0.0.1:9/v1",
            }
        },
        headers=auth_headers,
    ).json()
    assert [item["http_status"] for item in body["results"]] == [None, None]
    assert all(item["error"] for item in body["results"])


def test_connection_test_never_writes_the_configuration(model_engine, client, auth_headers, stub):
    handler, base_url = stub
    before = rows_of(model_engine, "SELECT `key`, value FROM fusion_config ORDER BY `key`")
    keys_before = rows_of(model_engine, "SELECT `key`, value FROM admin_config ORDER BY `key`")
    body = client.post(
        "/admin/api/config/model/test",
        json={
            "values": {
                "TA_API_KEY": "sk-form-only",
                "TA_LLM_QUICK": "form-quick",
                "TA_LLM_DEEP": "form-deep",
                **custom_preset(base_url),
            }
        },
        headers=auth_headers,
    ).json()
    assert [item["content"] for item in body["results"]] == ["你好，我是平台兜底模型。"] * 2
    assert {request["authorization"] for request in handler.requests} == {"Bearer sk-form-only"}
    assert [request["body"]["model"] for request in handler.requests] == ["form-quick", "form-deep"]
    assert rows_of(model_engine, "SELECT `key`, value FROM fusion_config ORDER BY `key`") == before
    assert rows_of(model_engine, "SELECT `key`, value FROM admin_config ORDER BY `key`") == keys_before


# ── 缺陷 2：测试连接与保存对空模型名同一口径 ────────────────

def test_empty_model_name_fails_the_connection_test_with_the_save_error_text(
    model_engine, client, auth_headers, stub
):
    """提交空串就是空串：测试连接与保存报同一句，且拿请求计数证明没偷偷用已存值。"""
    handler, base_url = stub
    save_model(
        client,
        auth_headers,
        {"TA_LLM_QUICK": "saved-quick", "TA_LLM_DEEP": "saved-deep", **custom_preset(base_url)},
    )
    handler.requests.clear()

    probe = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_LLM_QUICK": "", **custom_preset(base_url)}},
        headers=auth_headers,
    )
    saved = save_model(client, auth_headers, {"TA_LLM_QUICK": "   ", **custom_preset(base_url)})
    assert probe.status_code == 400, probe.text
    assert saved.status_code == 400, saved.text
    assert probe.json()["detail"] == "「常规模型 · 轻量任务」不能为空"
    assert probe.json()["detail"] == saved.json()["detail"]
    assert handler.requests == []


def test_connection_test_still_uses_the_stored_name_when_the_field_is_not_submitted(
    model_engine, client, auth_headers, stub
):
    """没提交这一项才算「用已存值」：与 TA_BASE_URL 的判定口径一致。"""
    handler, base_url = stub
    save_model(
        client,
        auth_headers,
        {"TA_LLM_QUICK": "saved-quick", "TA_LLM_DEEP": "saved-deep", **custom_preset(base_url)},
    )
    handler.requests.clear()

    response = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_API_KEY": "sk-form-only", **custom_preset(base_url)}},
        headers=auth_headers,
    )
    assert response.status_code == 200, response.text
    assert [request["body"]["model"] for request in handler.requests] == ["saved-quick", "saved-deep"]


def test_empty_deep_model_name_is_rejected_on_the_same_caliber(model_engine, client, auth_headers):
    """推理模型那一项同样：空串即空串，报的是它自己的字段名。"""
    probe = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_LLM_QUICK": "quick-ok", "TA_LLM_DEEP": ""}},
        headers=auth_headers,
    )
    saved = client.put(
        "/admin/api/config/model",
        json={"values": {"TA_LLM_QUICK": "quick-ok", "TA_LLM_DEEP": ""}},
        headers=auth_headers,
    )
    assert probe.status_code == 400, probe.text
    assert saved.status_code == 400, saved.text
    assert probe.json()["detail"] == saved.json()["detail"] == "「推理模型 · 复杂任务」不能为空"


# ── 缺陷 1：坏密文只挡真正要用模型 Key 的调用 ────────────────

#: 真应用里承载「数据类 / 配置读取 / 发起分析」的四条路径。
USER_PATHS = ("/v1/market/kline", "/v1/reports", "/v1/config", "/v1/chat/completions")

KLINE_CSV = """Date,Open,High,Low,Close,Volume
2026-10-08,1500.00,1520.00,1490.00,1510.00,12000
2026-10-09,1510.00,1535.00,1505.00,1530.00,13500
"""


@pytest.fixture
def user_api(model_engine, monkeypatch):
    """真应用里只留四条用户端路径的测试应用：鉴权固定成一个用户，库接在同一临时库上。"""
    from contextlib import contextmanager
    from types import SimpleNamespace

    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from sqlalchemy.orm import Session

    from admin_account_fixture import insert_user
    from api import database as api_database
    from api import main as api_main

    user_id = insert_user(model_engine, email="broken-key@example.com")
    account = SimpleNamespace(id=user_id, email="broken-key@example.com", is_active=True)

    app = FastAPI()
    for route in api_main.app.routes:
        if getattr(route, "path", "") in USER_PATHS:
            app.router.routes.append(route)
    registered = {
        getattr(route, "path", "") for route in app.router.routes if getattr(route, "path", "").startswith("/v1/")
    }
    assert registered == set(USER_PATHS), registered

    def _session():
        with Session(model_engine) as db:
            yield db

    @contextmanager
    def _session_ctx():
        db = Session(model_engine)
        try:
            yield db
        finally:
            db.close()

    # 端点内部自己开的会话（取值链、鉴权）也要落到同一个临时库上
    monkeypatch.setattr(api_main, "get_db_ctx", _session_ctx)
    monkeypatch.setattr(api_database, "get_db_ctx", _session_ctx, raising=False)

    # 路由是从真应用上摘下来的，依赖覆盖挂在原应用上才生效（路由持有原应用的覆盖表）。
    overrides = api_main.app.dependency_overrides
    saved = dict(overrides)
    overrides[api_main._require_api_user] = lambda: account
    overrides[api_main._require_web_user] = lambda: account
    overrides[api_main.get_db] = _session
    try:
        yield TestClient(app), api_main, user_id
    finally:
        overrides.clear()
        overrides.update(saved)


def break_the_ciphertext(client, headers, engine, base_url):
    """写一份解不开的密文，同时把模型四件套配齐，确保坏的只有 Key 这一项。"""
    save_model(client, headers, custom_preset(base_url))
    store.config_set(KEY_ROW, "not-a-fernet-token", secret=True, actor=SUPER_EMAIL, engine=engine)


def test_broken_ciphertext_keeps_kline_reports_and_config_reads_working(
    model_engine, client, auth_headers, user_api, monkeypatch
):
    """坏密文只挡「发起分析」：K 线 / 报告列表 / 配置读取照常 200，且不当成有 Key。"""
    user_client, api_main, _user_id = user_api
    break_the_ciphertext(client, auth_headers, model_engine, "https://llm.example.com/v1")
    monkeypatch.setattr(api_main, "route_to_vendor", lambda *args, **kwargs: KLINE_CSV)

    kline = user_client.get(
        "/v1/market/kline",
        params={"symbol": "600519.SH", "start_date": "2026-10-01", "end_date": "2026-10-09"},
    )
    assert kline.status_code == 200, kline.text
    assert [candle["close"] for candle in kline.json()["candles"]] == [1510.0, 1530.0]

    reports = user_client.get("/v1/reports")
    assert reports.status_code == 200, reports.text
    assert reports.json()["total"] == 0

    config = user_client.get("/v1/config")
    assert config.status_code == 200, config.text
    assert config.json()["has_api_key"] is False


def test_broken_ciphertext_still_stops_the_analysis_call_with_the_decrypt_reason(
    model_engine, client, auth_headers, user_api
):
    """发起分析仍按原口径报错：400 + 解密失败原因，不改文案。"""
    user_client, _api_main, _user_id = user_api
    break_the_ciphertext(client, auth_headers, model_engine, "https://llm.example.com/v1")

    response = user_client.post(
        "/v1/chat/completions",
        json={"messages": [{"role": "user", "content": "600519.SH 今天怎么看"}], "stream": False},
    )
    assert response.status_code == 400, response.text
    detail = response.json()["detail"]
    assert "解密失败" in detail
    assert detail.startswith("系统模型 Key 解密失败")


def test_lost_key_is_reported_as_missing_instead_of_borrowing_the_env_value(
    model_engine, client, auth_headers, user_api, monkeypatch
):
    """数据类路径拿不到 Key 就当没有：不回落到 .env，也不把 .env 的 Key 带上。"""
    _user_client, api_main, _user_id = user_api
    monkeypatch.setenv("TA_API_KEY", "sk-env-must-not-be-borrowed")
    break_the_ciphertext(client, auth_headers, model_engine, "https://llm.example.com/v1")

    config = api_main._build_runtime_config({}, strict_key=False)
    assert config["api_key"] == ""

    with pytest.raises(Exception) as info:
        api_main._build_runtime_config({}, strict_key=True)
    assert "解密失败" in str(getattr(info.value, "detail", info.value))


# ── 缺陷 C7：测试连接与保存对「提交了空 Key」同一口径 ──────────────

def test_blank_submitted_key_fails_the_probe_instead_of_borrowing_the_stored_one(
    model_engine, client, auth_headers, stub
):
    """提交空 Key 在保存侧等于清除；测试连接不能拿旧 Key 测出「成功」。"""
    handler, base_url = stub
    save_model(client, auth_headers, {"TA_API_KEY": "sk-stored-old", **FORM_MODEL_NAMES, **custom_preset(base_url)})
    handler.requests.clear()

    probe = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_API_KEY": "   ", **FORM_MODEL_NAMES, **custom_preset(base_url)}},
        headers=auth_headers,
    )
    assert probe.status_code == 400, probe.text
    assert "未配置模型 Key" in probe.json()["detail"]
    assert handler.requests == [], "空 Key 不许偷偷用库里那份去发请求"

    # 保存侧对空串的口径不变：清掉库里的 Key，回落到 .env / 未配置
    assert save_model(client, auth_headers, {"TA_API_KEY": "", **FORM_MODEL_NAMES}).status_code == 200
    assert store.config_get(KEY_ROW, engine=model_engine) in ("", None)


def test_masked_key_still_means_use_the_stored_one(model_engine, client, auth_headers, stub):
    """提交掩码占位符 = 不改该项：测试连接继续用库里那份 Key。"""
    handler, base_url = stub
    save_model(client, auth_headers, {"TA_API_KEY": "sk-stored-mask", **FORM_MODEL_NAMES, **custom_preset(base_url)})
    handler.requests.clear()

    probe = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_API_KEY": sysconfig.MASK, **FORM_MODEL_NAMES, **custom_preset(base_url)}},
        headers=auth_headers,
    )
    assert probe.status_code == 200, probe.text
    assert {request["authorization"] for request in handler.requests} == {"Bearer sk-stored-mask"}


# ── 缺陷 C6：改成自定义预设时，「库里已存 Base URL」要取原值 ─────────

def test_switching_to_custom_without_a_base_url_cannot_borrow_the_preset_default(
    model_engine, client, auth_headers, monkeypatch
):
    """库里是 deepseek（Base URL 由预设给）：改成自定义却不提交 URL，不能拿预设默认值当已存值。"""
    monkeypatch.delenv("TA_BASE_URL", raising=False)
    assert save_model(
        client,
        auth_headers,
        {"TA_LLM_PROVIDER": "deepseek", "TA_LLM_QUICK": "deepseek-chat", "TA_LLM_DEEP": "deepseek-reasoner"},
    ).status_code == 200

    saved = save_model(client, auth_headers, {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM})
    assert saved.status_code == 400, saved.text
    assert "Base URL" in saved.json()["detail"]

    probed = client.post(
        "/admin/api/config/model/test",
        json={"values": {"TA_LLM_PROVIDER": registry.PRESET_CUSTOM}},
        headers=auth_headers,
    )
    assert probed.status_code == 400, probed.text
    assert "Base URL" in probed.json()["detail"]


def test_switching_to_custom_accepts_the_base_url_actually_on_record(
    model_engine, client, auth_headers, stub, monkeypatch
):
    """库里确实存着合法的 Base URL 时，不提交这一项也能过——判的是真存值，不是预设默认值。"""
    handler, base_url = stub
    monkeypatch.delenv("TA_BASE_URL", raising=False)
    assert save_model(
        client,
        auth_headers,
        {
            "TA_LLM_PROVIDER": registry.PRESET_CUSTOM,
            "TA_BASE_URL": base_url,
            "TA_API_KEY": "sk-stored-base-url",
            "TA_LLM_QUICK": "q",
            "TA_LLM_DEEP": "d",
        },
    ).status_code == 200
    assert registry.stored_base_url(model_engine) == base_url

    probed = client.post(
        "/admin/api/config/model/test",
        json={"values": {}},
        headers=auth_headers,
    )
    assert probed.status_code == 200, probed.text
    assert {request["path"] for request in handler.requests} == {"/v1/chat/completions"}


# ── 缺陷 C2：密文表读不到必须说清原因，不许拿 .env 顶上 ─────────────

def test_unreadable_ciphertext_row_never_falls_back_to_env(model_engine, monkeypatch):
    """读库失败：``.env`` 有同名 Key 也不许用，报「读不出来」并带上根因。"""
    monkeypatch.setenv(MODEL_KEY, "sk-env-after-read-error")

    def broken(*args, **kwargs):
        raise RuntimeError("database is locked")

    monkeypatch.setattr(store, "config_get", broken)
    with pytest.raises(registry.ModelKeyReadError) as info:
        registry.system_model_key(model_engine)
    assert "读取失败" in str(info.value)
    assert "database is locked" in str(info.value)
    # 仍然是一种「拿不到 Key」：既有调用方按 ModelKeyMissing 兜底的路径不受影响
    assert isinstance(info.value, registry.ModelKeyMissing)


def test_healthy_read_without_a_stored_key_is_missing_not_env(model_engine, monkeypatch):
    """库读得通、只是库里没有 Key：按未配置处理，``.env`` 的同名变量不参与。"""
    monkeypatch.setenv(MODEL_KEY, "sk-env-plain")
    with pytest.raises(registry.ModelKeyMissing) as info:
        registry.system_model_key(model_engine)
    assert "未配置模型 Key" in str(info.value)


# ── 缺陷 C1：库里存了九项以外的历史值时，按 Base URL 反查预设 ────

def test_legacy_preset_value_is_resolved_by_base_url(model_engine):
    """历史值既不是九项预设 id 也不是 provider：Base URL 才是唯一可靠的线索。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": "qwen-plus", "TA_BASE_URL": "https://dashscope.aliyuncs.com/compatible-mode/v1"},
        engine=model_engine,
    )
    values = registry.model_config_values(model_engine)
    assert values["preset"] == "dashscope"
    assert values["llm_provider"] == "openai"
    assert values["base_url"] == "https://dashscope.aliyuncs.com/compatible-mode/v1"


def test_legacy_preset_value_falls_back_to_the_official_openai_preset(model_engine):
    """认不出的历史值 + 认不出的 URL：落到官方 OpenAI 预设，不静默丢弃整组取值。"""
    registry.save_overrides(
        {"TA_LLM_PROVIDER": "not-a-preset", "TA_BASE_URL": "https://llm.example.com/v1"},
        engine=model_engine,
    )
    values = registry.model_config_values(model_engine)
    assert values["preset"] == "openai"
    assert values["llm_provider"] == "openai"


# ── 缺陷 C9：deepseek 预设的 provider 是 openai，属 OpenAI 兼容写法 ──

def test_deepseek_preset_speaks_the_openai_compatible_protocol(model_engine):
    """DeepSeek 官方接口是 OpenAI 兼容：provider 写 openai，Base URL 由预设给，Key 用平台自己那份。"""
    row = next(item for item in registry.MODEL_PROVIDER_PRESETS if item["id"] == "deepseek")
    assert (row["provider"], row["protocol"]) == ("openai", "OpenAI 兼容")
    assert row["base_url"] == "https://api.deepseek.com/v1"

    registry.save_overrides({"TA_LLM_PROVIDER": "deepseek"}, engine=model_engine)
    values = registry.model_config_values(model_engine)
    assert (values["preset"], values["llm_provider"], values["base_url"]) == (
        "deepseek",
        "openai",
        "https://api.deepseek.com/v1",
    )

    client_impl = create_llm_client(
        provider=values["llm_provider"],
        model="deepseek-chat",
        base_url=values["base_url"],
        api_key="sk-platform",
    )
    assert client_impl.provider == "openai"


# ── 缺陷 8：厂商预设只有一份真源，两页不再各抄一遍 ────────────────

FRONTEND_PRESETS = "frontend/src/services/adminApi.ts"


def frontend_preset_table() -> list:
    """从运营端/用户端共用的那张 TS 表里读出九项（只读源码，不猜运行时）。"""
    import re
    from pathlib import Path

    source = (Path(__file__).resolve().parents[2] / FRONTEND_PRESETS).read_text(encoding="utf-8")
    start = source.index("export const MODEL_PROVIDER_PRESETS")
    # 类型注解里也有 `[]`，所以从 `= [` 起算，到该表自己的 `]` 结束
    start = source.index("= [", start)
    block = source[start : source.index("]", start)]
    rows = []
    for line in block.splitlines():
        if not line.strip().startswith("{ id:"):
            continue
        row = {}
        for field in ("id", "label", "provider", "baseUrl", "protocol"):
            hit = re.search(rf"{field}: '([^']*)'", line)
            row[field] = hit.group(1) if hit else ""
        row["editableBaseUrl"] = "editableBaseUrl: true" in line
        rows.append(row)
    return rows


def test_frontend_preset_table_matches_the_backend_registry():
    """前端那份副本与 registry.MODEL_PROVIDER_PRESETS 逐项相同：改后端一处，这里立刻红。"""
    backend = [
        {
            "id": preset["id"],
            "label": preset["label"],
            "provider": preset["provider"],
            "baseUrl": preset["base_url"],
            "protocol": preset["protocol"],
            "editableBaseUrl": bool(preset["editable_base_url"]),
        }
        for preset in registry.MODEL_PROVIDER_PRESETS
    ]
    assert frontend_preset_table() == backend


def test_both_frontend_pages_consume_the_single_shared_table():
    """运营端与用户端都从 services 取同一张表，页面里不再各有一份九项。"""
    from pathlib import Path

    root = Path(__file__).resolve().parents[2]
    settings = (root / "frontend/src/pages/Settings.tsx").read_text(encoding="utf-8")
    sysconfig_ui = (root / "frontend/src/pages/admin/SysConfig.tsx").read_text(encoding="utf-8")
    for source in (settings, sysconfig_ui):
        assert "MODEL_PROVIDER_PRESETS" in source
        assert "id: 'custom-openai'" not in source


def test_config_payload_carries_the_presets_from_the_registry(model_engine, client, auth_headers):
    """运营端页面用接口下发的预设：改后端一处 BaseURL，页面显示同步变化。"""
    body = client.get("/admin/api/config", headers=auth_headers).json()
    presets = {item["id"]: item for item in body["model_presets"]}
    assert len(presets) == 9
    assert presets["deepseek"]["baseUrl"] == registry.preset("deepseek")["base_url"]
    assert presets["custom-openai"]["editableBaseUrl"] is True
    assert presets["openai"]["editableBaseUrl"] is False

    # 后端换掉一处 BaseURL：接口下发的值立刻跟着变，前端无需改代码
    registry.MODEL_PROVIDER_PRESETS[4]["base_url"] = "https://api.deepseek.com/renamed-v1"
    try:
        changed = client.get("/admin/api/config", headers=auth_headers).json()
        changed_presets = {item["id"]: item for item in changed["model_presets"]}
        assert changed_presets["deepseek"]["baseUrl"] == "https://api.deepseek.com/renamed-v1"
    finally:
        registry.MODEL_PROVIDER_PRESETS[4]["base_url"] = registry.preset("deepseek")["base_url"]
