"""架构门禁：禁止业务代码绕过统一降级链直连外部数据源。

扫描 ``fusion/``、``tradingagents/dataflows/``、``api/`` 下全部 Python 文件，按四种
可直接触碰外部数据源的形态判定违规：

1. ``third_party_lib_call``：直接 import 第三方行情库并在本文件调用其取数接口；
2. ``direct_market_http``：向外部行情域名发起 HTTP 请求（URL 直接写在实参里，或经
   本文件的字符串常量传给请求调用）；
3. ``provider_direct_fetch``：在本文件实例化 provider 类并调用其取数方法；
4. ``private_chain_constant``：模块级常量名以 ``LOADERS`` 结尾、值是元组或列表，元素为
   函数引用或源名字符串——这是绕开统一执行器自己排列取数源顺序，与直连同罪。
   **字典形态不算私有链**：字段名到函数的映射表没有顺序语义，服务的是统一执行器
   （如 ``_FIELD_LOADERS`` / ``_SPOT_LOADERS``），因此不判违规。

白名单是**逐文件**的，每条都写明为什么可以直连；白名单条目数必须与
:data:`MAX_WHITELIST` 相等，新增一条就要显式抬上限，防止白名单被悄悄扩大成整个目录。
私有链另有独立白名单 :data:`PRIVATE_CHAIN_WHITELIST`（初始为空），与直连白名单互不
共用：直连白名单允许的是「本文件直接碰外部源」，不是「本文件可以自造私有链」。

门禁对「检出违规」这一侧有正向自证：本文件在临时目录里构造四种违规样例，断言扫描
函数能把它们都检出来；否则门禁只是一条永远为绿的断言。
"""

from __future__ import annotations

import ast
import re
from pathlib import Path
from typing import Callable, Iterable, List, Mapping, NamedTuple, Optional

PROJECT_ROOT = Path(__file__).resolve().parents[2]

#: 门禁扫描的三个目录（融合层 / 底座数据流层 / 接口层）。
SCAN_DIRS = ("fusion", "tradingagents/dataflows", "api")

#: 第三方行情/金融数据库。
MARKET_LIBS = frozenset(
    {
        "akshare",
        "tushare",
        "baostock",
        "efinance",
        "adata",
        "yfinance",
        "futu",
        "mootdx",
        "pytdx",
        "jqdatasdk",
        "rqdatac",
        "windpy",
    }
)

#: 外部行情与金融数据域名（含交易所、统计局、中债、行情站点）。
MARKET_HOSTS = (
    "eastmoney.com",
    "gtimg.cn",
    "sinajs.cn",
    "sina.com.cn",
    "sina.cn",
    "10jqka.com.cn",
    "szse.cn",
    "sse.com.cn",
    "pbc.gov.cn",
    "chinabond.com.cn",
    "stats.gov.cn",
    "tushare.pro",
    "baostock.com",
    "alphavantage.co",
    "xueqiu.com",
    "finance.qq.com",
    "ifzq.gtimg.cn",
    "hexun.com",
    "cninfo.com.cn",
)

#: 取数接口名的前缀/精确名：只在「本文件确实 import 了行情库」时作为补充判据，
#: 用来覆盖 ``cls.module().stock_zh_a_hist(...)`` 这类网关式调用。
FETCH_NAME = re.compile(
    r"^(stock_|fund_|futures_|macro_|index_|bond_|option_|"
    r"pro_bar$|pro_api$|tool_|query_history|history_k_data|daily_bars$|trade_calendar$)"
)

#: 网关接收者名：``module()`` / ``loader`` / ``ak`` 一类间接持有行情库的对象。
GATEWAY_RECEIVERS = frozenset({"module", "_module", "loader", "_loader", "ak", "_ak", "client", "_client"})

#: 看起来像 HTTP 请求的方法名。
HTTP_METHODS = frozenset(
    {"get", "post", "put", "request", "open", "_get", "_post", "_get_json", "_fetch", "fetch", "request_json"}
)

