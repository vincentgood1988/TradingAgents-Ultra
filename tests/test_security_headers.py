"""安全响应头中间件（Q-06 / SEC-05）：五项头到位、仅 HTTPS 发 HSTS、同名头不重复。"""

from fastapi import FastAPI
from fastapi.responses import PlainTextResponse, StreamingResponse
from fastapi.testclient import TestClient

from api.security_headers import (
    HSTS_HEADERS,
    SECURITY_HEADERS,
    SecurityHeadersMiddleware,
)


def _client(*, schema: str = "http", duplicate: bool = False) -> TestClient:
    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)
    if duplicate:
        # 重复注册：外层写过之后，内层必须识别出同名头并跳过
        app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/plain")
    def plain():
        return PlainTextResponse("ok")

    @app.get("/pre-set")
    def pre_set():
        return PlainTextResponse("ok", headers={"X-Frame-Options": "SAMEORIGIN"})

    @app.get("/stream")
    def stream():
        # SSE / 流式输出：中间件只在响应头事件上补头，不能把分段内容拼成一整块
        def chunks():
            yield "a"
            yield "b"

        return StreamingResponse(chunks(), media_type="text/event-stream")

    return TestClient(app, base_url=f"{schema}://testserver")


def test_four_headers_on_http():
    r = _client().get("/plain")
    assert r.status_code == 200
    for name, value in SECURITY_HEADERS:
        assert r.headers[name] == value
    # HSTS 只对 HTTPS 生效，明文请求不发
    assert HSTS_HEADERS[0][0] not in r.headers


def test_hsts_only_on_https():
    r = _client(schema="https").get("/plain")
    for name, value in HSTS_HEADERS:
        assert r.headers[name] == value


def test_existing_header_is_not_appended():
    r = _client().get("/pre-set")
    assert r.headers.get_list("x-frame-options") == ["SAMEORIGIN"]


def test_duplicate_registration_keeps_single_value():
    r = _client(duplicate=True).get("/plain")
    for name, _ in SECURITY_HEADERS:
        assert len(r.headers.get_list(name)) == 1, name


def test_streaming_response_keeps_headers_and_body():
    r = _client().get("/stream")
    assert r.status_code == 200
    assert r.text == "ab"
    assert r.headers["content-type"].startswith("text/event-stream")
    for name, value in SECURITY_HEADERS:
        assert r.headers[name] == value
