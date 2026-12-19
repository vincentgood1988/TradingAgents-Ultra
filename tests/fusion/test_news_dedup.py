"""内容去重验收：摘要稳定、追踪参数被丢弃、批内只留首条。"""

from __future__ import annotations

from fusion.news import dedup


def test_same_content_with_tracking_params_shares_one_hash():
    first = dedup.content_hash("贵州茅台批价企稳！", "https://finance.example.com/a/1?utm_source=x")
    second = dedup.content_hash("贵州茅台 批价企稳", "https://finance.example.com/a/1")
    assert first == second
    assert len(first) == dedup.HASH_LENGTH


def test_different_platform_links_keep_separate_hashes():
    first = dedup.content_hash("白酒动销转正", "https://a.example.com/1")
    second = dedup.content_hash("白酒动销转正", "https://b.example.com/1")
    assert first != second


def test_normalize_title_strips_punctuation_and_fullwidth():
    assert dedup.normalize_title("Ａ股：白酒 动销（转正）") == "a股白酒动销转正"
    assert dedup.normalize_title("   ") == ""


def test_empty_title_has_no_hash():
    assert dedup.content_hash("", "https://a.example.com/1") == ""


def test_split_new_drops_duplicates_and_keeps_history():
    rows = [
        {"title": "半导体设备订单落地", "url": "https://a.example.com/1"},
        {"title": "半导体设备订单落地", "url": "https://a.example.com/1"},
        {"title": "光伏排产环比回升", "url": "https://a.example.com/2"},
    ]
    fresh, duplicates = dedup.split_new(rows)
    assert len(fresh) == 2
    assert duplicates == 1
    assert fresh[0]["title"] == "半导体设备订单落地"

    second_round, dropped = dedup.split_new(rows[1:], [fresh[0]["content_hash"]])
    assert dropped == 1
    assert [item["title"] for item in second_round] == ["光伏排产环比回升"]


def test_dedupe_keeps_first_occurrence_order():
    rows = [
        {"title": "券商板块放量", "url": "https://a.example.com/1"},
        {"title": "银行息差企稳", "url": "https://a.example.com/2"},
        {"title": "券商板块放量", "url": "https://a.example.com/1"},
    ]
    result = dedup.dedupe(rows)
    assert [item["title"] for item in result] == ["券商板块放量", "银行息差企稳"]
