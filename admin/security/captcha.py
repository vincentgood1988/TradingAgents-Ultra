"""图形验证码：服务端出图（纯 stdlib 生成 PNG 字节流）与一次性答案校验。

答案只以加盐哈希落库，响应体里只有图片字节；出图参数（逐字符独立旋转、
字号不等、基线抖动、字符粘连、贝塞尔干扰线、压字噪点、斜条纹底、仅文字层模糊）
全部随机化，缺一项都会被 OCR 轻易切分。
"""

from __future__ import annotations

import hashlib
import hmac
import math
import random
import secrets
import struct
import threading
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

LENGTH = 4
TTL_SEC = 120
WIDTH = 216
HEIGHT = 76

#: 易混字符（0 O 1 I l i 2 Z 5 S 8 B）一律不进字符集。
CHARSET = "34679ACDEFGHJKMNPQRTUVWXY"

_GLYPHS: Dict[str, Tuple[str, ...]] = {
    "3": (".###.", "#...#", "....#", "..##.", "....#", "#...#", ".###."),
    "4": ("...#.", "..##.", ".#.#.", "#..#.", "#####", "...#.", "...#."),
    "6": ("..##.", ".#...", "#....", "####.", "#...#", "#...#", ".###."),
    "7": ("#####", "....#", "...#.", "..#..", ".#...", ".#...", ".#..."),
    "9": (".###.", "#...#", "#...#", ".####", "....#", "...#.", ".##.."),
    "A": (".###.", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "C": (".###.", "#...#", "#....", "#....", "#....", "#...#", ".###."),
    "D": ("####.", "#...#", "#...#", "#...#", "#...#", "#...#", "####."),
    "E": ("#####", "#....", "#....", "####.", "#....", "#....", "#####"),
    "F": ("#####", "#....", "#....", "####.", "#....", "#....", "#...."),
    "G": (".###.", "#...#", "#....", "#.###", "#...#", "#...#", ".###."),
    "H": ("#...#", "#...#", "#...#", "#####", "#...#", "#...#", "#...#"),
    "J": ("..###", "...#.", "...#.", "...#.", "...#.", "#..#.", ".##.."),
    "K": ("#...#", "#..#.", "#.#..", "##...", "#.#..", "#..#.", "#...#"),
    "M": ("#...#", "##.##", "#.#.#", "#...#", "#...#", "#...#", "#...#"),
    "N": ("#...#", "##..#", "#.#.#", "#..##", "#...#", "#...#", "#...#"),
    "P": ("####.", "#...#", "#...#", "####.", "#....", "#....", "#...."),
    "Q": (".###.", "#...#", "#...#", "#...#", "#.#.#", "#..#.", ".##.#"),
    "R": ("####.", "#...#", "#...#", "####.", "#.#..", "#..#.", "#...#"),
    "T": ("#####", "..#..", "..#..", "..#..", "..#..", "..#..", "..#.."),
    "U": ("#...#", "#...#", "#...#", "#...#", "#...#", "#...#", ".###."),
    "V": ("#...#", "#...#", "#...#", "#...#", "#...#", ".#.#.", "..#.."),
    "W": ("#...#", "#...#", "#...#", "#...#", "#.#.#", "##.##", "#...#"),
    "X": ("#...#", "#...#", ".#.#.", "..#..", ".#.#.", "#...#", "#...#"),
    "Y": ("#...#", "#...#", ".#.#.", "..#..", "..#..", "..#..", "..#.."),
}

_BACKDROP = (
    (0.043, 0.071, 0.125),
    (0.086, 0.125, 0.227),
    (0.129, 0.169, 0.290),
)
_TEXT_RGB = (0.902, 0.929, 0.976)
_LINE_RGB = ((0.231, 0.510, 0.965), (0.961, 0.620, 0.043), (0.580, 0.639, 0.722), (0.937, 0.267, 0.267))
_DOT_RGB = (0.796, 0.835, 0.882)


def new_answer(rng: Optional[random.Random] = None) -> str:
    pick = rng or secrets.SystemRandom()
    return "".join(pick.choice(CHARSET) for _ in range(LENGTH))


def new_id() -> str:
    return secrets.token_hex(16)


def hash_answer(captcha_id: str, answer: str) -> str:
    """答案加盐哈希后落库：同一答案两次出题得到的存储值不同。"""
    salt = secrets.token_hex(8)
    digest = _digest(salt, captcha_id, answer)
    return f"{salt}${digest}"


def _digest(salt: str, captcha_id: str, answer: str) -> str:
    payload = f"{salt}|{captcha_id}|{(answer or '').strip().upper()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def verify_answer(captcha_id: str, answer: str, stored: str) -> bool:
    if not stored or "$" not in stored:
        return False
    salt, _, digest = stored.partition("$")
    return hmac.compare_digest(_digest(salt, captcha_id, answer), digest)


_throttle_lock = threading.Lock()
_throttle: Dict[str, List[float]] = {}


def throttle_ok(key: str, limit: int = 120, window_sec: float = 60.0) -> bool:
    """出图端点限流：同一来源在窗口内超过上限即拒，防止刷图爆破。"""
    now = time.time()
    with _throttle_lock:
        hits = [stamp for stamp in _throttle.get(key, []) if now - stamp < window_sec]
        if len(hits) >= limit:
            _throttle[key] = hits
            return False
        hits.append(now)
        _throttle[key] = hits
        return True


def reset_throttle() -> None:
    with _throttle_lock:
        _throttle.clear()


class _Raster:
    """浮点 RGB 画布；所有绘制都做覆盖率抗锯齿，避免锯齿边分散注意力。"""

    def __init__(self, width: int, height: int) -> None:
        self.w = width
        self.h = height
        self.px = [0.0] * (width * height * 3)

    def blend(self, x: int, y: int, rgb: Tuple[float, float, float], alpha: float) -> None:
        if alpha <= 0.0 or x < 0 or y < 0 or x >= self.w or y >= self.h:
            return
        a = 1.0 if alpha > 1.0 else alpha
        base = (y * self.w + x) * 3
        for channel in range(3):
            old = self.px[base + channel]
            self.px[base + channel] = old * (1.0 - a) + rgb[channel] * a

    def disc(self, cx: float, cy: float, radius: float, rgb: Tuple[float, float, float], alpha: float = 1.0) -> None:
        for y in range(max(0, int(cy - radius - 1)), min(self.h, int(cy + radius + 2))):
            for x in range(max(0, int(cx - radius - 1)), min(self.w, int(cx + radius + 2))):
                cover = radius + 0.5 - math.hypot(x + 0.5 - cx, y + 0.5 - cy)
                if cover > 0:
                    self.blend(x, y, rgb, alpha * min(1.0, cover))

    def to_bytes(self) -> bytes:
        return bytes(min(255, max(0, int(round(value * 255)))) for value in self.px)


def _draw_backdrop(image: _Raster, rng: random.Random) -> None:
    """不等宽不等距的斜条纹 + 中心亮边缘暗的径向渐隐。"""
    slope = rng.uniform(0.45, 0.75)
    periods = [rng.uniform(19, 27) for _ in range(4)]
    widths = [rng.uniform(2.5, 9.5) for _ in range(4)]
    cx, cy = image.w / 2, image.h / 2
    max_dist = math.hypot(cx, cy)
    for y in range(image.h):
        for x in range(image.w):
            phase = (x * slope + y) % periods[(int(x * slope + y) // 26) % 4]
            tone = _BACKDROP[2] if phase < widths[(int(x * slope + y) // 26) % 4] else _BACKDROP[1]
            fade = 1.0 - 0.55 * (math.hypot(x + 0.5 - cx, y + 0.5 - cy) / max_dist) ** 2
            image.blend(x, y, _BACKDROP[0], 0.0)
            base = (y * image.w + x) * 3
            for channel in range(3):
                image.px[base + channel] = tone[channel] * fade


def _text_alpha(answer: str, rng: random.Random) -> List[float]:
    """逐字符独立旋转、字号不等、基线抖动、相邻粘连，画进独立 alpha 层。

    字宽放大后整排可能顶到画布边缘：先按旋转后的外接框算一次整体平移，
    把四个字整排挪回画布内（只平移，不缩字号、不改画布）。
    """
    layer = [0.0] * (WIDTH * HEIGHT)
    chars = [ch for ch in answer if ch in _GLYPHS][:LENGTH]
    if not chars:
        return layer
    angles = rng.sample([value / 2 for value in range(-48, 49)], len(chars))
    sizes = [rng.uniform(44, 56) for _ in chars]
    drops = [rng.uniform(-6, 6) for _ in chars]
    advances = [sizes[i] * rng.uniform(0.72, 0.82) for i in range(len(chars))]
    span = sum(advances) + sizes[-1] * 0.5
    cursor = (WIDTH - span) / 2
    placed = []
    for index, ch in enumerate(chars):
        rows = _GLYPHS[ch]
        cell = sizes[index] / len(rows)
        glyph_w = len(rows[0]) * cell
        placed.append(
            {
                "rows": rows,
                "cell": cell,
                "size": sizes[index],
                "glyph_w": glyph_w,
                "half_w": glyph_w / 2 + cell * 0.16,
                "half_h": sizes[index] / 2 + cell * 0.16,
                "cx": cursor + glyph_w / 2,
                "cy": HEIGHT / 2 + drops[index],
                "angle": math.radians(angles[index]),
            }
        )
        cursor += advances[index]
    dx, dy = _fit_shift(placed)
    for item in placed:
        cos_a, sin_a = math.cos(item["angle"]), math.sin(item["angle"])
        for row_index, row in enumerate(item["rows"]):
            for col_index, cell_value in enumerate(row):
                if cell_value != "#":
                    continue
                local_x = (col_index + 0.5) * item["cell"] - item["glyph_w"] / 2
                local_y = (row_index + 0.5) * item["cell"] - item["size"] / 2
                px = item["cx"] + dx + local_x * cos_a - local_y * sin_a
                py = item["cy"] + dy + local_x * sin_a + local_y * cos_a
                _alpha_disc(layer, px, py, item["cell"] * 0.66)
    return layer


def _fit_shift(placed: List[Dict[str, Any]]) -> Tuple[float, float]:
    """整排字的外接框超出画布时给出平移量；画布本身就是 216×76，只挪不缩。"""
    left = top = float("inf")
    right = bottom = float("-inf")
    for item in placed:
        cos_a, sin_a = math.cos(item["angle"]), math.sin(item["angle"])
        half_w, half_h = item["half_w"], item["half_h"]
        extent_x = half_w * abs(cos_a) + half_h * abs(sin_a)
        extent_y = half_w * abs(sin_a) + half_h * abs(cos_a)
        left = min(left, item["cx"] - extent_x)
        right = max(right, item["cx"] + extent_x)
        top = min(top, item["cy"] - extent_y)
        bottom = max(bottom, item["cy"] + extent_y)
    return _shift_into(left, right, WIDTH), _shift_into(top, bottom, HEIGHT)


def _shift_into(low: float, high: float, size: int, margin: float = 1.0) -> float:
    """把 [low, high] 挪进 [margin, size - margin]；比画布还宽时改为居中。"""
    usable = size - margin * 2
    if high - low > usable:
        return size / 2 - (low + high) / 2
    if low < margin:
        return margin - low
    if high > size - margin:
        return size - margin - high
    return 0.0


def _alpha_disc(layer: List[float], cx: float, cy: float, radius: float) -> None:
    for y in range(max(0, int(cy - radius - 1)), min(HEIGHT, int(cy + radius + 2))):
        for x in range(max(0, int(cx - radius - 1)), min(WIDTH, int(cx + radius + 2))):
            cover = radius + 0.5 - math.hypot(x + 0.5 - cx, y + 0.5 - cy)
            if cover <= 0:
                continue
            index = y * WIDTH + x
            layer[index] = min(1.0, layer[index] + min(1.0, cover))


def _blur(layer: List[float], sigma: float = 0.7) -> List[float]:
    """文字层单独高斯模糊；干扰线、噪点不经过这里，保持硬边。"""
    radius = max(1, int(sigma * 2))
    kernel = [math.exp(-(offset ** 2) / (2 * sigma * sigma)) for offset in range(-radius, radius + 1)]
    total = sum(kernel)
    kernel = [value / total for value in kernel]
    horizontal = [0.0] * len(layer)
    for y in range(HEIGHT):
        for x in range(WIDTH):
            acc = 0.0
            for offset, weight in zip(range(-radius, radius + 1), kernel):
                sx = min(WIDTH - 1, max(0, x + offset))
                acc += layer[y * WIDTH + sx] * weight
            horizontal[y * WIDTH + x] = acc
    vertical = [0.0] * len(layer)
    for y in range(HEIGHT):
        for x in range(WIDTH):
            acc = 0.0
            for offset, weight in zip(range(-radius, radius + 1), kernel):
                sy = min(HEIGHT - 1, max(0, y + offset))
                acc += horizontal[sy * WIDTH + x] * weight
            vertical[y * WIDTH + x] = acc
    return vertical


def _bezier_points(rng: random.Random, count: int = 40) -> List[Tuple[float, float]]:
    x0 = rng.uniform(-10, WIDTH * 0.55)
    y0 = rng.uniform(0, HEIGHT)
    x3 = rng.uniform(WIDTH * 0.45, WIDTH + 10)
    y3 = rng.uniform(0, HEIGHT)
    controls = (
        (rng.uniform(0, WIDTH * 0.4), rng.uniform(-20, HEIGHT + 20)),
        (rng.uniform(WIDTH * 0.6, WIDTH), rng.uniform(-20, HEIGHT + 20)),
    )
    points: List[Tuple[float, float]] = []
    for step in range(count + 1):
        t = step / count
        inv = 1 - t
        x = inv ** 3 * x0 + 3 * inv ** 2 * t * controls[0][0] + 3 * inv * t ** 2 * controls[1][0] + t ** 3 * x3
        y = inv ** 3 * y0 + 3 * inv ** 2 * t * controls[0][1] + 3 * inv * t ** 2 * controls[1][1] + t ** 3 * y3
        points.append((x, y))
    return points


def _draw_curves(image: _Raster, rng: random.Random) -> None:
    for _ in range(rng.randint(3, 4)):
        rgb = _LINE_RGB[rng.randrange(len(_LINE_RGB))]
        width = rng.uniform(2.0, 2.8)
        points = _bezier_points(rng)
        for start, end in zip(points, points[1:]):
            steps = max(2, int(math.hypot(end[0] - start[0], end[1] - start[1]) / 0.6))
            for step in range(steps + 1):
                ratio = step / steps
                image.disc(
                    start[0] + (end[0] - start[0]) * ratio,
                    start[1] + (end[1] - start[1]) * ratio,
                    width / 2,
                    rgb,
                    0.48,
                )


def _draw_dots(image: _Raster, rng: random.Random) -> None:
    for _ in range(rng.randint(45, 70)):
        image.disc(
            rng.uniform(0, WIDTH),
            rng.uniform(0, HEIGHT),
            rng.uniform(1.0, 2.4),
            _DOT_RGB,
            rng.uniform(0.30, 0.62),
        )


def _chunk(tag: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload) & 0xFFFFFFFF)


def _encode_png(raw_rgb: bytes, width: int, height: int) -> bytes:
    stride = width * 3
    scanlines = bytearray()
    for row in range(height):
        scanlines.append(0)
        scanlines.extend(raw_rgb[row * stride:(row + 1) * stride])
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", header)
        + _chunk(b"IDAT", zlib.compress(bytes(scanlines), 9))
        + _chunk(b"IEND", b"")
    )


def render_png(answer: str, seed: Optional[int] = None) -> bytes:
    """按答案出一张 216×76 的 PNG 字节流；前端按 108×38 显示（2 倍图）。"""
    rng = random.Random(seed) if seed is not None else random.Random(secrets.randbits(63))
    image = _Raster(WIDTH, HEIGHT)
    _draw_backdrop(image, rng)
    layer = _blur(_text_alpha(answer, rng))
    for y in range(HEIGHT):
        for x in range(WIDTH):
            image.blend(x, y, _TEXT_RGB, layer[y * WIDTH + x])
    _draw_curves(image, rng)
    _draw_dots(image, rng)
    return _encode_png(image.to_bytes(), WIDTH, HEIGHT)
