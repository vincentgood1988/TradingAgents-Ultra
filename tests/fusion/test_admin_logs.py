"""日志与审计验收：三类检索、导出格式与敏感取值掩码。"""

from __future__ import annotations

import csv
import io
import json

from admin import audit_store, ops_store, redaction, store

from admin_billing_fixture import (  # noqa: F401 - 夹具在同名模块里复用
    SUPER_EMAIL,
    auth_headers,
    billing_engine,
    client,
    grant_permissions,
    super_account,
)

TASK_ADMIN_ONLY = json.dumps(["task_admin"])

MAIL_PASS = "Smtp-Pass-2026!"


def seed_audit(engine, **overrides) -> None:
    payload = {
        "before": {"MAIL_PASS": MAIL_PASS, "MAIL_HOST": "smtp.qq.com"},
        "after": {"MAIL_PASS": "New-Pass-2026!", "api_key": "sk-live-9f8e7d"},
    }
    payload.update(overrides)
    store.write_audit(
        SUPER_EMAIL,
        "admin.sysconfig.update",
        target="business",
        before=payload["before"],
        after=payload["after"],
        ip="116.24.31.55",
    )


def seed_system(engine) -> None:
    ops_store.append_system_log("ERROR", "task.runner", "盯盘 tick 单次执行超时 4.2s", detail="timeout")
    ops_store.append_system_log("WARNING", "datasource.quote", "行情主源连续 3 次超时", detail="failover")
    ops_store.append_system_log("INFO", "task.runner", "新闻轮询完成，抓取 132 条")


def seed_login(engine) -> None:
    store.write_login_log(SUPER_EMAIL, "success", None, ip="116.24.31.55", ua="pytest")
    store.write_login_log("unknown@example.com", "fail", "bad_password", ip="45.132.7.9", ua="pytest")


# ── 一、系统日志 ────────────────────────────────────────────

def test_system_log_filters_by_level_and_keyword(client, auth_headers, super_account):
    seed_system(billing_engine)
    body = client.get("/admin/api/logs/system", params={"level": "ERROR"}, headers=auth_headers).json()
    assert body["total"] == 1
    assert body["items"][0]["source"] == "task.runner"
    assert body["summary"]["ERROR"] >= 1
    assert body["levels"] == list(ops_store.LEVELS)
    keyword = client.get("/admin/api/logs/system", params={"keyword": "主源"}, headers=auth_headers).json()
    assert keyword["total"] == 1
    assert keyword["items"][0]["level"] == "WARNING"


def test_system_log_accepts_warn_alias(client, auth_headers, super_account):
    seed_system(billing_engine)
    body = client.get("/admin/api/logs/system", params={"level": "WARN"}, headers=auth_headers).json()
    assert body["total"] == 1
    assert body["items"][0]["level"] == "WARNING"


def test_system_log_filters_by_date_range(client, auth_headers, super_account):
    seed_system(billing_engine)
    today = ops_store.now_utc().date().isoformat()
    inside = client.get("/admin/api/logs/system", params={"date_from": today, "date_to": today}, headers=auth_headers).json()
    assert inside["total"] >= 3
    outside = client.get("/admin/api/logs/system", params={"date_to": "2020-01-01"}, headers=auth_headers).json()
    assert outside["total"] == 0


# ── 二、操作审计与掩码 ──────────────────────────────────────

def test_audit_list_masks_secret_values(client, auth_headers, super_account, billing_engine):
    seed_audit(billing_engine)
    response = client.get("/admin/api/logs/audit", headers=auth_headers)
    body = response.json()
    assert body["total"] == 1
    item = body["items"][0]
    assert item["actor"] == SUPER_EMAIL
    assert item["before"]["MAIL_PASS"] == redaction.MASK
    assert item["before"]["MAIL_HOST"] == "smtp.qq.com"
    assert item["after"]["api_key"] == redaction.MASK
    assert MAIL_PASS not in response.text
    assert "sk-live-9f8e7d" not in response.text
    assert body["mask"] == redaction.MASK


def test_audit_keeps_before_and_after_for_display(client, auth_headers, super_account, billing_engine):
    store.write_audit(SUPER_EMAIL, "admin.users.disable", target="U-20260608-0164", before={"status": "normal"}, after={"status": "disabled"})
    item = client.get("/admin/api/logs/audit", headers=auth_headers).json()["items"][0]
    assert item["before"] == {"status": "normal"}
    assert item["after"] == {"status": "disabled"}


