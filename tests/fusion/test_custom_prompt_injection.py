"""2D-3 返修：自定义分析提示怎么进分析提示（OCR ①② + 返修八 H1/M1）。

读数口径：

- ① 去重守卫只认本函数自己拼出来的那一段（备注末行）：备注里另有同名短词时，提示照样拼在尾部；
  同一请求装配两次，这段只出现一次；
- ② 服务端落库的提示是唯一来源：没存过提示时，请求体里的 ``user_prompt`` 不许生效；
  存过就是服务端那一段，客户端值一律不算数；
- ③（返修八 H1）提示要在所有上下文合并之后才拼：合并对备注是整段替换，先拼的提示会被盖掉；
- ④（返修八 M1）``user_prompt`` 不在对外请求模型上：客户端填了也不进分析，内部入口照旧能带；
- ⑤（返修九 ①）作业里两处装配各拼一次，吃的都是「没拼过提示」的那份请求上下文：
  提示在最终备注里只出现一次，且扛得住上下文合并。
"""

from __future__ import annotations

import inspect
from typing import Any, Dict, get_type_hints

import pytest

import api.main as api_main
from api.services import auth_service

# 底座真应用、临时库夹具与种子用户只有一份实现，在 test_d6_quota 里；这里只复用不另抄。
from test_d6_quota import base_user_app, quota_engine, seed_user  # noqa: F401 - 夹具按名字导入


def _assemble(notes: str, prompt: str) -> Dict[str, Any]:
    """按运行期真实装配顺序拼一次：先取请求上下文，再并提示。"""
    return api_main._with_custom_prompt({"user_notes": notes}, prompt)


# ── 判据 1：短提示词与备注撞名时仍然拼进去 ─────────────────────


@pytest.mark.parametrize(
    ("notes", "prompt"),
    [
        ("来源：持仓导入，需要关注风险", "关注风险"),
        ("来源：持仓导入（2026-11-14），需要关注风险", "关注风险"),
        ("来源：持仓导入，请按短线分析", "分析"),
        ("来源：持仓导入，长期关注 关注 这个说法", "关注"),
    ],
)
def test_a_short_prompt_that_already_appears_inside_notes_is_still_injected(notes: str, prompt: str) -> None:
    context = {"user_notes": notes}

    merged = api_main._with_custom_prompt(context, prompt)

    assert merged["user_notes"] == f"{notes}\n{prompt}"
    # 装配是复制一份再拼：传进来的那份上下文不许被就地改掉
    assert merged is not context
    assert context["user_notes"] == notes


def test_the_guard_only_looks_at_the_tail_it_appended_itself() -> None:
    """备注中间另有同名文本不算「已拼过」：只有末行与提示逐字相同时才跳过。"""
    notes = "来源：持仓导入，需要关注风险，用户自己在别处也写过 关注风险 这三个字"
    merged = _assemble(notes, "关注风险")

    assert merged["user_notes"].endswith("\n关注风险")
    assert merged["user_notes"] != notes


def test_notes_that_are_exactly_the_prompt_are_not_appended_again() -> None:
    """整段备注就是这句提示：它本来就在里面，再拼一遍只是重复。"""
    assert _assemble("关注", "关注")["user_notes"] == "关注"


# ── 判据 2：同一请求装配两次只出现一次 ─────────────────────────


@pytest.mark.parametrize("prompt", ["关注风险", "分析", "盯住毛利率"])
def test_assembling_the_same_request_twice_appends_the_prompt_once(prompt: str) -> None:
    once = _assemble("来源：持仓导入，需要关注风险", prompt)
    twice = api_main._with_custom_prompt(once, prompt)

    assert twice["user_notes"] == once["user_notes"]
    # 数的是「独占一行的提示」：备注原文里同名短词作为子串出现不算这一份
    assert twice["user_notes"].split("\n").count(prompt) == 1


def test_a_multi_line_prompt_is_appended_once_too() -> None:
    """提示本身带换行：二次装配同样只拼一遍（尾部判据是整段，不按行数猜）。"""
    notes = "来源：持仓导入，需要关注风险"
    prompt = "第一条：盯住毛利率\n第二条：看经营现金流"

    once = _assemble(notes, prompt)
    twice = api_main._with_custom_prompt(once, prompt)

    assert once["user_notes"] == f"{notes}\n{prompt}"
    assert twice["user_notes"] == once["user_notes"]


