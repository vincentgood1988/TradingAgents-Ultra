"""架构边界验收：单向依赖、端点与表不减少、新表带前缀、二期源不引用。"""

from __future__ import annotations

import re
from pathlib import Path

BASE = Path(__file__).resolve().parents[2]


def _python_files(*roots):
    for root in roots:
        for path in (BASE / root).rglob("*.py"):
            if "__pycache__" in path.parts or ".venv" in path.parts:
                continue
            if "api/fusion" in str(path.relative_to(BASE)):
                continue
            yield path


def test_fusion_is_only_imported_from_api_fusion():
    pattern = re.compile(r"^\s*(from fusion|import fusion)")
    offenders = []
    for path in _python_files("api", "tradingagents", "scheduler"):
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if pattern.search(line):
                offenders.append(f"{path.relative_to(BASE)}:{number}:{line.strip()}")
    assert offenders == []


def test_base_endpoint_count_does_not_shrink():
    text = (BASE / "api/main.py").read_text(encoding="utf-8")
    assert len(re.findall(r"^@app\.", text, flags=re.MULTILINE)) >= 54


def test_base_table_count_does_not_shrink():
    text = (BASE / "api/database.py").read_text(encoding="utf-8")
    assert text.count("__tablename__") >= 11


def test_every_fusion_table_carries_prefix():
    offenders = []
    for path in (BASE / "fusion").rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line in text.splitlines():
            if "CREATE TABLE" in line and "fusion_" not in line:
                offenders.append(f"{path.name}:{line.strip()}")
    assert offenders == []


def test_phase_two_sources_are_not_referenced():
    offenders = []
    for path in _python_files("api", "tradingagents", "scheduler", "fusion"):
        text = path.read_text(encoding="utf-8")
        if "PanWatch" in text or "Sequoia" in text:
            offenders.append(str(path.relative_to(BASE)))
    for path in (BASE / "frontend/src").rglob("*.ts*"):
        text = path.read_text(encoding="utf-8")
        if "PanWatch" in text or "Sequoia" in text:
            offenders.append(str(path.relative_to(BASE)))
    assert offenders == []