#: HTTP 客户端接收者名里应出现的片段。
HTTP_BASE_HINTS = ("requests", "httpx", "http", "session", "client", "_session", "_client")

#: 白名单允许的理由类别：前三个是「链实现层 / 第三方 provider 实现 / 适配器内部实现」，
#: 第四个只用于接口层已存在的内联取数——如实记账，不假装它是适配器。
REASON_PREFIXES = ("链实现层", "第三方 provider 实现", "适配器内部实现", "历史遗留")

#: 白名单：逐条写明理由。条目数必须与 MAX_WHITELIST 相等。
WHITELIST: Mapping[str, str] = {
    "api/main.py": "历史遗留：接口层内联 akshare 取数（本卡按白名单不动，待迁入链实现层）",
    "fusion/activity/snapshot.py": "适配器内部实现：行情快照多源直连（东财/同花顺/腾讯/新浪）",
    "fusion/longhubang/exchange.py": "第三方 provider 实现：交易所官方龙虎榜接口",
    "fusion/longhubang/fetch.py": "适配器内部实现：龙虎榜 akshare 兜底取数",
    "fusion/macro/akshare_api.py": "第三方 provider 实现：宏观 akshare 适配",
    "fusion/macro/nbs_api.py": "第三方 provider 实现：国家统计局接口",
    "fusion/macro/official_api.py": "第三方 provider 实现：人民银行/中债/东财官方接口",
    "fusion/market/backfill.py": "适配器内部实现：日线 akshare 回补网关",
    "fusion/monitor/quotes.py": "第三方 provider 实现：腾讯分钟线与逐笔行情",
    "fusion/news/sentiment.py": "第三方 provider 实现：akshare 指数/现价读取",
    "fusion/picker/fin_snapshot.py": "适配器内部实现：akshare 财务快照网关",
    "fusion/picker/sources.py": "第三方 provider 实现：东财/腾讯/新浪现价源",
    "fusion/picker/ths_fund_flow.py": "第三方 provider 实现：同花顺资金流接口",
    "fusion/sector/heat.py": "适配器内部实现：新浪全市场列表分页取数（成分股换手率汇总）",
    "tradingagents/dataflows/alpha_vantage_common.py": "第三方 provider 实现：Alpha Vantage 公共请求",
    "tradingagents/dataflows/providers/cn_akshare_provider.py": "第三方 provider 实现：A 股 akshare provider",
    "tradingagents/dataflows/providers/cn_baostock_provider.py": "第三方 provider 实现：baostock provider",
    "tradingagents/dataflows/providers/tushare_provider.py": "第三方 provider 实现：tushare provider",
    "tradingagents/dataflows/stockstats_utils.py": "第三方 provider 实现：yfinance 行情工具",
    "tradingagents/dataflows/trade_calendar.py": "第三方 provider 实现：akshare 交易日历",
    "tradingagents/dataflows/y_finance.py": "第三方 provider 实现：yfinance 行情",
    "tradingagents/dataflows/yfinance_news.py": "第三方 provider 实现：yfinance 新闻",
}

#: 白名单上限：与当前条目数相等。新增白名单必须显式抬这个数，diff 里看得见。
MAX_WHITELIST = 22

#: 私有链白名单：逐条写明理由，与直连白名单互不共用。初始为空——历史上出现过的
#: ``BOARD_LOADERS`` / ``FLOW_LOADERS`` / ``SPOT_LOADERS`` 已删净，没有需要豁免的文件。
PRIVATE_CHAIN_WHITELIST: Mapping[str, str] = {}

#: 私有链白名单上限：与当前条目数相等，新增必须显式抬这个数。
MAX_PRIVATE_CHAIN_WHITELIST = 0


class Violation(NamedTuple):
    """一条门禁违规：文件、形态、行号与一句原因。"""

    path: str
    code: str
    line: int
    detail: str