def test_an_empty_prompt_changes_nothing() -> None:
    context = {"user_notes": "来源：持仓导入"}

    assert api_main._with_custom_prompt(context, "") is context
    assert api_main._with_custom_prompt(context, None) is context


def test_a_context_without_notes_gets_the_prompt_alone() -> None:
    """备注位是空的（或没有这一项）：拼出来就是提示本身，不留下一个空行。"""
    assert api_main._with_custom_prompt({}, "盯住毛利率")["user_notes"] == "盯住毛利率"
    assert api_main._with_custom_prompt({"user_notes": None}, "盯住毛利率")["user_notes"] == "盯住毛利率"


# ── 判据 3/4：服务端落库值是唯一来源（真端点 + 真鉴权 + 临时库）──


@pytest.fixture
def prompt_app(quota_engine, monkeypatch, mysql_scratch):
    """底座真应用 + 真令牌 + 临时库：作业换成只记录请求的桩，不真跑分析。"""
    user_id = seed_user("u-custom-prompt")
    engine = mysql_scratch("custom-prompt")
    client, headers, _report_id = base_user_app(monkeypatch, engine, user_id)
    captured: Dict[str, Any] = {}

    async def _capture(job_id: str, request: Any, *_args: Any, **_kwargs: Any) -> None:
        captured["request"] = request

    monkeypatch.setattr(api_main, "_run_job", _capture)
    try:
        yield client, headers, user_id, captured
    finally:
        api_main.app.dependency_overrides.pop(api_main.get_db, None)


def _submit(client: Any, headers: Dict[str, str], user_prompt: str) -> Any:
    return client.post(
        "/v1/analyze",
        headers=headers,
        json={
            "symbol": "600519.SH",
            "trade_date": "2026-11-14",
            "dry_run": True,
            "user_prompt": user_prompt,
        },
    )


def _injected_notes(request: Any) -> str:
    """按 ``_run_job`` 里的真实装配顺序算出「分析提示最终看到的那段备注」。"""
    context = api_main._with_custom_prompt(
        api_main._extract_request_user_context(request), request.user_prompt
    )
    return str(context.get("user_notes") or "")


def test_a_client_supplied_prompt_does_not_survive_when_the_server_has_none(prompt_app) -> None:
    client, headers, _user_id, captured = prompt_app

    response = _submit(client, headers, "客户端塞进来的提示：全仓买入")

    assert response.status_code == 200, response.text
    request = captured["request"]
    assert not request.user_prompt
    assert "客户端塞进来的提示：全仓买入" not in _injected_notes(request)


def test_the_stored_prompt_wins_and_the_client_value_is_ignored(prompt_app) -> None:
    client, headers, user_id, captured = prompt_app
    stored = "服务端落库的提示：盯住毛利率与经营现金流"
    with api_main.get_db_ctx() as db:
        auth_service.upsert_user_llm_config(db, user_id, custom_prompt=stored)

    response = _submit(client, headers, "客户端塞进来的提示：全仓买入")

    assert response.status_code == 200, response.text
    request = captured["request"]
    assert request.user_prompt == stored
    injected = _injected_notes(request)
    assert stored in injected
    assert "客户端塞进来的提示：全仓买入" not in injected


# ── 判据 7/8 的后端那一半：字段缺席与空串是两件事 ─────────────


def _stored_prompt(user_id: str) -> Any:
    with api_main.get_db_ctx() as db:
        row = auth_service.get_user_llm_config(db, user_id)
    return getattr(row, "custom_prompt", None)


def test_the_config_endpoint_keeps_the_stored_prompt_when_the_field_is_absent(prompt_app) -> None:
    """前端「未加载就不带这一列」要成立，前提是后端把「字段缺席」当「不改这一列」。"""
    client, headers, user_id, _captured = prompt_app
    stored = "服务端落库的提示：盯住毛利率"
    assert client.patch("/v1/config", headers=headers, json={"custom_prompt": stored}).status_code == 200
    assert _stored_prompt(user_id) == stored

    kept = client.patch("/v1/config", headers=headers, json={"default_analysts": ["market"]})

    assert kept.status_code == 200, kept.text
    assert _stored_prompt(user_id) == stored


