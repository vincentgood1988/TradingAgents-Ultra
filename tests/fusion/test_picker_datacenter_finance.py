"""东财财务数据中心兜底：三列按代码取数，快照缺股 / 缺列时才发请求。

全程不联网：通道替换成记录参数的替身，快照函数替换成字典。
"""

from __future__ import annotations

import pytest

from fusion.adapters import eastmoney
from fusion.picker import sources


class _Response:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self._payload


class _Channel:
    """记录每次请求的 URL 与参数，按顺序回放预置正文。"""

    def __init__(self, *payloads):
        self.payloads = list(payloads)
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append(dict(kwargs, url=url))
        if not self.payloads:
            raise AssertionError("请求次数超出预置正文数量")
        return _Response(self.payloads.pop(0))


def _payload(rows):
    return {"success": True, "result": {"data": rows}}


def _performance_rows():
    """2026-09-30 业绩报表的真实响应行（脱敏：只保留解析用到的字段与页面对照字段）。"""
    return [
        {
            "SECURITY_CODE": "000001",
            "SECURITY_NAME_ABBR": "平安银行",
            "REPORTDATE": "2026-09-30 00:00:00",
            "YSTZ": 2.4158620416,
            "SJLTZ": 2.2,
        },
        {
            "SECURITY_CODE": "600519",
            "SECURITY_NAME_ABBR": "贵州茅台",
            "REPORTDATE": "2026-09-30 00:00:00",
            "YSTZ": 1.8179466483,
            "SJLTZ": -0.25,
        },
    ]


def _balance_rows():
    """2026-09-30 资产负债表的真实响应行（脱敏同上）。"""
    return [
        {
            "SECURITY_CODE": "000001",
            "SECURITY_NAME_ABBR": "平安银行",
            "REPORT_DATE": "2026-09-30 00:00:00",
            "DEBT_ASSET_RATIO": 90.6473808513,
        },
        {
            "SECURITY_CODE": "600519",
            "SECURITY_NAME_ABBR": "贵州茅台",
            "REPORT_DATE": "2026-09-30 00:00:00",
            "DEBT_ASSET_RATIO": 11.9015685357,
        },
    ]


def test_datacenter_fetches_three_columns_for_requested_codes():
    channel = _Channel(_payload(_performance_rows()), _payload(_balance_rows()))

    snapshot = eastmoney.fetch_financial_metrics(
        ["600519", "000001"],
        ["revenue_yoy", "profit_yoy", "debt_ratio"],
        "20260930",
        channel=channel,
    )

    assert snapshot == {
        "600519": {
            "revenue_yoy": 1.8179466483,
            "profit_yoy": -0.25,
            "debt_ratio": 11.9015685357,
        },
        "000001": {
            "revenue_yoy": 2.4158620416,
            "profit_yoy": 2.2,
            "debt_ratio": 90.6473808513,
        },
    }
    assert len(channel.calls) == 2
    performance, balance = channel.calls
    assert performance["url"] == eastmoney.DATACENTER_URL
    assert performance["params"]["reportName"] == "RPT_LICO_FN_CPD"
    assert performance["params"]["columns"] == "SECURITY_CODE,YSTZ,SJLTZ"
    assert '(SECURITY_CODE in ("600519","000001"))' in performance["params"]["filter"]
    assert "(REPORTDATE='2026-09-30')" in performance["params"]["filter"]
    assert balance["params"]["reportName"] == "RPT_DMSK_FN_BALANCE"
    assert balance["params"]["columns"] == "SECURITY_CODE,DEBT_ASSET_RATIO"
    assert "(REPORT_DATE='2026-09-30')" in balance["params"]["filter"]


def test_datacenter_normalizes_iso_report_period():
    """报告期带连字符时也要拼成合法筛选串：曾被切成 2026--0-9-30，触发服务端解析错误。"""
    channel = _Channel(_payload(_performance_rows()), _payload(_balance_rows()))

    snapshot = eastmoney.fetch_financial_metrics(
        ["600519", "000001"],
        ["revenue_yoy", "profit_yoy", "debt_ratio"],
        "2026-09-30",
        channel=channel,
    )

    assert snapshot["600519"]["debt_ratio"] == 11.9015685357
    performance, balance = channel.calls
    assert performance["params"]["filter"] == (
        '(SECURITY_CODE in ("600519","000001"))(REPORTDATE=\'2026-09-30\')'
    )
    assert balance["params"]["filter"] == (
        '(SECURITY_CODE in ("600519","000001"))(REPORT_DATE=\'2026-09-30\')'
    )


