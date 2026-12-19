"""运营端配置中心：分组配置的读写、凭据回显、导出与导入。

读、写、导出、导入要求 ``sys_config`` 权限点；凭据回显要求超级管理员，
并且配置项 ``FUSION_CREDENTIAL_ECHO`` 必须为真——缺任一条都拒绝。
凭据一律掩码下发，提交掩码占位符表示不改该项；导入导出的内容都不含任何密文项。
"""

from __future__ import annotations

import json
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException, Request, status as http_status
from pydantic import BaseModel, Field

from admin import sysconfig
from admin.accounts import AdminAccount
from admin.billing_store import InvalidPayload
from api.admin import support
from api.admin.deps import require_permission, require_super_admin


router = APIRouter(tags=["admin-config"])

REQUIRED_PERMISSION = "sys_config"

UPDATE_ACTION = "admin.sysconfig.update"
REVEAL_ACTION = "admin.sysconfig.reveal"
EXPORT_ACTION = "admin.sysconfig.export"
IMPORT_ACTION = "admin.sysconfig.import"
MODEL_TEST_ACTION = "admin.sysconfig.model_test"

ECHO_DISABLED = "凭据回显未开启（FUSION_CREDENTIAL_ECHO=false），开启后才能查看明文"
REVEAL_MESSAGE = "已解密，本次动作已写入操作审计"
#: 测试连接的总时长预算：两个模型共用一份，最坏不再叠加成「两次单次超时」。
MODEL_TEST_BUDGET_SEC = 60.0


class GroupUpdateRequest(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict, description="待保存的配置项")


class ImportRequest(BaseModel):
    content: Any = Field(default=None, description="导出文件内容，JSON 对象或对象字符串")


class ModelTestRequest(BaseModel):
    values: Dict[str, Any] = Field(default_factory=dict, description="页面当前表单值（未保存也测）")
    prompt: str = Field(default="你好", description="测试用最小提示词")


def model_presets() -> List[Dict[str, Any]]:
    """厂商预设下发给页面：真源是 registry.MODEL_PROVIDER_PRESETS，这里只换字段名。"""
    return [
        {
            "id": preset["id"],
            "label": preset["label"],
            "provider": preset["provider"],
            "baseUrl": preset["base_url"],
            "protocol": preset["protocol"],
            "editableBaseUrl": bool(preset["editable_base_url"]),
        }
        for preset in sysconfig.provider_presets()
    ]


@router.get("/config")
def read_config(
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """全部分组配置：密文项一律掩码；厂商预设一并下发，页面不另存一份。"""
    body = support.call_guarded(lambda: sysconfig.payload())
    body["model_presets"] = model_presets()
    body.update(support.viewer_payload(current))
    return body


@router.get("/config/{group}")
def read_config_group(
    group: str,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    group_body = support.call_guarded(lambda: sysconfig.public_group(group))
    return {"group": group_body, **support.viewer_payload(current)}


@router.put("/config/{group}")
def update_config_group(
    group: str,
    payload: GroupUpdateRequest,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """批量更新单组：掩码占位符表示不改该项，其余逐项校验后落库。"""
    if not payload.values:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="没有需要保存的配置项")
    result = support.call_guarded(
        lambda: sysconfig.save_group(group, payload.values, actor=current.email)
    )
    support.audit(
        current,
        UPDATE_ACTION,
        target=group,
        request=request,
        after={"keys": result.get("saved_keys"), "skipped": result.get("skipped")},
    )
    saved = int(result.get("saved") or 0)
    return {
        "ok": True,
        "message": f"已保存 {saved} 项",
        "saved": saved,
        "skipped": result.get("skipped"),
        "group": result.get("group"),
        **support.viewer_payload(current),
    }


@router.post("/config/{key}/reveal")
def reveal_config(
    key: str,
    request: Request,
    current: AdminAccount = Depends(require_super_admin),
) -> Dict[str, Any]:
    """凭据回显：超级管理员 + 回显开关双门禁，缺一条都拒绝；动作写审计。"""
    if not sysconfig.echo_enabled():
        raise HTTPException(status_code=http_status.HTTP_403_FORBIDDEN, detail=ECHO_DISABLED)
    item = support.call_guarded(lambda: sysconfig.reveal(key))
    support.audit(
        current,
        REVEAL_ACTION,
        target=str(key),
        request=request,
        after={"key": str(key), "field": item.get("label")},
    )
    return {
        "ok": True,
        "key": item.get("key"),
        "label": item.get("label"),
        "value": item.get("value"),
        "revealed_at": sysconfig.now_iso(),
        "message": REVEAL_MESSAGE,
        **support.viewer_payload(current),
    }


@router.post("/config/model/test")
def test_model_connection(
    payload: ModelTestRequest,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """模型接入连通性自检：用页面当前值各发一次最小调用，不写库、不改配置。

    同步路由跑在 FastAPI 的线程池里，两个模型各一次阻塞调用：总时长由 ``MODEL_TEST_BUDGET_SEC``
    封顶（共用一份预算），不让一次自检把线程池占成「两次超时」那么久。
    """
    prompt = (payload.prompt or "").strip() or "你好"
    try:
        result = sysconfig.probe_model(payload.values, prompt=prompt, budget=MODEL_TEST_BUDGET_SEC)
    except sysconfig.ModelAccessError as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except InvalidPayload as exc:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    support.audit(
        current,
        MODEL_TEST_ACTION,
        target="model",
        request=request,
        after={"models": [item.get("model") for item in result.get("results") or []]},
    )
    return {"ok": True, **result, **support.viewer_payload(current)}


@router.post("/config/export")
def export_config(
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """导出配置：内容只含非密项，密文项一个都不进文件。"""
    content, body = support.call_guarded(lambda: sysconfig.export_content())
    support.audit(
        current,
        EXPORT_ACTION,
        target="config",
        request=request,
        after={"keys": body.get("keys"), "excluded_secrets": body.get("excluded_secrets")},
    )
    return {
        "ok": True,
        "format": body.get("format"),
        "file_name": sysconfig.export_file_name(),
        "content": content,
        "keys": body.get("keys"),
        "excluded_secrets": body.get("excluded_secrets"),
        **support.viewer_payload(current),
    }


@router.post("/config/import")
def import_config(
    payload: ImportRequest,
    request: Request,
    current: AdminAccount = Depends(require_permission(REQUIRED_PERMISSION)),
) -> Dict[str, Any]:
    """导入配置：按项落库，掩码占位符与未知键跳过并回列。"""
    content = payload.content
    if isinstance(content, str):
        try:
            content = json.loads(content)
        except ValueError as exc:
            raise HTTPException(
                status_code=http_status.HTTP_400_BAD_REQUEST, detail=f"导入内容不是合法 JSON：{exc}"
            ) from exc
    if content is None:
        raise HTTPException(status_code=http_status.HTTP_400_BAD_REQUEST, detail="导入内容不能为空")
    result = support.call_guarded(lambda: sysconfig.import_payload(content, actor=current.email))
    support.audit(
        current,
        IMPORT_ACTION,
        target="config",
        request=request,
        after={
            "saved": result.get("saved"),
            "skipped": result.get("skipped"),
            "ignored": result.get("ignored"),
        },
    )
    saved = int(result.get("saved") or 0)
    return {
        "ok": True,
        "message": f"已导入 {saved} 项",
        "saved": saved,
        "skipped": result.get("skipped"),
        "ignored": result.get("ignored"),
        "groups": result.get("groups"),
        **support.viewer_payload(current),
    }
