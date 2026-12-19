"""验证码字形包围盒：逐点判定墨水是否越出 `_fit_shift` 用的外接框。

评审提出「padding 取 cell * 0.16 小于点半径 cell * 0.66，边缘点可能画出包围盒」。
这里不改布局，只把这句话变成可复跑的检查：按真实参数摆一批验证码，
逐点算出每个字形点覆盖到的像素，判定有没有像素落在外接框外、离画布四边还剩多少。
"""

from __future__ import annotations

import math
import random
from typing import Dict, List, Tuple

from admin.security import captcha as captcha_tool

#: 抽样规模：200 组答案，覆盖 4 个字随机旋转 / 字号 / 抖动 / 粘连的常态范围。
SEEDS = range(200)

Dots = List[Tuple[float, float, float]]


def _measure(answer: str, rng: random.Random) -> Tuple[List[Dict[str, float]], Tuple[float, float], Dots]:
    """跑一次真实的 ``_text_alpha``，同时取到摆放结果、整体平移量与每个字形点。"""
    captured: Dict[str, object] = {}
    dots: Dots = []
    original_fit = captcha_tool._fit_shift
    original_disc = captcha_tool._alpha_disc

    def spy_fit(placed):
        result = original_fit(placed)
        captured["placed"] = [dict(item) for item in placed]
        captured["shift"] = result
        return result

    def spy_disc(layer, cx, cy, radius):
        dots.append((cx, cy, radius))
        return original_disc(layer, cx, cy, radius)

    captcha_tool._fit_shift = spy_fit
    captcha_tool._alpha_disc = spy_disc
    try:
        captcha_tool._text_alpha(answer, rng)
    finally:
        captcha_tool._fit_shift = original_fit
        captcha_tool._alpha_disc = original_disc
    return captured["placed"], captured["shift"], dots


def _layout(seed: int):
    rng = random.Random(seed)
    answer = captcha_tool.new_answer(rng)
    placed, shift, dots = _measure(answer, rng)
    return answer, placed, shift, dots


def _fit_box(placed, shift) -> Tuple[float, float, float, float]:
    """`_fit_shift` 判越界用的那个外接框（旋转后的 AABB，已含整体平移）。"""
    dx, dy = shift
    left = top = float("inf")
    right = bottom = float("-inf")
    for item in placed:
        cos_a, sin_a = math.cos(item["angle"]), math.sin(item["angle"])
        extent_x = item["half_w"] * abs(cos_a) + item["half_h"] * abs(sin_a)
        extent_y = item["half_w"] * abs(sin_a) + item["half_h"] * abs(cos_a)
        cx, cy = item["cx"] + dx, item["cy"] + dy
        left, right = min(left, cx - extent_x), max(right, cx + extent_x)
        top, bottom = min(top, cy - extent_y), max(bottom, cy + extent_y)
    return left, right, top, bottom


def _painted_pixels(cx: float, cy: float, radius: float):
    """与 `_alpha_disc` 同一覆盖判据：覆盖率 > 0 的像素就是被涂到的像素。"""
    for y in range(max(0, int(cy - radius - 1)), min(captcha_tool.HEIGHT, int(cy + radius + 2))):
        for x in range(max(0, int(cx - radius - 1)), min(captcha_tool.WIDTH, int(cx + radius + 2))):
            if radius + 0.5 - math.hypot(x + 0.5 - cx, y + 0.5 - cy) > 0:
                yield x + 0.5, y + 0.5


def test_padding_plus_the_half_cell_inset_equals_the_dot_radius():
    """0.16 的 padding 不是「比半径小」：点心本来就内缩半个格，两者相加正好是那 0.66 半径。"""
    worst = 0.0
    for seed in SEEDS:
        _, placed, _, _ = _layout(seed)
        for item in placed:
            radius = item["cell"] * 0.66
            cover_x = item["half_w"] - (item["glyph_w"] - item["cell"]) / 2
            cover_y = item["half_h"] - (item["size"] - item["cell"]) / 2
            worst = max(worst, abs(cover_x - radius), abs(cover_y - radius))
    assert worst < 1e-9


def test_no_painted_pixel_falls_outside_the_fit_box():
    """逐点判定：被涂到的像素中心一个都不落在 `_fit_shift` 的外接框之外（容差 1px 抗锯齿）。"""
    worst = 0.0
    for seed in SEEDS:
        _, placed, shift, dots = _layout(seed)
        left, right, top, bottom = _fit_box(placed, shift)
        for cx, cy, radius in dots:
            for px, py in _painted_pixels(cx, cy, radius):
                worst = max(worst, left - px, px - right, top - py, py - bottom)
    assert worst < 1.0, f"有像素中心越出外接框 {worst:.3f}px"


def test_no_glyph_dot_is_clipped_by_the_canvas():
    """墨水（点心 ± 半径）四边都还在画布内：没有任何一点被画布裁掉。"""
    margins = []
    for seed in SEEDS:
        _, _, _, dots = _layout(seed)
        margins.append(
            (
                min(cx - radius for cx, _cy, radius in dots),
                captcha_tool.WIDTH - max(cx + radius for cx, _cy, radius in dots),
                min(cy - radius for _cx, cy, radius in dots),
                captcha_tool.HEIGHT - max(cy + radius for _cx, cy, radius in dots),
            )
        )
    assert min(margin[0] for margin in margins) >= 0.0
    assert min(margin[1] for margin in margins) >= 0.0
    assert min(margin[2] for margin in margins) >= 0.0
    assert min(margin[3] for margin in margins) >= 0.0


def test_fit_box_is_inside_the_margin_or_centred_with_the_ink_still_inside():
    """整排装得下时被挪进 1px 安全边；装不下时改为居中——两种情形墨水都被画布完整容纳。"""
    fitted = 0
    overflowing = 0
    for seed in SEEDS:
        _, placed, shift, dots = _layout(seed)
        left, right, top, bottom = _fit_box(placed, shift)
        inside = (
            left >= 1.0 - 1e-9
            and right <= captcha_tool.WIDTH - 1.0 + 1e-9
            and top >= 1.0 - 1e-9
            and bottom <= captcha_tool.HEIGHT - 1.0 + 1e-9
        )
        if inside:
            fitted += 1
            continue
        overflowing += 1
        assert min(cx - radius for cx, _cy, radius in dots) >= 0.0
        assert min(cy - radius for _cx, cy, radius in dots) >= 0.0
    assert fitted > 0 and overflowing > 0, "抽样里两种情形都要出现，否则这条判据没被覆盖"