@pytest.mark.parametrize("period", ["2026/09/30", "202609", "2026-9-30", ""])
def test_datacenter_rejects_bad_report_period_before_request(period):
    channel = _Channel()

    with pytest.raises(eastmoney.FusionError, match="报告期格式不合法"):
        eastmoney.fetch_financial_metrics(
            ["600519"], ["revenue_yoy"], period, channel=channel
        )

    assert channel.calls == []


def test_datacenter_batches_large_code_sets():
    first = _payload([{"SECURITY_CODE": f"{index:06d}", "YSTZ": 1.0} for index in range(100)])
    second = _payload([{"SECURITY_CODE": "000100", "YSTZ": 2.0}])
    channel = _Channel(first, second)
    codes = [f"{index:06d}" for index in range(101)]

    snapshot = eastmoney.fetch_financial_metrics(
        codes, ["revenue_yoy"], "20260930", channel=channel
    )

    assert len(channel.calls) == 2
    assert snapshot["000000"]["revenue_yoy"] == 1.0
    assert snapshot["000100"]["revenue_yoy"] == 2.0


@pytest.mark.parametrize(
    ("payload", "message"),
    [
        ({"success": False, "message": "参数不合法"}, "返回失败"),
        (
            {
                "success": False,
                "message": "参数预处理错误:org.antlr.v4.runtime.InputMismatchException",
            },
            "InputMismatchException",
        ),
        ({"success": True, "result": {"data": "not-a-list"}}, "result.data 不是列表"),
        (_payload([]), "返回空表"),
        (_payload([{"SECURITY_CODE": "600519"}]), "缺少列 YSTZ"),
    ],
)
def test_datacenter_rejects_bad_payloads(payload, message):
    channel = _Channel(payload)

    with pytest.raises(RuntimeError, match=message):
        eastmoney.fetch_financial_metrics(
            ["600519"], ["revenue_yoy"], "20260930", channel=channel
        )


class _AdapterFixture:
    def __init__(self, monkeypatch, performance, ratio, datacenter):
        self.calls = []
        monkeypatch.setattr(sources, "fetch_performance_snapshot", lambda: dict(performance))
        monkeypatch.setattr(sources, "fetch_ratio_snapshot", lambda: dict(ratio))

        def fake_fetch(codes, metrics, period):
            self.calls.append((list(codes), tuple(metrics), period))
            if isinstance(datacenter, BaseException):
                raise datacenter
            return datacenter

        monkeypatch.setattr(eastmoney, "fetch_financial_metrics", fake_fetch)

    def fetch(self, name="eastmoney", codes=("600519",), metrics=None):
        adapter = sources._RefineSnapshotAdapter(name)
        ctx = {
            "codes": list(codes),
            "metrics": list(metrics or ("营收同比增长", "净利润同比增长", "资产负债率")),
            "failures": {},
        }
        return adapter.fetch(ctx), ctx


def test_snapshot_gaps_are_filled_by_datacenter(monkeypatch):
    fixture = _AdapterFixture(
        monkeypatch,
        performance={"600519": {"revenue_yoy": 1.8, "profit_yoy": None}},
        ratio={},
        # 营收不在缺口里：即使数据中心回了该列，也不覆盖快照已有的 1.8。
        datacenter={"600519": {"revenue_yoy": 99.0, "profit_yoy": -0.25, "debt_ratio": 11.9}},
    )

    rows, ctx = fixture.fetch()

    assert rows == [
        {"代码": "600519", "营收同比增长": 1.8, "净利润同比增长": -0.25, "资产负债率": 11.9}
    ]
    # 营收已有读数，不重复问数据中心；只补净利与负债率。
    assert fixture.calls == [(["600519"], ("profit_yoy", "debt_ratio"), "20260930")]
    assert ctx["failures"] == {}


def test_complete_snapshot_never_queries_datacenter(monkeypatch):
    fixture = _AdapterFixture(
        monkeypatch,
        performance={"600519": {"revenue_yoy": 1.8, "profit_yoy": -0.25}},
        ratio={"600519": {"debt_ratio": 11.9}},
        datacenter=AssertionError("快照齐全时不应请求数据中心"),
    )

    rows, _ = fixture.fetch()

    assert rows[0]["营收同比增长"] == 1.8
    assert fixture.calls == []


