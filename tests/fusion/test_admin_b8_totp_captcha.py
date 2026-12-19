"""B8 验收：TOTP 三处修正（引导不写种子、种子与启用解耦、关闭端点）与验证码出图参数。

口径：TOTP 默认关闭；种子只由运营端生成并存库；「配了」不等于「生效」，
totp_enabled 的唯一改变来源是超管的启用/关闭动作。
"""

from __future__ import annotations

import random
import struct
import zlib
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from admin import accounts, accounts_schema, bootstrap, store
from admin.security import captcha as captcha_tool
from admin.security import totp as totp_tool
from api.admin import auth as admin_auth
from api.admin import build_router
from fusion.config import registry

from conftest import temporary_mysql_database

PROJECT_ROOT = Path(__file__).resolve().parents[2]
REPO_ROOT = PROJECT_ROOT.parent

SUPER_EMAIL = "totp-ops@example.com"
SUPER_PASSWORD = "Init-Passw0rd!2026"

#: 拼出来才查得到：写成整串会让用例自己命中自己。
DEAD_ENV_TOKEN = "TA_ADMIN_TOTP" + "_SEED"

SKIP_PARTS = (".venv", "node_modules", "__pycache__", "/dist/", "/build/", "UI-admin/", "UI-prime/", "eval_results/")


@pytest.fixture
def admin_engine():
    with temporary_mysql_database("b8-totp", install_schema=False) as engine:
        store.set_engine(engine)
        store.ensure_schema(engine)
        try:
            yield engine
        finally:
            store.set_engine(None)


@pytest.fixture
def super_account(admin_engine):
    """引导出来的超管：首登改密标记先清掉，才能进 /totp/disable 这条（不在首登放行面里）。"""
    assert accounts.create(SUPER_EMAIL, SUPER_PASSWORD, role=accounts.ROLE_SUPER) is True
    accounts.set_must_change(False)
    return accounts.load()


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(build_router("admin"))
    captcha_tool.reset_throttle()
    return TestClient(app)


@pytest.fixture(autouse=True)
def clean_overrides():
    registry.clear_overrides()
    yield
    registry.clear_overrides()


@pytest.fixture
def fixed_captcha(monkeypatch):
    monkeypatch.setattr(captcha_tool, "new_answer", lambda rng=None: "ABCD")
    return "ABCD"


def _fetch_captcha(client) -> None:
    response = client.get("/admin/api/login/captcha")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"


def _login(client, password=SUPER_PASSWORD, code="ABCD", totp_code=None):
    _fetch_captcha(client)
    payload = {"email": SUPER_EMAIL, "password": password, "captcha": code}
    if totp_code is not None:
        payload["totp"] = totp_code
    return client.post("/admin/api/login", json=payload)


def _bearer(client, totp_code=None):
    response = _login(client, totp_code=totp_code)
    assert response.status_code == 200
    return {"Authorization": f"Bearer {response.json()['token']}"}


def _enable_totp(client):
    """走真实绑定链路：申请种子 → 用当前动态码启用；返回种子。"""
    headers = _bearer(client)
    issued = client.post("/admin/api/totp/bind", json={}, headers=headers).json()
    secret = issued["secret"]
    bound = client.post(
        "/admin/api/totp/bind", json={"secret": secret, "code": totp_tool.code_at(secret)}, headers=headers
    )
    assert bound.status_code == 200
    assert accounts.load().totp_enabled is True
    return secret


def _audit_rows(action: str):
    return store.fetch_all("SELECT * FROM admin_audit_log WHERE action = :action", {"action": action})


# ── 一、引导不再写种子，也不再把启用标记打开 ────────────────────

def test_bootstrap_leaves_totp_disabled_and_seedless(admin_engine, monkeypatch):
    monkeypatch.setenv("TA_ADMIN_SUPER_EMAIL", SUPER_EMAIL)
    monkeypatch.setenv("TA_ADMIN_SUPER_PASSWORD", SUPER_PASSWORD)
    # 旧环境里可能还留着这个变量：引导流程一律不看它。
    monkeypatch.setenv(DEAD_ENV_TOKEN, totp_tool.generate_secret())

    result = bootstrap.seed_from_env()

    assert result["created"] is True
    account = accounts.load()
    assert account.totp_enabled is False
    assert accounts.totp_secret(email=SUPER_EMAIL) is None
    assert (accounts_schema.primary().get("totp_secret") or "") == ""