def _host_in(text: str) -> Optional[str]:
    lowered = str(text).lower()
    for host in MARKET_HOSTS:
        if host in lowered:
            return host
    return None


def _import_market_aliases(tree: ast.AST) -> dict:
    """本文件里行情库的本地绑定：``别名 -> 原模块/函数名``。"""
    aliases = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for item in node.names:
                root = item.name.split(".")[0]
                if root in MARKET_LIBS:
                    aliases[item.asname or root] = item.name
        elif isinstance(node, ast.ImportFrom) and node.module:
            root = node.module.split(".")[0]
            if root in MARKET_LIBS:
                for item in node.names:
                    if item.name != "*":
                        aliases[item.asname or item.name] = item.name
    return aliases


def _name_text(node: Optional[ast.AST]) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        base = _name_text(node.value)
        return f"{base}.{node.attr}" if base else node.attr
    return ""


def _is_gateway_receiver(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id.lower() in GATEWAY_RECEIVERS
    if isinstance(node, ast.Attribute):
        return node.attr.lower() in GATEWAY_RECEIVERS
    if isinstance(node, ast.Call):
        text = _name_text(node.func).lower()
        return text.endswith("module") or text.endswith("loader")
    return False


def _market_lib_violation(node: ast.Call, aliases: Mapping[str, str]) -> Optional[str]:
    if not aliases:
        return None
    func = node.func
    if isinstance(func, ast.Attribute):
        base = _name_text(func.value)
        if base.split(".")[0] in aliases:
            return f"调用第三方行情库 {aliases[base.split('.')[0]]}.{func.attr}"
        if FETCH_NAME.match(func.attr) and _is_gateway_receiver(func.value):
            return f"通过网关对象调用行情接口 {func.attr}"
    elif isinstance(func, ast.Name) and func.id in aliases:
        return f"调用第三方行情库 {aliases[func.id]}"
    elif isinstance(func, ast.Name) and func.id == "getattr" and node.args:
        first = node.args[0]
        if isinstance(first, ast.Name) and first.id in aliases:
            return f"经 getattr 调用第三方行情库 {aliases[first.id]}"
    return None


def _string_value(node: Optional[ast.AST]) -> Optional[str]:
    if node is None:
        return None
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(
            item.value for item in node.values if isinstance(item, ast.Constant) and isinstance(item.value, str)
        )
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _string_value(node.left)
        right = _string_value(node.right)
        if left is not None or right is not None:
            return (left or "") + (right or "")
    return None


def _market_const_names(tree: ast.AST) -> dict:
    """本文件里被赋成行情域名地址的变量名：``名 -> 域名``。"""
    names = {}
    for node in ast.walk(tree):
        targets = []
        value = None
        if isinstance(node, ast.Assign):
            targets = [item for item in node.targets if isinstance(item, ast.Name)]
            value = node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets = [node.target]
            value = node.value
        text = _string_value(value)
        host = _host_in(text) if text is not None else None
        if not host:
            continue
        for target in targets:
            names[target.id] = host
    return names


def _is_http_call(node: ast.Call) -> bool:
    func = node.func
    if isinstance(func, ast.Attribute):
        attr = func.attr.lower()
        base = _name_text(func.value).lower()
        if not base and isinstance(func.value, ast.Call):
            # ``requests.Session().get(...)`` / ``httpx.AsyncClient().get(...)``：
            # 接收者是构造函数调用，客户端名在它自己的 func 上。
            base = _name_text(func.value.func).lower()
        if attr == "urlopen":
            return True
        if attr in HTTP_METHODS and (
            any(hint in base for hint in HTTP_BASE_HINTS) or attr.startswith("_")
        ):
            return True
    if isinstance(func, ast.Name) and func.id in {"urlopen", "request_json"}:
        return True
    return False


def _http_violation(node: ast.Call, market_names: Mapping[str, str]) -> Optional[str]:
    for arg in list(node.args) + [item.value for item in node.keywords]:
        for child in ast.walk(arg):
            if isinstance(child, ast.Constant) and isinstance(child.value, str):
                host = _host_in(child.value)
                if host:
                    return f"直接请求外部行情域名 {host}"
            if isinstance(child, ast.Name) and child.id in market_names:
                return f"经常量 {child.id} 请求外部行情域名 {market_names[child.id]}"
    return None


def _provider_violations(tree: ast.AST) -> List[tuple]:
    provider_vars = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Call):
            func = node.value.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name.lower().endswith("provider"):
                provider_vars.update(
                    item.id for item in node.targets if isinstance(item, ast.Name)
                )
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        attr = node.func.attr.lower()
        if not (attr.startswith("fetch") or attr.startswith("get_") or attr.startswith("query")):
            continue
        base = node.func.value
        if isinstance(base, ast.Name) and base.id in provider_vars:
            hits.append((node.lineno, f"实例化 provider 后调用取数方法 {node.func.attr}"))
        elif isinstance(base, ast.Call):
            func = base.func
            name = func.id if isinstance(func, ast.Name) else (func.attr if isinstance(func, ast.Attribute) else "")
            if name.lower().endswith("provider"):
                hits.append((node.lineno, f"直接实例化 provider 并调用取数方法 {node.func.attr}"))
    return hits