def test_an_empty_string_is_how_the_user_clears_the_prompt(prompt_app) -> None:
    """前端「加载后清空要能发空串」要成立，前提是后端把空串落成 NULL（而不是当成没传）。"""
    client, headers, user_id, _captured = prompt_app
    stored = "服务端落库的提示：盯住毛利率"
    assert client.patch("/v1/config", headers=headers, json={"custom_prompt": stored}).status_code == 200

    cleared = client.patch("/v1/config", headers=headers, json={"custom_prompt": ""})

    assert cleared.status_code == 200, cleared.text
    assert _stored_prompt(user_id) is None


# ── 判据 5（返修八 H1）：提示扛得住后续的上下文合并 ─────────────


def test_a_merge_that_replaces_notes_cannot_knock_the_prompt_out() -> None:
    """先拼再合并的形态会整段丢掉提示：这就是要拦住的写法，不是假想。"""
    prompt = "盯住毛利率与经营现金流"
    prompt_first = api_main._with_custom_prompt({"user_notes": "来源：持仓导入"}, prompt)
    # 合并对 user_notes 是整段替换：带备注的那一份排在前面时，先拼的提示跟着整段没了
    merged_after = api_main._merge_user_context_payload(
        {"user_notes": "意图提取：关注分红"}, prompt_first
    )
    assert prompt not in merged_after["user_notes"]

    # 合并完再拼：提示一定在最终备注里，且是末行
    final = api_main._compose_final_user_context(prompt_first, {"user_notes": "意图提取：关注分红"}, prompt)
    assert final["user_notes"].split("\n")[-1] == prompt
    assert prompt in final["user_notes"]


def test_the_final_notes_are_built_after_every_merge() -> None:
    """推断出的上下文里带备注时，最终送进分析的备注里仍有用户提示（数量仍是 1）。"""
    prompt = "盯住毛利率"
    payload = api_main._with_custom_prompt({"user_notes": "来源：持仓导入（同花顺）"}, prompt)
    inferred = {"user_notes": "意图提取：用户提到过要关注分红", "objective": "建仓"}

    final = api_main._compose_final_user_context(payload, inferred, prompt)

    assert prompt in final["user_notes"]
    assert final["user_notes"].split("\n").count(prompt) == 1
    # 推断出来的结构化字段照旧合并进来，这一层没被提示的注入改掉
    assert final["objective"] == "建仓"


def test_injecting_twice_at_the_final_step_is_idempotent() -> None:
    """合并前拼过一次时，第二次拼不许重复：末行去重照旧生效。"""
    prompt = "盯住毛利率"
    payload = api_main._with_custom_prompt({"user_notes": "来源：持仓导入"}, prompt)
    once = api_main._compose_final_user_context(payload, {"objective": "观察"}, prompt)
    twice = api_main._compose_final_user_context(once, {"objective": "观察"}, prompt)

    assert once["user_notes"] == twice["user_notes"]
    assert once["user_notes"].split("\n").count(prompt) == 1


def test_a_context_without_inferred_notes_is_unchanged() -> None:
    """推断结果为空（多数请求都是这样）：提示照旧拼在备注末尾，一个字都不多。"""
    final = api_main._compose_final_user_context({"user_notes": "来源：持仓导入"}, {}, "盯住毛利率")

    assert final["user_notes"] == "来源：持仓导入\n盯住毛利率"


# ── 判据 5 的副作用面（返修九 ③）：面板迁移那一笔只动提示，不探活、不预热 ────


def test_a_prompt_only_patch_does_not_probe_or_warm(prompt_app, monkeypatch) -> None:
    """面板迁移发的是「只带提示 + warmup:false」：不许带出探活、预热这类副作用。

    探活只在带了 api_key 时发生，预热只在 warmup 为真时发生——面板这一笔两项都不带，
    所以用户在对话里第一次提交时不会凭空多出一次模型调用。
    """
    client, headers, user_id, _captured = prompt_app
    probes = []
    monkeypatch.setattr(
        api_main, "_probe_runtime_config", lambda cfg: probes.append(cfg) or {"status": "skipped"}
    )

    migrated = client.patch(
        "/v1/config",
        headers=headers,
        json={"custom_prompt": "盯住毛利率", "warmup": False, "force_warmup": False},
    )

    assert migrated.status_code == 200, migrated.text
    assert probes == []
    assert migrated.json()["warmup"]["status"] == "disabled"
    assert _stored_prompt(user_id) == "盯住毛利率"
    # 模型相关的列一个都没被这笔带走
    applied = migrated.json()["applied"]
    for key in ("llm_provider", "deep_think_llm", "quick_think_llm", "backend_url", "api_key"):
        assert key not in applied