def test_bootstrap_module_keeps_no_env_seed_symbol():
    assert not hasattr(bootstrap, "ENV_TOTP_SEED")
    assert DEAD_ENV_TOKEN not in bootstrap.__all__


def test_no_live_reference_to_the_env_seed_anywhere():
    """全仓只剩零命中：引导不再读环境里的种子，配置示例里也不再列这一项。"""
    offenders = []
    for path in list(PROJECT_ROOT.rglob("*")) + list(REPO_ROOT.glob("*.md")):
        if not path.is_file():
            continue
        text_path = str(path)
        if any(part in text_path for part in SKIP_PARTS):
            continue
        if path.suffix not in (".py", ".ts", ".tsx", ".js", ".md", ".example", ".yml", ".yaml", ".sh", ".cfg", ""):
            continue
        if path.name == Path(__file__).name:
            continue
        try:
            content = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if DEAD_ENV_TOKEN in content:
            offenders.append(text_path.replace(f"{REPO_ROOT}/", ""))
    assert offenders == []


# ── 二、账号未启用时只要验证码 + 密码 ────────────────────────────

def test_bootstrap_account_logs_in_without_a_dynamic_code(client, super_account, fixed_captcha):
    assert accounts.load().totp_enabled is False
    response = _login(client)
    assert response.status_code == 200
    assert response.json()["account"]["totp_enabled"] is False


# ── 三、启用之后：不填失败、填对成功、提示与另两类失败可区分 ──────

def test_enabled_account_needs_a_dynamic_code(client, super_account, fixed_captcha):
    secret = _enable_totp(client)

    missing = _login(client)
    assert missing.status_code == 401
    assert missing.json()["detail"] == admin_auth.TOTP_REQUIRED_MESSAGE
    assert missing.headers[admin_auth.TOTP_REQUIRED_HEADER] == "required"

    wrong = _login(client, totp_code="000000")
    assert wrong.status_code == 401
    assert wrong.json()["detail"] == admin_auth.TOTP_REQUIRED_MESSAGE

    good = _login(client, totp_code=totp_tool.code_at(secret))
    assert good.status_code == 200


def test_three_login_failures_do_not_share_one_message(client, super_account, fixed_captcha):
    _enable_totp(client)
    totp_fail = _login(client).json()["detail"]
    password_fail = _login(client, password="Wrong-Passw0rd!99").json()["detail"]
    captcha_fail = _login(client, code="ZZZZ").json()["detail"]
    assert len({totp_fail, password_fail, captcha_fail}) == 3
    assert totp_fail == admin_auth.TOTP_REQUIRED_MESSAGE
    assert password_fail == admin_auth.BAD_CREDENTIAL_MESSAGE
    assert captcha_fail in (admin_auth.CAPTCHA_WRONG_MESSAGE, admin_auth.CAPTCHA_REUSED_MESSAGE)


# ── 四、关闭端点 ───────────────────────────────────────────────

def test_disable_requires_a_token(client, super_account):
    response = client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD})
    assert response.status_code == 401


def test_disable_with_wrong_credentials_keeps_the_binding(client, super_account, fixed_captcha):
    secret = _enable_totp(client)
    headers = _bearer(client, totp_code=totp_tool.code_at(secret))

    wrong_password = client.post("/admin/api/totp/disable", json={"password": "Wrong-Passw0rd!99"}, headers=headers)
    assert wrong_password.status_code == 400
    assert accounts.load().totp_enabled is True

    wrong_code = client.post("/admin/api/totp/disable", json={"code": "000000"}, headers=headers)
    assert wrong_code.status_code == 400
    assert accounts.load().totp_enabled is True

    blank = client.post("/admin/api/totp/disable", json={}, headers=headers)
    assert blank.status_code == 400
    assert accounts.load().totp_enabled is True
    assert accounts.totp_secret(email=SUPER_EMAIL) == secret