#: 私有链常量的名字后缀。
PRIVATE_CHAIN_SUFFIX = "LOADERS"


def _module_scope_assignments(tree: ast.Module) -> Iterable[ast.AST]:
    """模块顶层（含 if/try 块内）的赋值语句；函数体与类体里的局部名不是模块常量。"""
    pending = list(tree.body)
    while pending:
        node = pending.pop()
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef, ast.Lambda)):
            continue
        if isinstance(node, (ast.Assign, ast.AnnAssign)):
            yield node
            continue
        pending.extend(ast.iter_child_nodes(node))


def _is_chain_element(node: ast.AST) -> bool:
    """链元素：函数/方法引用，或数据源名字符串。"""
    if isinstance(node, (ast.Name, ast.Attribute)):
        return True
    return isinstance(node, ast.Constant) and isinstance(node.value, str)


def _private_chain_violations(tree: ast.Module) -> List[tuple]:
    """模块私有链常量：``XXX_LOADERS = (load_a, '源名', ...)``。

    只认元组/列表，不认字典——字段名到函数的映射表没有顺序语义，不属于自建链。
    """
    hits = []
    for node in _module_scope_assignments(tree):
        value = node.value
        if value is None or not isinstance(value, (ast.Tuple, ast.List)):
            continue
        if not value.elts or not all(_is_chain_element(item) for item in value.elts):
            continue
        targets = node.targets if isinstance(node, ast.Assign) else [node.target]
        for target in targets:
            if isinstance(target, ast.Name) and target.id.endswith(PRIVATE_CHAIN_SUFFIX):
                hits.append((node.lineno, f"模块私有链常量 {target.id}：自行排列取数源顺序"))
    return hits


def scan_private_chains(source: str, path: str = "<sample>") -> List[Violation]:
    """扫描一段源码，只返回模块私有链常量这一种形态。"""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        # 语法错误已由 scan_text 统一上报，这里不重复计一条。
        return []
    return [
        Violation(path, "private_chain_constant", line, detail)
        for line, detail in _private_chain_violations(tree)
    ]