# ── 判据 6（返修八 M1）：对外请求模型不再收这个字段 ─────────────


def test_the_public_request_model_does_not_carry_the_prompt_field() -> None:
    assert "user_prompt" not in api_main.AnalyzeRequest.model_fields
    # 内部装配用的那一份才带它：定时任务与对话入口由后端写入
    assert "user_prompt" in api_main.InternalAnalyzeRequest.model_fields
    # 端点收的就是对外那一份：客户端填什么都不进模型
    assert get_type_hints(api_main.analyze)["request"] is api_main.AnalyzeRequest


def test_the_openapi_schema_does_not_advertise_the_prompt_field() -> None:
    schema = api_main.app.openapi()
    properties = schema["components"]["schemas"]["AnalyzeRequest"]["properties"]
    assert "user_prompt" not in properties
    # 这一笔没有把别的字段带丢
    for key in ("symbol", "query", "dry_run", "user_notes", "objective"):
        assert key in properties


def test_an_internal_request_can_still_carry_the_prompt() -> None:
    """批量、持仓这些内部入口照旧构造对外那一份；带提示的那一份只在后端内部用。"""
    plain = api_main.AnalyzeRequest(symbol="600519.SH", trade_date="2026-11-14")
    assert not hasattr(plain, "user_prompt")
    internal = api_main.InternalAnalyzeRequest(**plain.model_dump(), user_prompt="盯住毛利率")
    assert internal.user_prompt == "盯住毛利率"
    assert internal.symbol == "600519.SH"


# ── 判据 1/2（返修九 ①）：两条装配路各拼一次，最终备注里提示只出现一遍 ─────


def _prompt_lines(notes: str, prompt: str) -> int:
    """数「独占一行的提示」：备注原文里同名短词作为子串出现不算这一份。"""
    return notes.split("\n").count(prompt)


def test_inferred_notes_present_the_prompt_appears_once_and_survives() -> None:
    """推断上下文也带备注：合并之后提示仍在，且只出现一次。"""
    prompt = "盯住毛利率"
    request_context = {"user_notes": "来源：持仓导入（同花顺）"}
    inferred = {"user_notes": "意图提取：用户提到过要关注分红", "objective": "建仓"}

    final = api_main._compose_final_user_context(request_context, inferred, prompt)

    assert prompt in final["user_notes"]
    assert _prompt_lines(final["user_notes"], prompt) == 1
    assert final["user_notes"].split("\n")[-1] == prompt
    assert final["objective"] == "建仓"


def test_inferred_notes_absent_the_prompt_appears_once() -> None:
    request_context = {"user_notes": "来源：持仓导入"}

    final = api_main._compose_final_user_context(request_context, {}, "盯住毛利率")

    assert final["user_notes"] == "来源：持仓导入\n盯住毛利率"
    assert _prompt_lines(final["user_notes"], "盯住毛利率") == 1


def test_the_two_assembly_paths_of_a_job_inject_the_prompt_once_each() -> None:
    """作业里两处装配（无 query 的直跑、有 query 的合并后）各拼一次：分别读都只有一份。"""
    prompt = "第一条：盯住毛利率\n第二条：看经营现金流"
    request_context = {"user_notes": "来源：持仓导入"}

    direct = api_main._with_custom_prompt(request_context, prompt)
    composed = api_main._compose_final_user_context(
        request_context, {"user_notes": "意图提取：关注分红"}, prompt
    )

    for payload in (direct, composed):
        assert prompt in payload["user_notes"]
        assert payload["user_notes"].count(prompt) == 1
    # 原始上下文没被就地改掉：合并那一路吃的是同一份，拼过的结果不许回流
    assert request_context["user_notes"] == "来源：持仓导入"


