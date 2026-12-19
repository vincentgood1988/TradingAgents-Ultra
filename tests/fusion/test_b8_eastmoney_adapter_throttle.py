"""B8 判据 4：东财通道串行限流实测（真时间读数 + 假 sleep 定点）。

东财系接口共用一套风控面，只能靠「自限速」保证不越线。本文件同时钉住两件事：

1. **真的是串行**：任意时刻只有一个请求在途，并发调用会被排成单队列；
2. **间隔真的生效**：相邻两次请求的起点间隔不小于配置的最小间隔，
   ``stats()`` 给出的实测最小间隔就是这条判据的读数。
"""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace

import pytest

from fusion.adapters.eastmoney import EastmoneyChannel


class _RecorderHttp:
    """记录在途峰值与每次请求的时刻；``latency`` 模拟真实请求耗时。"""

    def __init__(self, latency: float = 0.02, status: int = 200) -> None:
        self.latency = latency
        self.status = status
        self.inflight = 0
        self.peak = 0
        self.starts = []
        self._lock = threading.Lock()

    def get(self, url, params=None, headers=None, timeout=None, **kwargs):
        with self._lock:
            self.inflight += 1
            self.peak = max(self.peak, self.inflight)
            self.starts.append(time.monotonic())
        if self.latency > 0:
            time.sleep(self.latency)
        with self._lock:
            self.inflight -= 1
        return SimpleNamespace(status_code=self.status, text="{}")


def _run_concurrent(channel: EastmoneyChannel, count: int) -> float:
    """并发发起 ``count`` 次请求，返回墙钟耗时。"""
    threads = [
        threading.Thread(target=channel.get, args=("https://datacenter-web.eastmoney.com/api/data/v1/get",))
        for _ in range(count)
    ]
    started = time.monotonic()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    return time.monotonic() - started


def test_concurrent_calls_are_serial_and_spaced_by_real_clock():
    """5 次并发 → 在途峰值 1，墙钟 ≥ 4×间隔，逐次间隔 ≥ 间隔（真时间读数）。"""
    http = _RecorderHttp(latency=0.01)
    interval = 0.05
    channel = EastmoneyChannel(http=http, interval=interval, jitter=0)

    elapsed = _run_concurrent(channel, 5)

    stats = channel.stats()
    assert channel.calls == 5
    assert http.peak == 1, "同一时刻只允许一个请求在途"
    assert elapsed >= (5 - 1) * interval - 0.01
    assert stats["serial"] is True
    assert stats["observed_min_gap_sec"] >= interval - 0.005
    assert stats["min_interval_sec"] == interval
    gaps = [round(b - a, 4) for a, b in zip(http.starts, http.starts[1:])]
    assert all(gap >= interval - 0.005 for gap in gaps)


def test_real_reading_is_recorded_for_the_checklist():
    """把实测读数打出来（``pytest -s`` 可见），完成清单贴的就是这份读数。"""
    http = _RecorderHttp(latency=0.005)
    channel = EastmoneyChannel(http=http, interval=0.08, jitter=0)
    elapsed = _run_concurrent(channel, 6)
    stats = channel.stats()
    print(f"\n东财串行限流实测：并发 6 次，墙钟 {elapsed:.4f}s，在途峰值 {http.peak}")
    print(f"读数 {stats}")
    assert http.peak == 1
    assert stats["observed_min_gap_sec"] >= 0.075
    assert elapsed >= 5 * 0.08 - 0.02


def test_interval_wait_is_computed_from_last_request_start():
    """第二次起每次都要等够间隔：用可控时钟直接验算法，不靠真睡。"""
    clock = [1000.0]
    sleeps = []
    channel = EastmoneyChannel(
        http=_RecorderHttp(latency=0),
        interval=1.0,
        jitter=0,
        sleep=sleeps.append,
        clock=lambda: clock[0],
    )
    channel.get("https://example.invalid/1")
    assert sleeps == []  # 第一次不等
    clock[0] += 0.25
    assert channel.wait_seconds() == pytest.approx(0.75)
    channel.get("https://example.invalid/2")
    assert sleeps == [pytest.approx(0.75)]


def test_jitter_is_added_on_top_of_interval():
    """抖动只会加长间隔，不会缩短；范围落在 [间隔, 间隔+抖动]。"""
    clock = [0.0]
    sleeps = []
    channel = EastmoneyChannel(
        http=_RecorderHttp(latency=0),
        interval=0.2,
        jitter=0.3,
        sleep=sleeps.append,
        clock=lambda: clock[0],
    )
    channel.get("https://example.invalid/1")
    # 时钟不动 → 距上次起点 0 秒，要等满一个间隔再加抖动。
    for _ in range(20):
        delay = channel.wait_seconds()
        assert 0.2 - 1e-9 <= delay <= 0.2 + 0.3 + 1e-9
    # 已经等够间隔 → 间隔部分为 0，抖动最多 0.3，绝不超过抖动上限。
    clock[0] += 0.2
    for _ in range(20):
        delay = channel.wait_seconds()
        assert 0.0 <= delay <= 0.3 + 1e-9


def test_failed_request_still_counts_and_keeps_the_same_pace():
    """上游失败不改节奏：调用数照记，下一次仍按间隔排队。"""
    clock = [0.0]
    sleeps = []

    class _Boom:
        def get(self, *args, **kwargs):
            raise RuntimeError("502")

    channel = EastmoneyChannel(http=_Boom(), interval=1.0, jitter=0, sleep=sleeps.append,
                               clock=lambda: clock[0])
    for _ in range(2):
        with pytest.raises(RuntimeError):
            channel.get("https://example.invalid/x")
    assert channel.calls == 2
    assert sleeps == [pytest.approx(1.0)]


def test_stats_samples_are_capped():
    """长期运行不占内存：读数只留最近若干次间隔。"""
    channel = EastmoneyChannel(http=_RecorderHttp(latency=0), interval=0.0, jitter=0)
    for index in range(80):
        channel.get(f"https://example.invalid/{index}")
    stats = channel.stats()
    assert stats["calls"] == 80
    assert stats["samples"] <= 63
    assert len(stats["observed_gaps_sec"]) <= 8