def _scan_direct_text(source: str, path: str = "<sample>") -> List[Violation]:
    """只判三种直连形态（私有链走 :func:`scan_private_chains`，白名单分开）。"""
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [Violation(path, "syntax_error", int(exc.lineno or 0), str(exc))]

    aliases = _import_market_aliases(tree)
    market_names = _market_const_names(tree)
    found: List[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        detail = _market_lib_violation(node, aliases)
        if detail:
            found.append(Violation(path, "third_party_lib_call", node.lineno, detail))
            continue
        if _is_http_call(node):
            detail = _http_violation(node, market_names)
            if detail:
                found.append(Violation(path, "direct_market_http", node.lineno, detail))
    for line, detail in _provider_violations(tree):
        found.append(Violation(path, "provider_direct_fetch", line, detail))
    return found


def scan_text(source: str, path: str = "<sample>") -> List[Violation]:
    """扫描一段源码，返回全部四种形态（三种直连 + 模块私有链）。"""
    return _scan_direct_text(source, path) + scan_private_chains(source, path)


def scan_paths(
    paths: Iterable[Path],
    *,
    root: Path,
    whitelist: Optional[Mapping[str, str]] = None,
    scanner: Callable[[str, str], List[Violation]] = scan_text,
) -> List[Violation]:
    """扫描给定文件；给了白名单时，命中白名单的相对路径整文件放行。"""
    violations: List[Violation] = []
    for path in paths:
        try:
            relative = path.relative_to(root).as_posix()
        except ValueError:
            relative = path.name
        if whitelist is not None and relative in whitelist:
            continue
        text = path.read_text(encoding="utf-8")
        violations.extend(scanner(text, relative))
    return violations


def repository_files(root: Path = PROJECT_ROOT) -> List[Path]:
    """门禁扫描范围内的全部 Python 文件（跳过字节码缓存）。"""
    files: List[Path] = []
    for relative in SCAN_DIRS:
        base = root / relative
        assert base.is_dir(), f"扫描目录不存在：{relative}"
        for path in sorted(base.rglob("*.py")):
            if "__pycache__" in path.parts:
                continue
            files.append(path)
    return files


def scan_repository(root: Path = PROJECT_ROOT) -> List[Violation]:
    """在真实仓库上跑门禁：直连按直连白名单、私有链按私有链白名单，各报各的。"""
    direct = scan_paths(
        repository_files(root), root=root, whitelist=WHITELIST, scanner=_scan_direct_text
    )
    return direct + scan_repository_private_chains(root)


def scan_repository_private_chains(root: Path = PROJECT_ROOT) -> List[Violation]:
    """在真实仓库上跑私有链判据：只报私有链白名单之外的文件。"""
    return scan_paths(
        repository_files(root),
        root=root,
        whitelist=PRIVATE_CHAIN_WHITELIST,
        scanner=scan_private_chains,
    )


# ---------------------------------------------------------------------------
# 门禁断言
# ---------------------------------------------------------------------------

def test_scan_covers_three_directories():
    files = [path.relative_to(PROJECT_ROOT).as_posix() for path in repository_files()]
    for directory in SCAN_DIRS:
        assert any(item.startswith(directory + "/") for item in files), directory


def test_repository_passes_gate():
    violations = scan_repository()
    assert violations == [], "\n".join(
        f"{item.path}:{item.line}: [{item.code}] {item.detail}" for item in violations
    )


def test_scan_text_includes_private_chain_form():
    """公开扫描入口必须覆盖全部四种形态，不能只认三种直连。"""
    found = scan_text("BOARD_LOADERS = (load_a, 'tonghuashun')\n", "sample.py")
    assert [item.code for item in found] == ["private_chain_constant"]


def test_whitelist_is_explicit_and_capped():
    assert len(WHITELIST) == MAX_WHITELIST, "白名单条目数必须与上限常量相等"
    for relative, reason in WHITELIST.items():
        assert relative.endswith(".py"), relative
        assert "*" not in relative and not relative.endswith("/"), "白名单只收具体文件，不收目录或通配"
        assert (PROJECT_ROOT / relative).is_file(), relative
        assert reason.startswith(REASON_PREFIXES), f"{relative} 的理由类别不明：{reason}"


def test_every_whitelist_entry_is_actually_flagged():
    """白名单只收真正有直连的文件，不预占位置，也不留已修好的陈旧条目。"""
    flagged = {
        item.path
        for path in repository_files()
        for item in scan_paths([path], root=PROJECT_ROOT)
    }
    assert set(WHITELIST) == flagged


def test_known_provider_file_is_detected_before_whitelist():
    """白名单不是跳过扫描：已知的直连文件必须能被扫描函数检出来。"""
    sample = PROJECT_ROOT / "fusion/picker/sources.py"
    raw = scan_paths([sample], root=PROJECT_ROOT)
    assert raw, "扫描函数应当检出已知的直连文件"
    assert scan_paths([sample], root=PROJECT_ROOT, whitelist=WHITELIST) == []


def test_detects_third_party_library_call(tmp_path):
    sample = tmp_path / "violation_lib.py"
    sample.write_text(
        "import akshare as ak\n\n"
        "def load():\n"
        "    return ak.stock_zh_a_hist(symbol='600000')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["third_party_lib_call"]
    assert "akshare" in found[0].detail


def test_detects_direct_market_http(tmp_path):
    sample = tmp_path / "violation_http.py"
    sample.write_text(
        "import requests\n\n"
        "def load():\n"
        "    return requests.get('https://push2.eastmoney.com/api/qt/clist/get')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["direct_market_http"]
    assert "eastmoney.com" in found[0].detail


def test_detects_urllib_market_http(tmp_path):
    sample = tmp_path / "violation_urllib.py"
    sample.write_text(
        "import urllib.request\n\n"
        "def load():\n"
        "    return urllib.request.urlopen('https://hq.sinajs.cn/list=sh600000')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["direct_market_http"]
    assert "sinajs.cn" in found[0].detail


def test_detects_market_http_through_module_constant(tmp_path):
    sample = tmp_path / "violation_const.py"
    sample.write_text(
        "import requests\n"
        "QUOTE_URL = 'https://qt.gtimg.cn/q='\n\n"
        "def load():\n"
        "    return requests.get(QUOTE_URL + 'sh600000')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["direct_market_http"]
    assert "QUOTE_URL" in found[0].detail


def test_detects_constructed_http_client(tmp_path):
    sample = tmp_path / "violation_session.py"
    sample.write_text(
        "import requests\n\n"
        "def load():\n"
        "    return requests.Session().get('https://push2.eastmoney.com/api/qt/clist/get')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["direct_market_http"]
    assert "eastmoney.com" in found[0].detail


def test_detects_provider_instantiation_and_fetch(tmp_path):
    sample = tmp_path / "violation_provider.py"
    sample.write_text(
        "from tradingagents.dataflows.providers.cn_akshare_provider import CnAkshareProvider\n\n"
        "def load():\n"
        "    provider = CnAkshareProvider()\n"
        "    return provider.fetch_bars('600000')\n",
        encoding="utf-8",
    )
    found = scan_paths([sample], root=tmp_path)
    assert [item.code for item in found] == ["provider_direct_fetch"]
    assert "fetch_bars" in found[0].detail


def test_clean_business_module_is_not_flagged(tmp_path):
    """普通业务代码（非行情库、非行情域名、非 provider）不许被误伤。"""
    sample = tmp_path / "clean.py"
    sample.write_text(
        "import requests\n\n"
        "def load():\n"
        "    # 说明里提到 https://push2.eastmoney.com 不算请求\n"
        "    return requests.get('https://example.com/health')\n\n"
        "def ask(client):\n"
        "    return client.get_llm()\n",
        encoding="utf-8",
    )
    assert scan_paths([sample], root=tmp_path) == []


def test_detects_private_chain_tuple(tmp_path):
    sample = tmp_path / "violation_chain_tuple.py"
    sample.write_text(
        "def load_eastmoney():\n"
        "    return 'eastmoney'\n\n"
        "def load_ths():\n"
        "    return 'ths'\n\n"
        "BOARD_LOADERS = (load_eastmoney, 'tonghuashun', load_ths)\n",
        encoding="utf-8",
    )
    found = scan_private_chains(sample.read_text(encoding="utf-8"), sample.name)
    assert [item.code for item in found] == ["private_chain_constant"]
    assert "BOARD_LOADERS" in found[0].detail


def test_detects_private_chain_list_with_underscore_prefix(tmp_path):
    sample = tmp_path / "violation_chain_list.py"
    sample.write_text(
        "from typing import List\n\n"
        "_SPOT_LOADERS: List[str] = ['akshare', 'tushare']\n",
        encoding="utf-8",
    )
    found = scan_private_chains(sample.read_text(encoding="utf-8"), sample.name)
    assert [item.code for item in found] == ["private_chain_constant"]
    assert "_SPOT_LOADERS" in found[0].detail


def test_private_chain_dict_mapping_is_not_flagged(tmp_path):
    """字段名 -> 函数的映射表没有顺序语义，不是私有链；局部变量也不算模块常量。"""
    sample = tmp_path / "not_chain_dict.py"
    sample.write_text(
        "from typing import Callable, Dict\n\n"
        "_FIELD_LOADERS: Dict[str, Callable[[], object]] = {\n"
        "    'open': lambda: object(),\n"
        "    'turnover': lambda: object(),\n"
        "}\n\n"
        "SPOT_LOADERS = {'akshare': lambda: 1}\n\n"
        "INDEX_LOADERS = (10, 20)\n\n"
        "def build():\n"
        "    def load_a():\n"
        "        return 'a'\n"
        "    LOCAL_LOADERS = (load_a,)\n"
        "    return LOCAL_LOADERS\n",
        encoding="utf-8",
    )
    assert scan_private_chains(sample.read_text(encoding="utf-8"), sample.name) == []


def test_private_chain_is_not_exempted_by_direct_whitelist(tmp_path):
    """直连白名单是「允许直连」的许可证，不是「允许自建私有链」，两套白名单互不放行。"""
    relative = "fusion/sector/heat.py"
    assert relative in WHITELIST, "样例必须取自直连白名单，才能验证两套白名单互不放行"
    target = tmp_path / relative
    target.parent.mkdir(parents=True)
    target.write_text(
        "def load_a():\n"
        "    return 'a'\n\n"
        "BOARD_LOADERS = (load_a,)\n",
        encoding="utf-8",
    )
    assert scan_paths([target], root=tmp_path, whitelist=WHITELIST) == []
    chain = scan_paths(
        [target], root=tmp_path, whitelist=PRIVATE_CHAIN_WHITELIST, scanner=scan_private_chains
    )
    assert [item.code for item in chain] == ["private_chain_constant"]


def test_private_chain_whitelist_is_explicit_and_capped():
    assert len(PRIVATE_CHAIN_WHITELIST) == MAX_PRIVATE_CHAIN_WHITELIST, "私有链白名单条目数必须与上限常量相等"
    for relative, reason in PRIVATE_CHAIN_WHITELIST.items():
        assert relative.endswith(".py"), relative
        assert "*" not in relative and not relative.endswith("/"), "私有链白名单只收具体文件，不收目录或通配"
        assert (PROJECT_ROOT / relative).is_file(), relative
        assert reason.startswith(REASON_PREFIXES), f"{relative} 的理由类别不明：{reason}"


def test_every_private_chain_whitelist_entry_is_actually_flagged():
    """私有链白名单只收真正有私有链的文件，不预占位置，也不留已修好的陈旧条目。"""
    flagged = {
        item.path
        for path in repository_files()
        for item in scan_paths([path], root=PROJECT_ROOT, scanner=scan_private_chains)
    }
    assert set(PRIVATE_CHAIN_WHITELIST) == flagged


def test_repository_has_no_private_chain_constant():
    violations = scan_repository_private_chains()
    assert violations == [], "\n".join(
        f"{item.path}:{item.line}: [{item.code}] {item.detail}" for item in violations
    )