def test_the_job_does_not_feed_the_injected_payload_back_into_the_injection() -> None:
    """接线检查：两处装配都吃「没拼过提示」的原始上下文。

    吃回已经拼过的那一份，就等于把「提示只出现一次」交给末行去重兜底——去重一旦不成立
    （备注尾巴被谁改一个字），提示就被追加第二遍。这里钉的是接线本身。
    """
    source = inspect.getsource(api_main._run_job_inner)
    flat = " ".join(source.split())

    assert "user_context_payload = _with_custom_prompt( request_user_context," in flat
    assert "_compose_final_user_context( request_user_context," in flat
    # 拼出来的那一份不许再喂回任何一处拼接
    assert "_with_custom_prompt( user_context_payload" not in flat
    assert "_compose_final_user_context( user_context_payload" not in flat


def test_the_stored_prompt_survives_the_inferred_context_in_the_real_endpoint(prompt_app) -> None:
    """真端点跑一遍：端点在取到推断上下文之后再拼提示，最终备注里仍有服务端那一份。"""
    client, headers, user_id, captured = prompt_app
    stored = "服务端落库的提示：盯住毛利率"
    with api_main.get_db_ctx() as db:
        auth_service.upsert_user_llm_config(db, user_id, custom_prompt=stored)

    response = _submit(client, headers, "")

    assert response.status_code == 200, response.text
    request = captured["request"]
    # 端点把对外模型换成了内部那一份，提示是服务端写的
    assert isinstance(request, api_main.InternalAnalyzeRequest)
    payload = api_main._with_custom_prompt(
        api_main._extract_request_user_context(request), request.user_prompt
    )
    final = api_main._compose_final_user_context(
        payload, {"user_notes": "意图提取：用户提到过关注分红"}, request.user_prompt
    )
    assert stored in final["user_notes"]
    assert final["user_notes"].split("\n")[-1] == stored


# ── 同一张表上的另外两列：钉钉 / 飞书用户级 webhook ─────────────
#
# 这两条用例与本文件的提示词主题无关，之所以落在这里：它要的就是本文件现成的那套
# 「底座真应用 + 真令牌 + 临时库」夹具（`prompt_app`），而新建文件不被允许。
# 断言的东西与上面那两条配置列用例同形：PATCH 写进去、GET 读回来、明文不出响应。


def _stored_webhook(user_id: str, column: str) -> Any:
    with api_main.get_db_ctx() as db:
        row = auth_service.get_user_llm_config(db, user_id)
    return getattr(row, column, None)


@pytest.mark.parametrize(
    ("field", "column", "url", "has_field", "display_field"),
    [
        (
            "dingtalk_webhook_url",
            "dingtalk_webhook_encrypted",
            "https://oapi.dingtalk.com/robot/send?access_token=DINGTALK-SECRET",
            "has_dingtalk_webhook",
            "dingtalk_webhook_display",
        ),
        (
            "feishu_webhook_url",
            "feishu_webhook_encrypted",
            "https://open.feishu.cn/open-apis/bot/v2/hook/FEISHU-SECRET",
            "has_feishu_webhook",
            "feishu_webhook_display",
        ),
    ],
)
def test_config_endpoint_stores_user_webhook_encrypted_and_echoes_only_a_mask(
    prompt_app, field: str, column: str, url: str, has_field: str, display_field: str
) -> None:
    client, headers, user_id, _captured = prompt_app

    saved = client.patch("/v1/config", headers=headers, json={field: url})

    assert saved.status_code == 200, saved.text
    # 只填一个 webhook 不许把模型预热带起来：那会让「保存机器人地址」变成一次后台 LLM 调用
    assert saved.json()["warmup"]["triggered"] is False
    # 响应里不许出现明文（PATCH 的 applied 与 GET 的回显都算）
    secret = url.rsplit("/", 1)[-1]
    assert secret not in saved.text
    stored = _stored_webhook(user_id, column)
    assert stored and stored != url, "落库必须是密文，不是明文地址"
    assert auth_service.decrypt_secret(stored) == url

    echoed = client.get("/v1/config", headers=headers)
    assert echoed.status_code == 200
    body = echoed.json()
    assert body[has_field] is True
    assert secret not in echoed.text
    assert body[display_field].startswith("https://")
    assert url.split("//", 1)[1].split("/", 1)[0] in body[display_field]