def test_disable_with_the_current_password_clears_the_binding(client, super_account, fixed_captcha):
    secret = _enable_totp(client)
    headers = _bearer(client, totp_code=totp_tool.code_at(secret))

    response = client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers)
    assert response.status_code == 200
    assert response.json()["totp_enabled"] is False

    account = accounts.load()
    assert account.totp_enabled is False
    assert accounts.totp_secret(email=SUPER_EMAIL) is None

    rows = _audit_rows("admin.totp.disable")
    assert len(rows) == 1
    assert rows[0]["actor"] == SUPER_EMAIL
    assert rows[0]["target"] == SUPER_EMAIL
    assert '"totp_enabled": false' in str(rows[0]["after_json"])


def test_disable_accepts_a_dynamic_code_instead_of_the_password(client, super_account, fixed_captcha):
    secret = _enable_totp(client)
    headers = _bearer(client, totp_code=totp_tool.code_at(secret))
    response = client.post("/admin/api/totp/disable", json={"code": totp_tool.code_at(secret)}, headers=headers)
    assert response.status_code == 200
    assert accounts.load().totp_enabled is False


def test_disable_twice_is_rejected_without_a_second_audit(client, super_account, fixed_captcha):
    secret = _enable_totp(client)
    headers = _bearer(client, totp_code=totp_tool.code_at(secret))
    assert client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers).status_code == 200
    again = client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers)
    assert again.status_code == 400
    assert len(_audit_rows("admin.totp.disable")) == 1


def test_login_no_longer_asks_for_a_code_after_disable(client, super_account, fixed_captcha):
    secret = _enable_totp(client)
    headers = _bearer(client, totp_code=totp_tool.code_at(secret))
    assert client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers).status_code == 200

    response = _login(client)
    assert response.status_code == 200
    assert admin_auth.TOTP_REQUIRED_HEADER not in response.headers


# ── 五、关闭端点的二次校验与登录共用同一份失败计数 ────────────────

def _enabled_headers(client):
    """启用动态验证器后的令牌：绑定之后再登录要带当次动态码。"""
    secret = _enable_totp(client)
    return secret, _bearer(client, totp_code=totp_tool.code_at(secret))


def _login_log_reasons(reason: str):
    return store.fetch_all("SELECT result FROM admin_login_log WHERE reason = :reason", {"reason": reason})


def test_disable_guesses_land_in_the_login_failure_counter(client, super_account, fixed_captcha):
    """关验证器时的猜错与登录失败记在同一份计数里：同一次累计、同一个阈值。"""
    secret, headers = _enabled_headers(client)
    assert accounts.load().failed_count == 0

    for attempt in range(3):
        guess = client.post("/admin/api/totp/disable", json={"password": "Wrong-Passw0rd!99"}, headers=headers)
        assert guess.status_code == 400
        assert guess.json()["detail"] == admin_auth.DISABLE_WRONG_CREDENTIAL
        assert accounts.load().failed_count == attempt + 1

    assert accounts.load().totp_enabled is True
    assert accounts.totp_secret(email=SUPER_EMAIL) == secret


def test_disable_locks_after_max_failures_then_rejects_the_right_password(client, super_account, fixed_captcha):
    """跨过阈值即锁定：此后连正确口令也一律 423，绑定不会被继续试探拆掉。"""
    secret, headers = _enabled_headers(client)

    for _ in range(accounts.MAX_FAILURES - 1):
        early = client.post("/admin/api/totp/disable", json={"password": "Wrong-Passw0rd!99"}, headers=headers)
        assert early.status_code == 400
        assert "锁定" not in early.json()["detail"]

    fifth = client.post("/admin/api/totp/disable", json={"code": "000000"}, headers=headers)
    assert fifth.status_code == 423
    assert fifth.json()["detail"] == admin_auth.LOCKED_MESSAGE
    assert accounts.load().failed_count == accounts.MAX_FAILURES
    assert accounts.lock_seconds_left() > 0

    right = client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers)
    assert right.status_code == 423
    assert right.json()["detail"] == admin_auth.LOCKED_MESSAGE

    account = accounts.load()
    assert account.totp_enabled is True
    assert accounts.totp_secret(email=SUPER_EMAIL) == secret
    assert _audit_rows("admin.totp.disable") == []


