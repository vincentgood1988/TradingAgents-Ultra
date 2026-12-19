"""发行版本读数：project.version 必须能被程序从 pyproject.toml 真实解析读出，并与锁定的发行版本一致。"""

from __future__ import annotations

import tomllib
from pathlib import Path

import pytest

#: 仓库根的 pyproject.toml（本文件位于 tests/fusion/ 下）。
PYPROJECT_PATH = Path(__file__).resolve().parents[2] / "pyproject.toml"


def read_project_version() -> str:
    """解析 pyproject.toml 的 [project].version 原文。"""
    with PYPROJECT_PATH.open("rb") as fh:
        project = tomllib.load(fh)["project"]
    return project["version"]


def test_project_version_is_current_release():
    version = read_project_version()
    assert version == "0.4.0", f"pyproject.toml 的 project.version 应为 0.4.0，实际读到 {version!r}"


def test_project_version_is_release_triplet():
    parts = read_project_version().split(".")
    assert len(parts) == 3, f"版本号应为三段式数字，实际读到 {read_project_version()!r}"
    assert all(part.isdigit() for part in parts)


def test_installed_metadata_version_matches_pyproject():
    metadata = pytest.importorskip("importlib.metadata")
    try:
        installed = metadata.version("tradingagents")
    except metadata.PackageNotFoundError:
        pytest.skip("当前环境未安装 tradingagents 发行包，元数据读数不可用")
    assert installed == read_project_version(), f"已安装元数据版本 {installed!r} 与 pyproject.toml 不一致"
