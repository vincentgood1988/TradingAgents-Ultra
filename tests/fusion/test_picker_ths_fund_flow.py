"""同花顺个股资金流自建分页：按列名解析、坏页跳过、重试与空表报错。"""

from __future__ import annotations

import pytest

from fusion.picker import ths_fund_flow

HEADERS = [
    "序号",
    "股票代码",
    "股票简称",
    "最新价",
    "涨跌幅",
    "换手率",
    "流入资金(元)",
    "流出资金(元)",
    "净额(元)",
    "成交额(元)",
]


def _row(code, amount, name="样本股"):
    return ["1", code, name, "6.64", "20.07%", "11.35%", "1.90亿", "1.40亿", amount, "3.30亿"]


def _page_html(total, rows, page=1, headers=None):
    headers = headers or HEADERS
    head = "".join(f"<th>{column}</th>" for column in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return (
        f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"
        f'<span class="page_info">{page}/{total}</span>'
    )


class FakePages:
    """按页号替身 HTTP：值是 HTML / 异常 / 列表（按次消费，最后一个值重复）。"""

    def __init__(self, pages):
        self.pages = {
            page: list(value) if isinstance(value, list) else value
            for page, value in pages.items()
        }
        self.calls = []

    def __call__(self, page, *, timeout):
        self.calls.append(page)
        value = self.pages[page]
        if isinstance(value, list):
            value = value.pop(0) if len(value) > 1 else value[0]
        if isinstance(value, Exception):
            raise value
        return value


@pytest.fixture
def install_http(monkeypatch):
    def install(fake):
        monkeypatch.setattr(ths_fund_flow, "_request_page", fake)
        return fake

    return install


def test_reads_columns_by_name_and_keeps_unit_strings(install_http):
    install_http(FakePages({1: _page_html(1, [_row("300663", "5011.25万")])}))

    table = ths_fund_flow.fetch_fund_flow_table()

    assert list(table.columns) == ["股票代码", "净额"]
    assert table.to_dict("records") == [{"股票代码": "300663", "净额": "5011.25万"}]


def test_pages_are_concatenated_in_page_order(install_http):
    install_http(
        FakePages(
            {
                1: _page_html(2, [_row("300663", "5011.25万")], page=1),
                2: _page_html(2, [_row("300324", "3.43亿")], page=2),
            }
        )
    )

    table = ths_fund_flow.fetch_fund_flow_table()

    assert list(table["股票代码"]) == ["300663", "300324"]
    assert list(table["净额"]) == ["5011.25万", "3.43亿"]


def test_short_column_page_is_skipped_not_concatenated(install_http, caplog):
    short_headers = HEADERS[:7]
    install_http(
        FakePages(
            {
                1: _page_html(3, [_row("300663", "5011.25万")], page=1),
                2: _page_html(3, [_row("300324", "3.43亿")], page=2),
                3: _page_html(3, [], page=3, headers=short_headers),
            }
        )
    )

    with caplog.at_level("INFO", logger=ths_fund_flow.__name__):
        table = ths_fund_flow.fetch_fund_flow_table()

    assert list(table["股票代码"]) == ["300663", "300324"]
    assert "第 3 页结构异常" in caplog.text
    assert "跳过页=[3]（1）" in caplog.text


def test_missing_key_column_page_is_skipped(install_http, caplog):
    headers = [column if column != "成交额(元)" else "成交额" for column in HEADERS]
    install_http(
        FakePages(
            {
                1: _page_html(2, [_row("300663", "5011.25万")], page=1),
                2: _page_html(2, [_row("300324", "3.43亿")], page=2, headers=headers),
            }
        )
    )

    with caplog.at_level("INFO", logger=ths_fund_flow.__name__):
        table = ths_fund_flow.fetch_fund_flow_table()

    assert list(table["股票代码"]) == ["300663"]
    assert "缺少关键列：成交额(元)" in caplog.text
    assert "跳过页=[2]（1）" in caplog.text


def test_row_with_wrong_cell_count_invalidates_page(install_http):
    install_http(
        FakePages(
            {
                1: _page_html(1, [_row("300663", "5011.25万")[:9]]),
            }
        )
    )

    with pytest.raises(ths_fund_flow.FundFlowFetchError):
        ths_fund_flow.fetch_fund_flow_table()


def test_all_pages_fail_raises_instead_of_empty_table(install_http):
    listing = _page_html(2, [_row("300663", "5011.25万")], page=1)
    install_http(
        FakePages({1: [listing, RuntimeError("boom")], 2: RuntimeError("boom")})
    )

    with pytest.raises(ths_fund_flow.FundFlowFetchError, match="一行都没取到"):
        ths_fund_flow.fetch_fund_flow_table()


def test_empty_pages_raise_instead_of_empty_table(install_http, caplog):
    install_http(FakePages({1: _page_html(1, [])}))

    with caplog.at_level("INFO", logger=ths_fund_flow.__name__):
        with pytest.raises(ths_fund_flow.FundFlowFetchError, match="跳过 1 页"):
            ths_fund_flow.fetch_fund_flow_table()

    assert "跳过页=[1]（1）" in caplog.text


def test_page_retry_success_enters_result(install_http):
    healthy = _page_html(2, [_row("300324", "3.43亿")], page=2)
    fake = install_http(
        FakePages(
            {
                1: _page_html(2, [_row("300663", "5011.25万")], page=1),
                2: [RuntimeError("first attempt"), healthy],
            }
        )
    )

    table = ths_fund_flow.fetch_fund_flow_table()

    assert list(table["股票代码"]) == ["300663", "300324"]
    assert fake.calls.count(2) == 2


def test_unparsable_page_info_raises_without_guessing(install_http):
    install_http(FakePages({1: "<table><thead></thead><tbody></tbody></table>"}))

    with pytest.raises(ths_fund_flow.FundFlowFetchError, match="总页数解析失败"):
        ths_fund_flow.fetch_fund_flow_table()