def test_disable_guesses_are_logged_under_their_own_reason(client, super_account, fixed_captcha):
    """猜错与登录失败共用一个计数与阈值，但来源分开记：排查时能看出猜的是哪个端点。"""
    _, headers = _enabled_headers(client)
    for _ in range(accounts.MAX_FAILURES):
        client.post("/admin/api/totp/disable", json={"code": "000000"}, headers=headers)

    disable_guesses = _login_log_reasons(accounts.REASON_TOTP_DISABLE)
    assert len(disable_guesses) == accounts.MAX_FAILURES
    assert all(row["result"] == "fail" for row in disable_guesses)
    assert _login_log_reasons(accounts.REASON_BAD_CREDENTIAL) == []
    assert len(_login_log_reasons(accounts.REASON_LOCKED)) == 1


def test_disable_and_login_spend_one_shared_budget(client, super_account, fixed_captcha):
    """两个端点共用一个计数：关验证器错 4 次，登录再错 1 次就达到阈值。"""
    _, headers = _enabled_headers(client)
    for _ in range(accounts.MAX_FAILURES - 1):
        assert client.post("/admin/api/totp/disable", json={"password": "Wrong-Passw0rd!99"}, headers=headers).status_code == 400
    assert accounts.load().failed_count == accounts.MAX_FAILURES - 1

    assert _login(client, "Wrong-Passw0rd!99").status_code == 401
    assert accounts.load().failed_count == accounts.MAX_FAILURES

    locked = _login(client, SUPER_PASSWORD)
    assert locked.status_code == 423
    assert accounts.load().totp_enabled is True


def test_disable_success_clears_the_failure_counter(client, super_account, fixed_captcha):
    _, headers = _enabled_headers(client)
    for _ in range(accounts.MAX_FAILURES - 1):
        client.post("/admin/api/totp/disable", json={"password": "Wrong-Passw0rd!99"}, headers=headers)
    assert accounts.load().failed_count == accounts.MAX_FAILURES - 1

    ok = client.post("/admin/api/totp/disable", json={"password": SUPER_PASSWORD}, headers=headers)
    assert ok.status_code == 200
    account = accounts.load()
    assert account.failed_count == 0
    assert account.locked_until == ""


def test_disable_without_any_credential_does_not_consume_the_budget(client, super_account, fixed_captcha):
    """两项都空是客户端漏填，不是一次猜：不计数，免得界面小毛病把运营者自己锁在门外。"""
    _, headers = _enabled_headers(client)
    blank = client.post("/admin/api/totp/disable", json={}, headers=headers)
    assert blank.status_code == 400
    assert blank.json()["detail"] == admin_auth.DISABLE_MISSING_CREDENTIAL
    assert accounts.load().failed_count == 0
    assert accounts.load().totp_enabled is True


# ── 六、验证码出图：容器尺寸不变，字变宽，且不出血 ────────────────

def test_captcha_canvas_stays_216_by_76():
    assert (captcha_tool.WIDTH, captcha_tool.HEIGHT) == (216, 76)
    image = captcha_tool.render_png("ABCD", seed=7)
    width, height = struct.unpack(">II", image[16:24])
    assert (width, height) == (216, 76)


def test_login_page_still_shows_the_captcha_at_108_by_38():
    """前端显示尺寸是 2 倍图的一半：放大字号不许连着容器一起放大。"""
    source = (PROJECT_ROOT / "frontend/src/pages/admin/Login.tsx").read_text(encoding="utf-8")
    assert "width={108}" in source
    assert "height={38}" in source
    image_tag = source[source.index('className="admin-captcha"') - 40:source.index('className="admin-captcha"') + 200]
    assert "onClick" not in image_tag


