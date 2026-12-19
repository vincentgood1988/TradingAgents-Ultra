"""上游遥测与上游站点引用的守卫：仓库文本里不留指向上游站点的字符串，无引用的 hook 文件不回来。"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import api.main as api_main

REPO = Path(__file__).resolve().parents[3]
PROJECT = REPO / "TradingAgents"
FRONTEND_SRC = PROJECT / "frontend" / "src"
EMAIL_SERVICE = PROJECT / "api" / "services" / "email_report_service.py"
VERCEL_CONFIG = PROJECT / "frontend" / "vercel.json"
ANALYZE_SCRIPT = PROJECT / "skills" / "tradingagents-analysis" / "scripts" / "analyze.sh"

SKIP_DIRS = {
    ".git",
    "__pycache__",
    "node_modules",
    "venv",
    ".venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
}

UPSTREAM_HOST = "app." + "510168" + ".xyz"
UPSTREAM_API_HOST = "api." + "510168" + ".xyz"
VERSION_STATS_FN = "_report_version" + "_stats"
TYPE_WRITER = "useType" + "Writer"
STREAMING_HOOK = "useStreaming" + "Section"

SOURCE_SUFFIXES = {".py", ".ts", ".tsx", ".js", ".jsx"}


def _iter_files(suffixes: set[str] | None = None):
    for path in REPO.rglob("*"):
        if not path.is_file():
            continue
        if any(part in SKIP_DIRS for part in path.relative_to(REPO).parts):
            continue
        if suffixes is not None and path.suffix not in suffixes:
            continue
        try:
            yield path, path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue


def test_upstream_host_absent_from_repo_text():
    offenders = [
        str(path.relative_to(REPO))
        for path, text in _iter_files()
        if UPSTREAM_HOST in text
    ]
    assert offenders == []


def test_version_stats_reporter_absent_from_python_sources():
    assert not hasattr(api_main, VERSION_STATS_FN)
    offenders = [
        str(path.relative_to(REPO))
        for path, text in _iter_files({".py"})
        if VERSION_STATS_FN in text
    ]
    assert offenders == []


def test_email_sponsor_link_uses_placeholder_domain():
    source = EMAIL_SERVICE.read_text(encoding="utf-8")
    assert UPSTREAM_HOST not in source
    assert '<a href="https://example.com" style="color:#3b82f6;text-decoration:none;">&#10084;&#65039; 赞助支持</a>' in source


def test_type_writer_hook_file_is_removed():
    assert not (FRONTEND_SRC / "hooks" / (TYPE_WRITER + ".ts")).exists()


def test_type_writer_hook_absent_from_frontend_sources():
    offenders = [
        str(path.relative_to(REPO))
        for path, text in _iter_files(SOURCE_SUFFIXES)
        if TYPE_WRITER in text or STREAMING_HOOK in text
    ]
    assert offenders == []


def test_upstream_api_host_absent_from_repo_text():
    offenders = [
        str(path.relative_to(REPO))
        for path, text in _iter_files()
        if UPSTREAM_API_HOST in text
    ]
    assert offenders == []


def test_vercel_rewrites_keep_requests_on_own_host():
    rewrites = json.loads(VERCEL_CONFIG.read_text(encoding="utf-8"))["rewrites"]
    assert [
        rewrite for rewrite in rewrites if rewrite["source"].startswith("/uploads/")
    ] == []
    assert all(rewrite["destination"].startswith("/") for rewrite in rewrites)


def test_vercel_spa_fallback_kept():
    rewrites = json.loads(VERCEL_CONFIG.read_text(encoding="utf-8"))["rewrites"]
    assert {
        "source": "/((?!assets/|uploads/|vite.svg|favicon.ico).*)",
        "destination": "/index.html",
    } in rewrites


def test_analyze_script_requires_api_url_env():
    source = ANALYZE_SCRIPT.read_text(encoding="utf-8")
    assert 'API_URL="${TRADINGAGENTS_API_URL:?请设置 TRADINGAGENTS_API_URL 环境变量}"' in source
    assert "TRADINGAGENTS_API_URL:-" not in source


def test_analyze_script_fails_closed_without_api_url():
    env = {key: value for key, value in os.environ.items() if key != "TRADINGAGENTS_API_URL"}
    env["TRADINGAGENTS_TOKEN"] = "ta-sk-test"
    proc = subprocess.run(
        ["bash", str(ANALYZE_SCRIPT), "600519.SH"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert proc.returncode != 0
    assert "TRADINGAGENTS_API_URL" in proc.stdout + proc.stderr