def test_datacenter_empty_is_recorded_as_source_failure(monkeypatch):
    _AdapterFixture(monkeypatch, performance={}, ratio={}, datacenter={})
    adapter = sources._RefineSnapshotAdapter("eastmoney")
    ctx = {
        "codes": ["600519"],
        "metrics": ["营收同比增长", "净利润同比增长", "资产负债率"],
        "failures": {},
    }

    with pytest.raises(RuntimeError, match="返回空表"):
        adapter.fetch(ctx)

    assert "东财数据中心" in ctx["failures"]["eastmoney"]


def test_datacenter_exception_is_recorded_and_raised(monkeypatch):
    fixture = _AdapterFixture(
        monkeypatch,
        performance={},
        ratio={},
        datacenter=RuntimeError("数据中心 500"),
    )

    with pytest.raises(RuntimeError, match="数据中心 500"):
        fixture.fetch()


def test_akshare_source_does_not_use_datacenter(monkeypatch):
    fixture = _AdapterFixture(
        monkeypatch,
        performance={},
        ratio={},
        datacenter=AssertionError("akshare 源不应请求东财数据中心"),
    )

    rows, _ = fixture.fetch(name="akshare")

    assert rows == []
    assert fixture.calls == []


def test_executor_moves_to_akshare_when_datacenter_fails(monkeypatch):
    """东财数据中心这一源失败时，执行器按链继续到 akshare，不把整次取数掐断。"""
    import asyncio
    from dataclasses import replace

    from fusion.adapters.field_executor import fetch_field

    sources.register_picker_fields()
    calls = {"count": 0}

    def performance():
        calls["count"] += 1
        # 第一次是东财源：快照空，数据中心又失败；第二次是 akshare 源：快照可用。
        if calls["count"] == 1:
            return {}
        return {"600519": {"revenue_yoy": 1.8, "profit_yoy": -0.25}}

    monkeypatch.setattr(sources, "fetch_performance_snapshot", performance)

    def datacenter_down(*args, **kwargs):
        raise RuntimeError("数据中心 500")

    monkeypatch.setattr(eastmoney, "fetch_financial_metrics", datacenter_down)
    spec = replace(
        sources.get_field(sources.FIELD_REFINE),
        columns=("营收同比增长", "净利润同比增长"),
        sources=("eastmoney", "akshare"),
    )

    outcome = asyncio.run(
        fetch_field(
            spec,
            {"codes": ["600519"], "metrics": ["营收同比增长", "净利润同比增长"]},
        )
    )

    assert outcome.ok is True
    assert outcome.source == "akshare"
    assert any(
        item["provider"] == "eastmoney" and item["ok"] is False
        for item in outcome.attempts
    )
    assert outcome.rows[0]["营收同比增长"] == 1.8
    assert outcome.rows[0]["净利润同比增长"] == -0.25


def test_datacenter_fills_when_snapshot_raises(monkeypatch):
    """快照函数抛错时东财源仍试数据中心；数据中心成功就不把整次取数判失败。"""
    def boom():
        raise RuntimeError("快照接口 500")

    monkeypatch.setattr(sources, "fetch_performance_snapshot", boom)
    monkeypatch.setattr(sources, "fetch_ratio_snapshot", lambda: {})
    monkeypatch.setattr(
        eastmoney,
        "fetch_financial_metrics",
        lambda *args, **kwargs: {
            "600519": {"revenue_yoy": 1.8, "profit_yoy": -0.25, "debt_ratio": 11.9}
        },
    )
    adapter = sources._RefineSnapshotAdapter("eastmoney")
    ctx = {
        "codes": ["600519"],
        "metrics": ["营收同比增长", "净利润同比增长", "资产负债率"],
        "failures": {},
    }

    rows = adapter.fetch(ctx)

    assert rows == [
        {"代码": "600519", "营收同比增长": 1.8, "净利润同比增长": -0.25, "资产负债率": 11.9}
    ]
    # 快照的异常原文留在失败记录里，便于排查是快照先坏、由数据中心兜住的。
    assert "快照接口 500" in ctx["failures"]["eastmoney"]