def test_config_endpoint_refuses_a_webhook_on_a_foreign_host(prompt_app) -> None:
    """用户级 webhook 只收两个平台的官方域名：任意 https 地址等于替服务端发起请求的口子。"""
    client, headers, user_id, _captured = prompt_app

    rejected = client.patch(
        "/v1/config", headers=headers, json={"dingtalk_webhook_url": "https://evil.example.com/hook"}
    )

    assert rejected.status_code == 400, rejected.text
    assert "oapi.dingtalk.com" in rejected.json()["detail"]
    assert _stored_webhook(user_id, "dingtalk_webhook_encrypted") is None


def test_config_endpoint_can_clear_a_user_webhook(prompt_app) -> None:
    client, headers, user_id, _captured = prompt_app
    url = "https://oapi.dingtalk.com/robot/send?access_token=DINGTALK-SECRET"
    assert client.patch("/v1/config", headers=headers, json={"dingtalk_webhook_url": url, "warmup": False}).status_code == 200

    cleared = client.patch("/v1/config", headers=headers, json={"clear_dingtalk_webhook": True, "warmup": False})

    assert cleared.status_code == 200, cleared.text
    assert _stored_webhook(user_id, "dingtalk_webhook_encrypted") is None
    assert client.get("/v1/config", headers=headers).json()["has_dingtalk_webhook"] is False


@pytest.mark.parametrize(
    ("field", "clear_field", "column", "has_field", "url"),
    [
        (
            "dingtalk_webhook_url",
            "clear_dingtalk_webhook",
            "dingtalk_webhook_encrypted",
            "has_dingtalk_webhook",
            "https://oapi.dingtalk.com/robot/send?access_token=DINGTALK-SECRET",
        ),
        (
            "feishu_webhook_url",
            "clear_feishu_webhook",
            "feishu_webhook_encrypted",
            "has_feishu_webhook",
            "https://open.feishu.cn/open-apis/bot/v2/hook/FEISHU-SECRET",
        ),
    ],
)
def test_a_clear_request_is_not_blocked_by_a_stale_url_in_the_same_body(
    prompt_app, field: str, clear_field: str, column: str, has_field: str, url: str
) -> None:
    """只清空：请求体里顺带一份旧的非官方域名，也不许把「清空」这个动作挡在 400 外面。

    判别力：清空判断挪到校验之后，这条会重新变红（旧值先被域名校验拒掉，地址留在库里）。
    """
    client, headers, user_id, _captured = prompt_app
    assert client.patch("/v1/config", headers=headers, json={field: url, "warmup": False}).status_code == 200
    assert _stored_webhook(user_id, column) is not None

    cleared = client.patch(
        "/v1/config",
        headers=headers,
        json={
            clear_field: True,
            field: "https://legacy.example.com/robot/send?access_token=STALE-VALUE",
            "warmup": False,
        },
    )

    assert cleared.status_code == 200, cleared.text
    assert _stored_webhook(user_id, column) is None
    assert client.get("/v1/config", headers=headers).json()[has_field] is False


@pytest.mark.parametrize(
    ("field", "column", "url", "detail_fragment"),
    [
        (
            "dingtalk_webhook_url",
            "dingtalk_webhook_encrypted",
            "https://oapi.dingtalk.com:443/robot/send?access_token=DINGTALK-SECRET",
            "端口",
        ),
        (
            "dingtalk_webhook_url",
            "dingtalk_webhook_encrypted",
            "https://someone@oapi.dingtalk.com/robot/send?access_token=DINGTALK-SECRET",
            "用户信息",
        ),
        (
            "feishu_webhook_url",
            "feishu_webhook_encrypted",
            "https://open.feishu.cn:443/open-apis/bot/v2/hook/FEISHU-SECRET",
            "端口",
        ),
        (
            "feishu_webhook_url",
            "feishu_webhook_encrypted",
            "https://someone@open.feishu.cn/open-apis/bot/v2/hook/FEISHU-SECRET",
            "用户信息",
        ),
    ],
)
def test_config_endpoint_refuses_a_user_webhook_carrying_a_port_or_user_info(
    prompt_app, field: str, column: str, url: str, detail_fragment: str
) -> None:
    """带端口、带用户信息一律 400：官方域名之外的那两种写法下游请求库怎么处理并不确定。"""
    client, headers, user_id, _captured = prompt_app

    rejected = client.patch("/v1/config", headers=headers, json={field: url, "warmup": False})

    assert rejected.status_code == 400, rejected.text
    assert detail_fragment in rejected.json()["detail"]
    assert _stored_webhook(user_id, column) is None
