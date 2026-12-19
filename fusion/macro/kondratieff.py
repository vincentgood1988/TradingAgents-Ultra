"""康波周期（长波）阶段判定（M4 宏观周期的长周期环节）。

康波以 50-60 年为一轮，分回升 / 繁荣 / 衰退 / 萧条四阶段。判定按**第五轮康波**
的锚定年份分段：1982 起为回升，1991 起繁荣，2008 起衰退，2020 起萧条（2028 走出萧条）。
并按所处区间的相对位置再标注「初期 / 中期 / 末期」。

规则版判定的价值在于「阶段 + 确认窗口」都可核对：每一个年份都落在唯一阶段，
不依赖模型，也不写库；``judge`` 再把阶段与九维读数交叉校验一遍——
信用与增长同时改善时 CONFIDENCE 抬升，反之压低，并给出可读理由。
"""

from __future__ import annotations

from datetime import date
from typing import Any, Dict, List, Mapping, Optional, Sequence, Tuple

#: 康波四阶段顺序（页面「康波长波」行按此顺序展示）。
STAGE_ORDER: Sequence[str] = ("回升", "繁荣", "衰退", "萧条")

#: 段内位置标签。
POSITION_LABELS: Sequence[str] = ("初期", "中期", "末期")

#: 第五轮康波分段：(阶段, 起始年, 结束年)。
WAVE_STAGES: Tuple[Tuple[str, int, int], ...] = (
    ("回升", 1982, 1991),
    ("繁荣", 1991, 2008),
    ("衰退", 2008, 2020),
    ("萧条", 2020, 2028),
)

#: 当前锚定的康波轮次。
WAVE_NAME = "第五轮康波"
WAVE_START_YEAR = 1982
WAVE_END_YEAR = 2028

#: 回升确认窗口（起止年）。
RECOVERY_WINDOW: Tuple[int, int] = (2024, 2027)

#: 阶段 → 该阶段的主线特征。
STAGE_FEATURES: Dict[str, str] = {
    "回升": "新技术扩散，信用扩张起步",
    "繁荣": "产能与盈利同步扩张，通胀抬升",
    "衰退": "产能过剩，价格与盈利回落",
    "萧条": "出清与整合，政策托底",
}


def stage_of(year: int) -> Tuple[str, str]:
    """年份 → (阶段, 段内位置)；超出本轮区间时按端点阶段处理。"""
    value = int(year)
    for stage, start, end in WAVE_STAGES:
        if start <= value < end:
            span = end - start
            offset = value - start
            index = min(2, int(offset * 3 / span))
            return stage, POSITION_LABELS[index]
    if value < WAVE_STAGES[0][1]:
        return WAVE_STAGES[0][0], POSITION_LABELS[0]
    return WAVE_STAGES[-1][0], POSITION_LABELS[-1]


def wave_window(start: int = RECOVERY_WINDOW[0], end: int = RECOVERY_WINDOW[1]) -> str:
    """回升确认窗口文案（页面「康波长波」行的小字说明）。"""
    lead = WAVE_STAGES[-1][1]
    return f"{lead} 起进入回升起点，{start}-{end} 为回升确认窗口"


def stage_steps(year: Optional[int] = None) -> List[Dict[str, Any]]:
    """四阶段列表：阶段名、主线特征、是否当前阶段、段内位置。"""
    current_stage, position = stage_of(int(year if year is not None else date.today().year))
    rows: List[Dict[str, Any]] = []
    for stage, start, end in WAVE_STAGES:
        active = stage == current_stage
        rows.append(
            {
                "stage": stage,
                "feature": STAGE_FEATURES.get(stage, ""),
                "start_year": start,
                "end_year": end,
                "active": active,
                "position": position if active else "",
            }
        )
    return rows


def confidence(values: Mapping[str, float], stage: str, position: str) -> float:
    """判定置信度：信用/增长同向改善抬升，逆向压低，落在 [0.40, 0.90]。"""
    pmi = float(values.get("pmi", 50.0))
    m2 = float(values.get("m2", 8.0))
    credit = float(values.get("social_financing", 4.0))
    score = 0.50
    score += 0.04 if pmi >= 50 else -0.04
    score += 0.04 if m2 >= 8.0 else -0.04
    score += 0.04 if credit >= 4.0 else -0.04
    # 萧条 + 末期（回升前夜）本身证据较弱，扣一档；回升段则抬一档。
    if stage == "萧条" and position == "末期":
        score += 0.02
    if stage == "回升":
        score += 0.04
    return round(max(0.40, min(0.90, score)), 2)


def undetermined() -> Dict[str, Any]:
    """年份读不出时的康波载荷：四个阶段都列出，但**一个都不标成当前**，也不宣称阶段。

    康波按年份分段，年份读不出就没有结论。拿今天顶上等于把一份回填快照的往年数据
    说成本轮读数（``snapshot._row_year`` 已经不再拿写入日冒充数据年份）。
    """
    return {
        # ``phase`` / ``stage`` / ``position`` 留空：页面按「—」显示，不显示一个编出来的阶段。
        "phase": "",
        "stage": "",
        "position": "",
        "year": None,
        "wave": WAVE_NAME,
        "start_year": WAVE_STAGES[-1][1],
        "window": wave_window(),
        "feature": "",
        "confidence": None,
        "stages": [
            {
                "stage": stage,
                "feature": STAGE_FEATURES.get(stage, ""),
                "start_year": start,
                "end_year": end,
                "active": False,
                "position": "",
            }
            for stage, start, end in WAVE_STAGES
        ],
        "reason": "这份快照的数据所属期读不出，不判定康波阶段",
    }


def judge(
    values: Optional[Mapping[str, float]] = None,
    year: Optional[int] = None,
) -> Dict[str, Any]:
    """九维读数 + 年份 → 康波定位结果（页面「康波长波」行的载荷）。"""
    readings = dict(values or {})
    target_year = int(year if year is not None else date.today().year)
    stage, position = stage_of(target_year)
    return {
        "phase": f"{stage}{position}",
        "stage": stage,
        "position": position,
        "year": target_year,
        "wave": WAVE_NAME,
        "start_year": WAVE_STAGES[-1][1],
        "window": wave_window(),
        "feature": STAGE_FEATURES.get(stage, ""),
        "confidence": confidence(readings, stage, position),
        "stages": stage_steps(target_year),
        "reason": (
            f"{WAVE_NAME}（{WAVE_START_YEAR}-{WAVE_END_YEAR}）按锚定年份分段，"
            f"{target_year} 落在{stage}段{position}"
        ),
    }
