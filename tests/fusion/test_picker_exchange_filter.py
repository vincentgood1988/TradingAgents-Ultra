"""选股过滤器按交易所排除的回归：判交易所前先把代码归一化（D7s 实质缺陷）。

原缺陷两条，都靠本文件钉住：

① 新浪源 ``ak.stock_zh_a_spot()`` 的代码列全部带交易所前缀（实测 5576 行全是 ``sh`` / ``sz`` / ``bj``
   + 六位），而 ``_passes`` 原来拿原始字符串直接 ``startswith("688")``，降级到新浪后科创板排除整段失效；
② 北交所 920 段（2023 年起启用）不在原来的 ``("8", "4")`` 里，主源也一样漏。

本文件同时守住「只收窄、不放宽」：任何一行在旧判据下被排除，在新判据下也必须被排除。
"""

from __future__ import annotations

import pytest

from fusion.picker import sources

NEUTRAL_NAME = "样本股"


def _row(code) -> dict:
    """只有代码与名称的最小行情行；名称不带 ST，避开 exclude_st 的干扰。"""
    return {"代码": code, "名称": NEUTRAL_NAME, "最新价": 10.0}


#: 带了 star + bse 两条排除的过滤器；用于「正常票不许被误杀」。
BOTH_EXCLUSIONS = {"exclude_st": True, "exclude_star": True, "exclude_bse": True}


def test_exclude_star_drops_prefixed_star_board_code():
    """反向验证：改动前 ``sh688981`` 返回 True（漏网），现在必须是 False。"""
    assert sources._passes(_row("sh688981"), {"exclude_star": True}) is False


@pytest.mark.parametrize("code", ["688981", "sh688981", "SH688981", " sh688981 ", "SH688981 "])
def test_exclude_star_drops_star_board_in_every_spelling(code):
    assert sources._passes(_row(code), {"exclude_star": True}) is False


@pytest.mark.parametrize(
    "code",
    ["920000", "bj920000", "BJ920000", " bj920000 ", "830799", "bj830799", "430047", "bj430047"],
)
def test_exclude_bse_drops_new_920_segment_and_legacy_segments(code):
    """920 段是新增判据，8/4 段是保住的原行为，两种写法（裸数字 / 带前缀）都要排除。"""
    assert sources._passes(_row(code), {"exclude_bse": True}) is False


@pytest.mark.parametrize("code", ["sh600519", "600519", "sz000001", "300750", "sz300750", "900901", "510300"])
def test_normal_codes_survive_star_and_bse_exclusion(code):
    assert sources._passes(_row(code), BOTH_EXCLUSIONS) is True


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("sh600519", "600519"),
        ("SH600519", "600519"),
        ("sz000001", "000001"),
        ("bj920000", "920000"),
        ("  sh600519  ", "600519"),
        ("600519", "600519"),
        ("5", ""),
        ("519", ""),
        ("600519.5", ""),
        ("600519.SH", ""),
        ("", ""),
        (None, ""),
        ("6889817", ""),
        ("abcdef", ""),
    ],
)
def test_normalize_code_strips_prefix_and_requires_exactly_six_digits(raw, expected):
    """不补零：``'5'`` 归一成空串，而不是猜成 ``'000005'``（那是另一只票）。"""
    assert sources.normalize_code(raw) == expected


def test_normalize_code_accepts_numeric_cell():
    """东财快照偶尔按数值型回代码，数字入参同样归一。"""
    assert sources.normalize_code(600519) == "600519"


@pytest.mark.parametrize("short", ["5", "519", "92", "0", 5, 519])
def test_tencent_symbol_rejects_short_code_instead_of_zero_padding(short):
    """反向验证：改动前 ``'5'`` 返回 ``'sz000005'``、``'519'`` 返回 ``'sz000519'``。"""
    assert sources._tencent_symbol(short) is None


def test_tencent_symbol_keeps_six_digit_paths():
    assert sources._tencent_symbol("600519") == "sh600519"
    assert sources._tencent_symbol("sh600519") == "sh600519"
    assert sources._tencent_symbol(" 000001 ") == "sz000001"
    assert sources._tencent_symbol("830799") == "bj830799"
    assert sources._tencent_symbol("920000") == "bj920000"
    assert sources._tencent_symbol("600000.SH") is None


def _legacy_excluded(raw_code, filters) -> bool:
    """改动前的两条判据（原始字符串直接判前缀），只用于「不许放宽」的对照。"""
    code = str(raw_code if raw_code is not None else "")
    if filters.get("exclude_star") and code.startswith("688"):
        return True
    if filters.get("exclude_bse") and code.startswith(("8", "4")):
        return True
    return False


@pytest.mark.parametrize("exclude_star", [False, True])
@pytest.mark.parametrize("exclude_bse", [False, True])
@pytest.mark.parametrize(
    "code",
    [
        "600519", "sh600519", "688981", "sh688981", "688111",
        "920000", "bj920000", "830799", "bj830799", "430047", "bj430047",
        "000001", "sz000001", "300750", "900901", "510300",
        "5", "519", "600519.5", "", "400001",
    ],
)
def test_exclusion_never_widens(code, exclude_star, exclude_bse):
    """旧判据排除掉的票，新判据也必须排除；只许收窄。"""
    filters = {"exclude_star": exclude_star, "exclude_bse": exclude_bse}
    if _legacy_excluded(code, filters):
        assert sources._passes(_row(code), filters) is False