# ── 三、登录日志 ────────────────────────────────────────────

def test_login_log_masks_the_address(client, auth_headers, super_account, billing_engine):
    seed_login(billing_engine)
    response = client.get("/admin/api/logs/login", headers=auth_headers)
    body = response.json()
    assert body["total"] == 2
    assert {item["result_label"] for item in body["items"]} == {"成功", "失败"}
    assert {item["ip"] for item in body["items"]} == {"116.24.**.*", "45.132.**.*"}
    assert "116.24.31.55" not in response.text
    failed = client.get("/admin/api/logs/login", params={"result": "fail"}, headers=auth_headers).json()
    assert failed["total"] == 1


# ── 四、导出 ────────────────────────────────────────────────

def test_export_audit_csv_masks_every_secret(client, auth_headers, super_account, billing_engine):
    seed_audit(billing_engine)
    body = client.get("/admin/api/logs/export", params={"view": "audit", "format": "csv"}, headers=auth_headers).json()
    assert body["format"] == "csv"
    assert body["file_name"].endswith(".csv")
    assert body["rows"] == 1
    rows = list(csv.DictReader(io.StringIO(body["content"])))
    assert rows[0]["actor"] == SUPER_EMAIL
    assert redaction.MASK in rows[0]["before_json"]
    assert redaction.MASK in rows[0]["after_json"]
    assert MAIL_PASS not in body["content"]
    assert "sk-live-9f8e7d" not in body["content"]


def test_export_audit_json_masks_and_keeps_structure(client, auth_headers, super_account, billing_engine):
    seed_audit(billing_engine)
    body = client.get("/admin/api/logs/export", params={"view": "audit", "format": "json"}, headers=auth_headers).json()
    payload = json.loads(body["content"])
    assert payload["view"] == "audit"
    assert payload["rows"] == 1
    assert payload["items"][0]["before"]["MAIL_PASS"] == redaction.MASK
    assert payload["items"][0]["after"]["api_key"] == redaction.MASK
    assert payload["items"][0]["ip"] == "116.24.**.*"


def test_export_system_logs_respects_the_level_filter(client, auth_headers, super_account, billing_engine):
    seed_system(billing_engine)
    body = client.get(
        "/admin/api/logs/export",
        params={"view": "system", "format": "csv", "level": "ERROR"},
        headers=auth_headers,
    ).json()
    rows = list(csv.DictReader(io.StringIO(body["content"])))
    assert len(rows) == 1
    assert rows[0]["level"] == "ERROR"


def test_export_rejects_unknown_view_or_format(client, auth_headers, super_account):
    assert client.get("/admin/api/logs/export", params={"view": "secrets"}, headers=auth_headers).status_code == 400
    assert client.get("/admin/api/logs/export", params={"format": "xml"}, headers=auth_headers).status_code == 400


def test_export_is_audited(client, auth_headers, super_account):
    client.get("/admin/api/logs/export", params={"view": "login", "format": "json"}, headers=auth_headers)
    row = store.fetch_one("SELECT target FROM admin_audit_log WHERE action = :action", {"action": "admin.logs.export"})
    assert row["target"] == "login"


# ── 五、权限 ────────────────────────────────────────────────

def test_log_endpoints_require_view_log(billing_engine, client, auth_headers):
    grant_permissions(billing_engine, TASK_ADMIN_ONLY)
    for path in ("/admin/api/logs/system", "/admin/api/logs/audit", "/admin/api/logs/login", "/admin/api/logs/export"):
        assert client.get(path, headers=auth_headers).status_code == 404


def test_redaction_covers_nested_and_keyword_keys():
    masked = redaction.redact(
        {"outer": {"token": "abc", "note": "ok"}, "list": [{"password": "p"}], "MAIL_PASS": "x", "keys": 3}
    )
    assert masked["outer"]["token"] == redaction.MASK
    assert masked["outer"]["note"] == "ok"
    assert masked["list"][0]["password"] == redaction.MASK
    assert masked["MAIL_PASS"] == redaction.MASK
    assert masked["keys"] == 3
    assert audit_store.MASKED_COLUMNS == ("before_json", "after_json")
