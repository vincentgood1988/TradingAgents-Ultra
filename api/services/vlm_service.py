"""Generic Vision Language Model service.

凭据只认运营端密文（``admin_config`` 的 ``sysconfig.TA_VLM_API_KEY`` 行）；端点、模型名、
协议与图片编码方式写死在代码里，不读环境变量，也不做成可配项（Boss 2026-11-26 裁定）。
"""
from __future__ import annotations

import base64
import logging
from typing import Any

logger = logging.getLogger(__name__)

#: 视觉模型接入的非密参数：智谱免费模型与它的 OpenAI 兼容端点，不需要人手填。
VLM_BASE_URL = "https://open.bigmodel.cn/api/paas/v4"
VLM_MODEL = "glm-4.6v-flash"
VLM_PROVIDER = "openai"


def get_vlm_config() -> dict[str, str]:
    """视觉模型配置：Key 只从运营端密文行取（运营端「平台兜底模型接入」）。"""
    from admin.runtime_config import runtime_value

    api_key = runtime_value(("TA_VLM_API_KEY",))
    if not api_key:
        raise ValueError("配置未完成，请先完成模型凭据配置后重试")
    return {
        "provider": VLM_PROVIDER,
        "api_key": api_key,
        "base_url": VLM_BASE_URL,
        "model": VLM_MODEL,
    }


def call_vlm(
    image_bytes: bytes,
    prompt: str,
    content_type: str = "image/png",
) -> str:
    """Send an image + text prompt to the configured VLM and return raw text response."""
    config = get_vlm_config()
    provider = config.get("provider", "openai")
    base64_image = base64.b64encode(image_bytes).decode("utf-8")
    media_type = content_type or "image/png"

    if provider == "anthropic":
        return _call_anthropic(base64_image, media_type, prompt, config)
    return _call_openai_compatible(base64_image, media_type, prompt, config)


def _call_openai_compatible(base64_image: str, media_type: str, prompt: str, config: dict) -> str:
    from openai import OpenAI
    client = OpenAI(
        api_key=config["api_key"],
        base_url=config.get("base_url") or None,
    )
    # 智谱这条通道收裸 base64（不认数据 URI 前缀），编码方式写死在代码里。
    image_url = base64_image

    response = client.chat.completions.create(
        model=config.get("model", "glm-4.6v-flash"),
        messages=[
            {"role": "user", "content": [
                {"type": "text", "text": prompt},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]},
        ],
        max_tokens=2000,
    )
    raw = response.choices[0].message.content or ""
    logger.info("[vlm] response (first 300 chars): %s", raw[:300])
    return raw


def _call_anthropic(base64_image: str, media_type: str, prompt: str, config: dict) -> str:
    import anthropic
    client = anthropic.Anthropic(api_key=config["api_key"])
    response = client.messages.create(
        model=config.get("model", "claude-sonnet-4-20250514"),
        max_tokens=2000,
        messages=[
            {"role": "user", "content": [
                {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": base64_image}},
                {"type": "text", "text": prompt},
            ]},
        ],
    )
    raw = response.content[0].text if response.content else ""
    logger.info("[vlm] response (first 300 chars): %s", raw[:300])
    return raw
