"""前端 hooks 目录不留无引用模块：已删的 SSE hook 文件不回来，源码里也搜不到它。"""

from __future__ import annotations

from pathlib import Path

SRC = Path(__file__).resolve().parents[2] / "frontend" / "src"


def test_use_sse_hook_file_is_removed():
    assert not (SRC / "hooks" / "useSSE.ts").exists()


def test_use_sse_hook_has_no_reference_in_source():
    offenders = [
        str(path.relative_to(SRC))
        for path in SRC.rglob("*")
        if path.is_file()
        and path.suffix in {".ts", ".tsx"}
        and "useSSE" in path.read_text(encoding="utf-8")
    ]
    assert offenders == []