def test_captcha_characters_grow_without_leaving_the_canvas():
    rng = random.Random(11)
    answer = captcha_tool.new_answer(rng)
    layer = captcha_tool._text_alpha(answer, rng)
    ink = [
        (index % captcha_tool.WIDTH, index // captcha_tool.WIDTH)
        for index, value in enumerate(layer)
        if value > 0.02
    ]
    assert ink, "文字层不能是空的"
    xs = [point[0] for point in ink]
    ys = [point[1] for point in ink]
    assert min(xs) >= 0 and max(xs) <= captcha_tool.WIDTH - 1
    assert min(ys) >= 0 and max(ys) <= captcha_tool.HEIGHT - 1


def test_captcha_characters_fill_more_of_the_canvas_than_before():
    """改前四个字只占 216px 的 55% 上下；改后要明显更宽，但左右仍要留边。"""
    widths = []
    for seed in range(12):
        rng = random.Random(seed)
        layer = captcha_tool._text_alpha(captcha_tool.new_answer(rng), rng)
        xs = [index % captcha_tool.WIDTH for index, value in enumerate(layer) if value > 0.02]
        widths.append(max(xs) - min(xs))
    assert min(widths) >= 130
    assert max(widths) <= captcha_tool.WIDTH - 2


def test_answer_never_carries_braces_and_keeps_the_charset():
    for seed in range(60):
        answer = captcha_tool.new_answer(random.Random(seed))
        assert len(answer) == captcha_tool.LENGTH
        assert "{" not in answer and "}" not in answer
        assert set(answer) <= set(captcha_tool.CHARSET)


def _decode_png_rows(image: bytes) -> tuple[int, int, bytes]:
    """只认自家出的 PNG：IHDR + 一张 IDAT + 每行 filter 0。"""
    assert image[:8] == b"\x89PNG\r\n\x1a\n"
    width, height = struct.unpack(">II", image[16:24])
    pos = 8
    raw = b""
    while pos < len(image):
        length = struct.unpack(">I", image[pos:pos + 4])[0]
        tag = image[pos + 4:pos + 8]
        body = image[pos + 8:pos + 8 + length]
        if tag == b"IDAT":
            raw += body
        pos += 12 + length
    scanlines = zlib.decompress(raw)
    assert len(scanlines) == height * (width * 3 + 1)
    return width, height, scanlines


def test_twenty_consecutive_captchas_decode():
    for _ in range(20):
        answer = captcha_tool.new_answer()
        width, height, scanlines = _decode_png_rows(captcha_tool.render_png(answer))
        assert (width, height) == (216, 76)
        stride = width * 3 + 1
        assert [scanlines[row * stride] for row in range(height)] == [0] * height
        assert set(scanlines[len(scanlines) // 2:]) != {0}


# ── 七、登录两段式 + 运营端二次验证全局开关（T5-1 / T5-2）────────

def test_first_stage_reports_totp_without_counting_a_failure(client, super_account, fixed_captcha):
    """第一段（只有账号口令 + 验证码）不验码也不记失败：连交三次 failed_count 不动。

    改前这段是「空码必验败 → 记一次失败」，用户正常输一次口令就离锁定近一步。
    """
    _enable_totp(client)
    accounts.reset_failures(email=SUPER_EMAIL)
    before = accounts.load().failed_count

    for _ in range(3):
        response = _login(client)
        assert response.status_code == 401
        assert response.json()["detail"] == admin_auth.TOTP_REQUIRED_MESSAGE
        assert response.headers[admin_auth.TOTP_REQUIRED_HEADER] == admin_auth.TOTP_REQUIRED_FLAG
        assert accounts.load().failed_count == before
        assert accounts.lock_seconds_left(accounts.load()) == 0


def test_second_stage_wrong_code_counts_one_failure(client, super_account, fixed_captcha):
    """第二段（带了非空动态码）验不过才算一次失败，计数 +1。"""
    secret = _enable_totp(client)
    accounts.reset_failures(email=SUPER_EMAIL)
    before = accounts.load().failed_count

    wrong = _login(client, totp_code="000000")
    assert wrong.status_code == 401
    assert wrong.headers[admin_auth.TOTP_REQUIRED_HEADER] == admin_auth.TOTP_REQUIRED_FLAG
    assert accounts.load().failed_count == before + 1

    good = _login(client, totp_code=totp_tool.code_at(secret))
    assert good.status_code == 200
    assert accounts.load().failed_count == 0


def test_stage_two_skips_the_consumed_captcha_with_a_dynamic_code(client, super_account, fixed_captcha):
    """第二段的动态码本身就是凭证：第一段把验证码消费掉之后，第二段不再依赖那张图。

    改前第二段仍强制验图形验证码，同一张已消费的图会判「已使用」；改后带非空 totp 直接放行。
    """
    secret = _enable_totp(client)
    first = _login(client)
    assert first.status_code == 401

    replay = client.post(
        "/admin/api/login",
        json={
            "email": SUPER_EMAIL,
            "password": SUPER_PASSWORD,
            "captcha": "ABCD",
            "totp": totp_tool.code_at(secret),
        },
    )
    assert replay.status_code == 200
    assert replay.json()["token"]


def test_stage_two_needs_no_captcha_cookie_at_all(client, super_account, fixed_captcha):
    """第二段完全不带验证码 Cookie / 答案也能登录：图形码只在第一段校验。"""
    secret = _enable_totp(client)
    client.cookies.clear()

    response = client.post(
        "/admin/api/login",
        json={
            "email": SUPER_EMAIL,
            "password": SUPER_PASSWORD,
            "captcha": "",
            "totp": totp_tool.code_at(secret),
        },
    )
    assert response.status_code == 200


def test_account_without_totp_cannot_skip_captcha_with_a_junk_code(client, super_account, fixed_captcha):
    """未启用二次验证的账号：塞一个非空 totp 也不算第二因子，验证码仍必须验。"""
    assert accounts.load().totp_enabled is False
    _fetch_captcha(client)

    response = client.post(
        "/admin/api/login",
        json={
            "email": SUPER_EMAIL,
            "password": SUPER_PASSWORD,
            "captcha": "ZZZZ",
            "totp": "123456",
        },
    )
    assert response.status_code == 400
    assert response.json()["detail"] in (admin_auth.CAPTCHA_WRONG_MESSAGE, admin_auth.CAPTCHA_REUSED_MESSAGE)
    assert accounts.load().failed_count == 0


def test_global_switch_off_skips_the_second_factor(client, super_account, fixed_captcha):
    """``FUSION_ADMIN_TOTP_REQUIRED=false``：已绑定 TOTP 的账号也跳过二次验证，直接签发令牌。"""
    _enable_totp(client)
    registry.save_overrides({admin_auth.TOTP_REQUIRED_SWITCH: "false"})

    response = _login(client)
    assert response.status_code == 200
    assert admin_auth.TOTP_REQUIRED_HEADER not in response.headers
    assert response.json()["account"]["totp_enabled"] is True

    # 恢复出厂值（未落库 = true）后，同一个账号又要求动态码。
    registry.clear_overrides()
    assert _login(client).status_code == 401


def test_global_switch_is_a_single_layer_boolean_switch():
    """开关登记在功能开关组：布尔、出厂开启、不下发用户端，且不在双层开关集合里。"""
    from admin import sysconfig
    from api.fusion import prefs

    spec = registry.CONFIG_ITEMS[admin_auth.TOTP_REQUIRED_SWITCH]
    assert spec["group"] == "switches"
    assert spec["type"] == "boolean"
    assert spec["default"] is True
    assert spec["frontend_visible"] is False
    assert spec["description"]

    admin_spec = sysconfig.item_spec(admin_auth.TOTP_REQUIRED_SWITCH)
    assert admin_spec["type"] == "boolean"
    assert admin_spec["default"] is True
    assert admin_spec["label"] == "运营端二次验证"
    assert "全局" in admin_spec["description"] and "仅限运营端" in admin_spec["description"]

    # 单层：用户端没有可自选的那一层，所以不能进双层集合。
    assert admin_auth.TOTP_REQUIRED_SWITCH not in prefs.DOUBLE_LAYER_KEYS


def test_global_switch_reads_the_console_value(client, super_account, fixed_captcha):
    """运营端在开关组里改这一行，登录判定立刻跟着走（同一份声明，不另写默认值）。"""
    from admin import sysconfig

    assert admin_auth.totp_required_by_policy() is True
    registry.save_overrides({admin_auth.TOTP_REQUIRED_SWITCH: "false"})
    assert admin_auth.totp_required_by_policy() is False
    registry.clear_overrides()
    assert admin_auth.totp_required_by_policy() is True
    assert sysconfig.nonsecret_value(admin_auth.TOTP_REQUIRED_SWITCH) is True
