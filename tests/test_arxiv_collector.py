"""Offline unit, concurrency, and integration tests for ArxivCollector."""

import logging
import socket
import threading
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from fomo_labs.collectors import (
    ArxivCollector,
    Collector,
    CollectorConnectionError,
    CollectorFetchError,
    CollectorParseError,
    CollectorTimeoutError,
    CollectorValidationError,
    GitHubCollector,
    HackerNewsCollector,
    RequestThrottle,
    RSSCollector,
)
from fomo_labs.collectors import arxiv as arxiv_module
from fomo_labs.models import ContentCategory, ContentType, Source, SourceType
from fomo_labs.trends import SignalName, run_discovery

PUBLIC_IP = "93.184.216.34"
ARXIV_QUERY_URL = (
    "https://export.arxiv.org/api/query?search_query=cat:cs.AI&max_results=5"
)
REF_TIME = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)

SAMPLE_ARXIV_ATOM = b"""<?xml version="1.0" encoding="UTF-8"?>
<feed xmlns="http://www.w3.org/2005/Atom">
  <title>ArXiv Query</title>
  <entry>
    <id>http://arxiv.org/abs/2612.12345v2</id>
    <title>  Scaling Local\n  Reasoning   Models  </title>
    <summary>  Compact models\n  trained with distilled traces.  </summary>
    <published>2026-12-24T11:00:00Z</published>
    <updated>2026-12-24T11:30:00Z</updated>
    <link rel="alternate" type="text/html" href="http://arxiv.org/abs/2612.12345v2" />
    <link title="pdf" rel="related" type="application/pdf"
          href="http://arxiv.org/pdf/2612.12345v2" />
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2612.12345v1</id>
    <title>Duplicate Base ID Earlier Version</title>
    <summary>Should be skipped by base ID dedup.</summary>
    <published>2026-12-23T11:00:00Z</published>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/cs/0601001v1</id>
    <title>Legacy Paper Entry</title>
    <summary>Fallback updated date test.</summary>
    <published>not-a-valid-date</published>
    <updated>2026-12-20T08:00:00+02:00</updated>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/../../etc/passwd</id>
    <title>Hostile Paper ID</title>
    <summary>Must be skipped safely.</summary>
  </entry>
  <entry>
    <id>http://arxiv.org/abs/2612.99999</id>
    <title>   </title>
    <summary>Blank title skipped.</summary>
  </entry>
</feed>
"""


def _make_resolver(
    mapping: dict[str, list[str]] | None = None,
    *,
    default_ip: str = PUBLIC_IP,
):
    def _resolve(host: str, port: int, type: int = 0):  # noqa: A002
        ips = mapping.get(host.lower(), [default_ip]) if mapping else [default_ip]
        return [
            (socket.AF_INET6 if ":" in ip else socket.AF_INET, type, 0, "", (ip, port))
            for ip in ips
        ]

    return _resolve


def _make_source(
    url: str = ARXIV_QUERY_URL,
    *,
    name: str = "arXiv CS.AI",
    source_type: SourceType = SourceType.ARXIV,
    enabled: bool = True,
) -> Source:
    return Source(name=name, source_type=source_type, base_url=url, enabled=enabled)


def _mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=False)


def _fast_throttle() -> RequestThrottle:
    return RequestThrottle(clock=lambda: 0.0, sleep=lambda _s: None)


class _FakeClock:
    """Thread-safe fake monotonic clock with recorded sleep calls."""

    def __init__(self, start: float = 0.0, *, extra_stall: float = 0.0) -> None:
        self._lock = threading.Lock()
        self.now = start
        self.extra_stall = extra_stall
        self.sleeps: list[float] = []

    def clock(self) -> float:
        with self._lock:
            return self.now

    def sleep(self, seconds: float) -> None:
        with self._lock:
            self.sleeps.append(seconds)
            self.now += seconds + self.extra_stall


# --- Constructor, defaults, and singleton ---


def test_arxiv_collector_defaults_singleton_and_validation() -> None:
    """Defaults match spec; default collectors share _DEFAULT_ARXIV_THROTTLE."""
    c1 = ArxivCollector(resolver=_make_resolver())
    c2 = ArxivCollector(resolver=_make_resolver())
    assert isinstance(c1, Collector)
    assert c1._throttle is arxiv_module._DEFAULT_ARXIV_THROTTLE
    assert c1._throttle is c2._throttle
    assert c1.timeout == 15.0
    assert c1.max_response_bytes == 2 * 1024 * 1024
    assert c1.max_redirects == 3
    assert c1.max_items == 25
    assert c1.min_request_interval_seconds == 3.0
    assert c1.default_category == ContentCategory.RESEARCH
    assert c1.default_content_type == ContentType.RESEARCH_PAPER

    for bad_kwargs in (
        {"max_items": 0},
        {"max_items": 51},
        {"max_items": True},
        {"min_request_interval_seconds": -0.1},
        {"min_request_interval_seconds": float("nan")},
        {"min_request_interval_seconds": float("inf")},
        {"min_request_interval_seconds": 10**400},
        {"min_request_interval_seconds": True},
        {"timeout": 0},
    ):
        with pytest.raises(ValueError):
            ArxivCollector(**bad_kwargs)  # type: ignore[arg-type]


# --- Exclusive FIFO RequestThrottle concurrency & edge cases ---


def test_throttle_completion_to_start_spacing_and_late_wake() -> None:
    """Cooldown runs from request completion; late wakeup extends next start."""
    fake = _FakeClock(start=0.0)
    throttle = RequestThrottle(clock=fake.clock, sleep=fake.sleep)

    # First request starts at t=0.0 and finishes at t=1.0.
    with throttle.acquire(3.0):
        fake.now = 1.0
    assert throttle._last_completed_at == pytest.approx(1.0)
    assert throttle._in_flight is False

    # Second request arrives at t=1.5 -> elapsed=0.5 -> sleeps 2.5 -> starts at t=4.0.
    # Simulate late wake (+2.0s OS stall during sleep) -> actually starts at t=6.0,
    # finishes at t=6.5.
    fake.now = 1.5
    fake.extra_stall = 2.0
    with throttle.acquire(3.0):
        assert fake.now == pytest.approx(6.0)
        fake.now = 6.5
    assert fake.sleeps == [pytest.approx(2.5)]
    assert throttle._last_completed_at == pytest.approx(6.5)

    # Third request arrives at t=6.5 -> must sleep FULL 3.0s until t=9.5.
    fake.extra_stall = 0.0
    with throttle.acquire(3.0):
        assert fake.now == pytest.approx(9.5)
    assert fake.sleeps == [pytest.approx(2.5), pytest.approx(3.0)]


class _TrackingByteStream(httpx.SyncByteStream):
    """SyncByteStream that invokes callbacks during streaming and on actual close."""

    def __init__(
        self,
        payload: bytes,
        *,
        on_iter_start: Callable[[], None] | None = None,
        on_iter_end: Callable[[], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self._payload = payload
        self._on_iter_start = on_iter_start
        self._on_iter_end = on_iter_end
        self._on_close = on_close
        self._closed = False

    def __iter__(self) -> Iterator[bytes]:
        if self._on_iter_start is not None:
            self._on_iter_start()
        yield self._payload
        if self._on_iter_end is not None:
            self._on_iter_end()

    def close(self) -> None:
        if not self._closed:
            self._closed = True
            if self._on_close is not None:
                self._on_close()


def _wait_for_waiter_count(
    throttle: RequestThrottle, expected: int, *, timeout: float = 2.0
) -> None:
    """Wait until the throttle has the expected number of queued waiters."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with throttle._condition:
            if len(throttle._active_waiters) == expected:
                return
        time.sleep(0.002)
    with throttle._condition:
        actual = len(throttle._active_waiters)
    raise AssertionError(f"Timed out waiting for {expected} waiters; got {actual}.")


def test_throttle_prevents_overlap_across_threads_and_collectors() -> None:
    """Four concurrent threads never overlap; cooldown runs from stream closure."""
    cooldown = 0.10
    throttle = RequestThrottle(clock=time.monotonic, sleep=time.sleep)
    state_lock = threading.Lock()
    current_in_flight = 0
    max_in_flight = 0
    next_req_id = 0
    closed_count = 0
    events: list[tuple[str, int]] = []
    intervals: list[tuple[int, float, float]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal current_in_flight, max_in_flight, next_req_id
        started = time.monotonic()
        with state_lock:
            next_req_id += 1
            req_id = next_req_id
            current_in_flight += 1
            max_in_flight = max(max_in_flight, current_in_flight)
            events.append(("start", req_id))

        def _hold_stream_open() -> None:
            # Keep the response stream open after MockTransport returns.
            time.sleep(0.025)

        def _record_body_end() -> None:
            with state_lock:
                events.append(("body_end", req_id))

        def _record_close() -> None:
            nonlocal current_in_flight, closed_count
            closed_at = time.monotonic()
            with state_lock:
                events.append(("close", req_id))
                intervals.append((req_id, started, closed_at))
                current_in_flight -= 1
                closed_count += 1

        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            stream=_TrackingByteStream(
                SAMPLE_ARXIV_ATOM,
                on_iter_start=_hold_stream_open,
                on_iter_end=_record_body_end,
                on_close=_record_close,
            ),
        )

    with _mock_client(handler) as ca, _mock_client(handler) as cb:
        col_a = ArxivCollector(
            min_request_interval_seconds=cooldown,
            throttle=throttle,
            client=ca,
            resolver=_make_resolver(),
        )
        col_b = ArxivCollector(
            min_request_interval_seconds=cooldown,
            throttle=throttle,
            client=cb,
            resolver=_make_resolver(),
        )
        barrier = threading.Barrier(4)

        def _worker(collector: ArxivCollector) -> int:
            barrier.wait(timeout=2.0)
            return len(collector.collect(_make_source()))

        with ThreadPoolExecutor(max_workers=4) as pool:
            futs = [
                pool.submit(_worker, col_a),
                pool.submit(_worker, col_b),
                pool.submit(_worker, col_a),
                pool.submit(_worker, col_b),
            ]
            assert [f.result(timeout=5.0) for f in futs] == [2, 2, 2, 2]

    assert max_in_flight == 1
    assert closed_count == 4
    assert len(intervals) == 4
    # Each request must start, finish streaming, and close before the next starts.
    assert [name for name, _ in events] == ["start", "body_end", "close"] * 4
    for i in range(0, len(events), 3):
        assert events[i][1] == events[i + 1][1] == events[i + 2][1]
    # Because close() runs strictly before guard release records _last_completed_at
    # and acquire() re-checks clock() - _last_completed_at >= cooldown, the exact
    # post-close gap must be >= cooldown with no flaky margin needed.
    for (_, _, prev_closed), (_, next_start, _) in zip(
        intervals, intervals[1:], strict=False
    ):
        assert next_start >= prev_closed + cooldown
    assert throttle._in_flight is False
    with throttle._condition:
        assert len(throttle._active_waiters) == 0


def test_throttle_slow_request_blocks_overlap_and_enforces_post_completion_gap() -> (
    None
):
    """Thread B stays blocked until Thread A's response stream closes plus cooldown."""
    cooldown = 0.12
    throttle = RequestThrottle(clock=time.monotonic, sleep=time.sleep)
    a_streaming = threading.Event()
    release_a = threading.Event()
    a_closed = threading.Event()
    b_entered = threading.Event()
    events: list[tuple[str, float]] = []
    ev_lock = threading.Lock()

    def _record(name: str) -> None:
        with ev_lock:
            events.append((name, time.monotonic()))

    def handler_a(request: httpx.Request) -> httpx.Response:
        _record("a_start")

        def _pause_stream() -> None:
            a_streaming.set()
            assert release_a.wait(timeout=2.0), "Timed out waiting to release stream A"

        def _on_a_close() -> None:
            _record("a_close")
            a_closed.set()

        response = httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            stream=_TrackingByteStream(
                SAMPLE_ARXIV_ATOM,
                on_iter_start=_pause_stream,
                on_iter_end=lambda: _record("a_stream_end"),
                on_close=_on_a_close,
            ),
        )
        _record("a_handler_return")
        return response

    def handler_b(request: httpx.Request) -> httpx.Response:
        _record("b_start")
        b_entered.set()
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            content=SAMPLE_ARXIV_ATOM,
        )

    with _mock_client(handler_a) as ca, _mock_client(handler_b) as cb:
        col_a = ArxivCollector(
            min_request_interval_seconds=cooldown,
            throttle=throttle,
            client=ca,
            resolver=_make_resolver(),
        )
        col_b = ArxivCollector(
            min_request_interval_seconds=cooldown,
            throttle=throttle,
            client=cb,
            resolver=_make_resolver(),
        )
        with ThreadPoolExecutor(max_workers=2) as pool:
            fut_a = pool.submit(col_a.collect, _make_source())
            assert a_streaming.wait(timeout=2.0)
            fut_b = pool.submit(col_b.collect, _make_source())
            # Confirm B is queued behind A while A's response stream is still open.
            _wait_for_waiter_count(throttle, 1, timeout=2.0)
            assert not b_entered.wait(timeout=0.05)
            release_a.set()
            assert a_closed.wait(timeout=2.0)
            assert len(fut_a.result(timeout=2.0)) == 2
            assert len(fut_b.result(timeout=2.0)) == 2

    ev_map = dict(events)
    assert [name for name, _ in events] == [
        "a_start",
        "a_handler_return",
        "a_stream_end",
        "a_close",
        "b_start",
    ]
    assert ev_map["b_start"] >= ev_map["a_close"] + cooldown
    assert throttle._in_flight is False
    with throttle._condition:
        assert len(throttle._active_waiters) == 0


def test_throttle_http_exception_releases_guard_and_enforces_cooldown() -> None:
    """HTTP error releases _in_flight, records completion, and enforces cooldown."""
    fake = _FakeClock(start=0.0)
    throttle = RequestThrottle(clock=fake.clock, sleep=fake.sleep)
    call_count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        fake.now += 1.0
        if call_count == 1:
            raise httpx.ReadTimeout("slow failure")
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            content=SAMPLE_ARXIV_ATOM,
        )

    with _mock_client(handler) as client:
        collector = ArxivCollector(
            min_request_interval_seconds=3.0,
            throttle=throttle,
            client=client,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorTimeoutError):
            collector.collect(_make_source())
        assert throttle._in_flight is False
        assert throttle._last_completed_at == pytest.approx(1.0)
        assert len(throttle._active_waiters) == 0

        items = collector.collect(_make_source())

    assert len(items) == 2
    assert fake.sleeps == [pytest.approx(3.0)]


def test_throttle_interrupt_in_sleep_cleans_ticket_and_preserves_last_completed() -> (
    None
):
    """Interrupted waiter B cleans ticket while queued waiter C proceeds cleanly."""
    clock_lock = threading.Lock()
    fake_now = 0.0
    a_acquired = threading.Event()
    release_a = threading.Event()
    a_finished = threading.Event()
    b_in_sleep = threading.Event()
    trigger_b_interrupt = threading.Event()
    b_failed = threading.Event()
    c_in_sleep = threading.Event()
    release_c_sleep = threading.Event()
    c_acquired = threading.Event()
    c_finished = threading.Event()

    b_sleeps: list[float] = []
    c_sleeps: list[float] = []
    errors: dict[str, BaseException] = {}

    def fake_clock() -> float:
        with clock_lock:
            return fake_now

    def controlled_sleep(seconds: float) -> None:
        nonlocal fake_now
        thread_name = threading.current_thread().name
        if thread_name == "thread-B":
            b_sleeps.append(seconds)
            b_in_sleep.set()
            assert trigger_b_interrupt.wait(timeout=2.0), "Timed out interrupting B"
            raise RuntimeError("sleep interrupted")
        if thread_name == "thread-C":
            c_sleeps.append(seconds)
            c_in_sleep.set()
            assert release_c_sleep.wait(timeout=2.0), "Timed out releasing C sleep"
            with clock_lock:
                fake_now += seconds
            return
        raise AssertionError(f"Unexpected thread calling sleep: {thread_name}")

    throttle = RequestThrottle(clock=fake_clock, sleep=controlled_sleep)

    def worker_a() -> None:
        nonlocal fake_now
        try:
            with throttle.acquire(3.0):
                a_acquired.set()
                assert release_a.wait(timeout=2.0), "Timed out waiting to release A"
                with clock_lock:
                    fake_now = 0.5
        except BaseException as exc:
            errors["A"] = exc
        finally:
            a_finished.set()

    def worker_b() -> None:
        try:
            with throttle.acquire(3.0):
                raise AssertionError("B must not enter yield after interrupted sleep")
        except BaseException as exc:
            errors["B"] = exc
        finally:
            b_failed.set()

    def worker_c() -> None:
        nonlocal fake_now
        try:
            with throttle.acquire(3.0):
                with clock_lock:
                    assert fake_now == pytest.approx(3.5)
                    fake_now = 4.0
                assert throttle._last_completed_at == pytest.approx(0.5)
                c_acquired.set()
        except BaseException as exc:
            errors["C"] = exc
        finally:
            c_finished.set()

    thread_a = threading.Thread(target=worker_a, name="thread-A")
    thread_b = threading.Thread(target=worker_b, name="thread-B")
    thread_c = threading.Thread(target=worker_c, name="thread-C")

    # 1. A acquires and holds the guard.
    thread_a.start()
    assert a_acquired.wait(timeout=2.0)

    # 2. B queues behind A, then 3. C queues behind B (strict FIFO ordering).
    thread_b.start()
    _wait_for_waiter_count(throttle, 1, timeout=2.0)
    thread_c.start()
    _wait_for_waiter_count(throttle, 2, timeout=2.0)

    # 4. Release A (completing at t=0.5); B wakes first and enters cooldown sleep.
    release_a.set()
    assert a_finished.wait(timeout=2.0)
    assert b_in_sleep.wait(timeout=2.0)
    with throttle._condition:
        assert throttle._in_flight is False
        assert throttle._last_completed_at == pytest.approx(0.5)
        assert len(throttle._active_waiters) == 2
    assert b_sleeps == [pytest.approx(3.0)]

    # 5. Interrupt B's sleep; B must remove its ticket and wake C.
    trigger_b_interrupt.set()
    assert b_failed.wait(timeout=2.0)
    thread_b.join(timeout=2.0)
    assert not thread_b.is_alive()

    # 6. C must be notified, observe B's ticket removed and _last_completed_at intact.
    assert c_in_sleep.wait(timeout=2.0)
    with throttle._condition:
        assert throttle._in_flight is False
        assert throttle._last_completed_at == pytest.approx(0.5)
        assert len(throttle._active_waiters) == 1
    assert c_sleeps == [pytest.approx(3.0)]

    # 7. Let C finish cooldown, acquire, and complete cleanly.
    release_c_sleep.set()
    assert c_acquired.wait(timeout=2.0)
    assert c_finished.wait(timeout=2.0)

    thread_a.join(timeout=2.0)
    thread_c.join(timeout=2.0)
    assert not thread_a.is_alive()
    assert not thread_c.is_alive()

    # 8. Verify exceptions and final throttle consistency.
    assert "A" not in errors
    assert "C" not in errors
    assert isinstance(errors.get("B"), RuntimeError)
    assert "sleep interrupted" in str(errors["B"])
    assert throttle._in_flight is False
    assert throttle._last_completed_at == pytest.approx(4.0)
    with throttle._condition:
        assert len(throttle._active_waiters) == 0


def test_throttle_skips_disabled_or_invalid_and_guards_every_redirect_hop() -> None:
    """Invalid/disabled sources skip guard; redirects acquire guard per hop."""
    fake = _FakeClock(start=0.0)
    throttle = RequestThrottle(clock=fake.clock, sleep=fake.sleep)
    hops = 0

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        nonlocal hops
        hops += 1
        assert throttle._in_flight is True
        fake.now += 0.5  # simulate 0.5s HTTP request duration
        if hops == 1:
            return httpx.Response(302, headers={"Location": ARXIV_QUERY_URL})
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            content=SAMPLE_ARXIV_ATOM,
        )

    with _mock_client(redirect_handler) as client:
        collector = ArxivCollector(
            min_request_interval_seconds=3.0,
            throttle=throttle,
            client=client,
            resolver=_make_resolver(),
        )
        assert collector.collect(_make_source(enabled=False)) == []
        assert fake.sleeps == []
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source("https://export.arxiv.org/api/query"))
        assert fake.sleeps == []

        items = collector.collect(_make_source())

    assert len(items) == 2
    assert hops == 2
    assert fake.sleeps == [pytest.approx(3.0)]
    assert throttle._in_flight is False
    assert len(throttle._active_waiters) == 0


# --- Strict URL, query, and id_list validation ---


@pytest.mark.parametrize(
    "valid_url",
    [
        "https://export.arxiv.org/api/query?search_query=cat:cs.AI&max_results=5",
        "https://export.arxiv.org/api/query?search_query=all:llm+AND+cat:cs.LG&sortBy=submittedDate&sortOrder=descending",
        "https://export.arxiv.org/api/query?search_query=ti:%22reasoning%20model%22&start=0",
        "https://export.arxiv.org/api/query?search_query=au:lecun&sortBy=relevance&sortOrder=ascending",
        "https://export.arxiv.org/api/query?search_query=submittedDate:[202612010000+TO+202612242359]",
        "https://export.arxiv.org/api/query?id_list=2612.12345v2,cs/0601001v1",
        "https://export.arxiv.org:443/api/query?id_list=math.GT/0309136",
    ],
)
def test_accepts_legitimate_arxiv_query_syntax(valid_url: str) -> None:
    """Valid arXiv search queries and id_list values pass strict validation."""
    source = _make_source(valid_url)
    params = arxiv_module._parse_arxiv_query_url(str(source.base_url))
    assert params.search_query or params.id_list


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://export.arxiv.org/api/query?search_query=cat:cs.AI",
        "https://arxiv.org/api/query?search_query=cat:cs.AI",
        "https://export.arxiv.org:8443/api/query?search_query=cat:cs.AI",
        "https://user:pass@export.arxiv.org/api/query?search_query=cat:cs.AI",
        "https://export.arxiv.org/api/query/?search_query=cat:cs.AI",
        "https://export.arxiv.org/api/%71uery?search_query=cat:cs.AI",
        "https://export.arxiv.org/api/query?search_query=cat:cs.AI#frag",
        "https://export.arxiv.org/api/query",
        "https://export.arxiv.org/api/query?start=0",
        "https://export.arxiv.org/api/query?search_query=cat:cs.AI&unknown=1",
        "https://export.arxiv.org/api/query?search_query=a&search_query=b",
        "https://export.arxiv.org/api/query?search_query=bad%ZZ",
        "https://export.arxiv.org/api/query?search_query=bad%ff",
        "https://export.arxiv.org/api/query?search_query=bad%c0%af",
        "https://export.arxiv.org/api/query?search_query=bad%e0%80%af",
        "https://export.arxiv.org/api/query?search_query=bad%0D%0A",
        "https://export.arxiv.org/api/query?search_query=bad%00",
        "https://export.arxiv.org/api/query?search_query=cat:cs.AI\n",
        f"https://export.arxiv.org/api/query?search_query=a&start={'9' * 5000}",
        f"https://export.arxiv.org/api/query?search_query=a&max_results={'9' * 5000}",
        "https://export.arxiv.org/api/query?search_query=a&max_results=51",
        "https://export.arxiv.org/api/query?search_query=a&sortBy=stars",
        "https://export.arxiv.org/api/query?search_query=a&sortOrder=sideways",
        "https://export.arxiv.org/api/query?id_list=2612.12345,2612.12345",
        "https://export.arxiv.org/api/query?id_list=2612.12345,,2612.12346",
        "https://export.arxiv.org/api/query?id_list=../../etc/passwd",
        "https://export.arxiv.org/api/query?id_list=2612.12345;drop",
        "https://export.arxiv.org/api/query?id_list=2612.12345v0",
        "https://export.arxiv.org/api/query?id_list=2612.12345%0a",
        f"https://export.arxiv.org/api/query?id_list={'2612.12345,' * 30}2612.99999",
    ],
)
def test_rejects_invalid_arxiv_urls_queries_and_hostile_id_lists(bad_url: str) -> None:
    """Hostile, malformed, duplicate, and invalid UTF-8 URLs fail closed."""
    with pytest.raises(CollectorValidationError):
        arxiv_module._parse_arxiv_query_url(bad_url)


# --- Parsing, safe XML, errors, redirects, and limits ---


def test_parses_arxiv_entries_preserves_versioned_url_and_never_fetches_pdfs(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Normalizes http->https preserving version suffix; never fetches pdf/abs."""
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requested.append(str(request.url))
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml; charset=utf-8"},
            content=SAMPLE_ARXIV_ATOM,
        )

    with (
        caplog.at_level(logging.WARNING, logger="fomo_labs.collectors.arxiv"),
        _mock_client(handler) as client,
    ):
        collector = ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        )
        items = collector.collect(_make_source())

    assert len(requested) == 1
    assert requested[0].startswith("https://export.arxiv.org/api/query?")
    assert len(items) == 2

    first, second = items
    assert first.title == "Scaling Local Reasoning Models"
    assert first.description == "Compact models trained with distilled traces."
    assert str(first.source_url) == "https://arxiv.org/abs/2612.12345v2"
    assert first.category == ContentCategory.RESEARCH
    assert first.content_type == ContentType.RESEARCH_PAPER
    assert first.published_at == datetime(2026, 12, 24, 11, 0, tzinfo=UTC)

    assert str(second.source_url) == "https://arxiv.org/abs/cs/0601001v1"
    assert second.published_at == datetime(2026, 12, 20, 6, 0, tzinfo=UTC)
    assert any("malformed arXiv published" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "unsafe_xml",
    [
        b"",
        b"<feed><entry><title>unclosed",
        b"<rss><channel></channel></rss>",
        (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE foo [<!ENTITY xxe SYSTEM "file:///etc/passwd">]>'
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry><title>&xxe;</title></entry></feed>"
        ),
        (
            b'<?xml version="1.0"?>'
            b'<!DOCTYPE lolz [<!ENTITY lol "lol">'
            b'<!ENTITY lol2 "&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;&lol;">]>'
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry><title>&lol2;</title></entry></feed>"
        ),
        (
            b'<?xml version="1.0"?>'
            b'<feed xmlns="http://www.w3.org/2005/Atom">'
            b"<entry>"
            b"<id>http://arxiv.org/api/errors#incorrect_id_format</id>"
            b"<title>Error</title>"
            b"<summary>secret raw upstream diagnostic text</summary>"
            b"</entry></feed>"
        ),
    ],
)
def test_rejects_unsafe_xml_and_arxiv_200_error_entries_without_leaking(
    unsafe_xml: bytes,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """DTD/XXE/billion laughs and HTTP 200 error entries raise safe ParseError."""
    with (
        caplog.at_level(logging.DEBUG, logger="fomo_labs.collectors.arxiv"),
        _mock_client(
            lambda _: httpx.Response(
                200,
                headers={"Content-Type": "application/atom+xml"},
                content=unsafe_xml,
            )
        ) as client,
    ):
        collector = ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorParseError) as exc_info:
            collector.collect(_make_source())

    assert "secret raw upstream diagnostic text" not in str(exc_info.value)
    assert "secret raw upstream diagnostic text" not in caplog.text


@pytest.mark.parametrize(
    "redirect_target",
    [
        "https://evil.example.com/api/query?search_query=cat:cs.AI&max_results=5",
        "http://export.arxiv.org/api/query?search_query=cat:cs.AI&max_results=5",
        "https://export.arxiv.org:8443/api/query?search_query=cat:cs.AI&max_results=5",
        "https://export.arxiv.org/api/other?search_query=cat:cs.AI&max_results=5",
        "https://export.arxiv.org/api/query?search_query=cat:cs.LG&max_results=5",
        "https://export.arxiv.org/api/query?search_query=cat:cs.AI&max_results=10",
    ],
)
def test_redirects_altering_origin_path_or_query_are_blocked(
    redirect_target: str,
) -> None:
    """Redirects leaving exact origin, path, or canonical query fail closed."""
    with _mock_client(
        lambda _: httpx.Response(302, headers={"Location": redirect_target})
    ) as client:
        collector = ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorValidationError):
            collector.collect(_make_source())


def test_http_errors_content_type_size_limits_and_ssrf() -> None:
    """Status codes, Content-Type, byte limits, and DNS-to-private-IP map safely."""
    for status in (403, 429, 500, 503):
        with _mock_client(lambda _, s=status: httpx.Response(s)) as client:
            collector = ArxivCollector(
                min_request_interval_seconds=0.0,
                throttle=_fast_throttle(),
                client=client,
                resolver=_make_resolver(),
            )
            with pytest.raises(CollectorFetchError):
                collector.collect(_make_source())

    with (
        _mock_client(
            lambda _: httpx.Response(
                200, headers={"Content-Type": "text/html"}, content=SAMPLE_ARXIV_ATOM
            )
        ) as client,
        pytest.raises(CollectorFetchError, match="Unsupported feed Content-Type"),
    ):
        ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        ).collect(_make_source())

    with (
        _mock_client(
            lambda _: httpx.Response(
                200,
                headers={
                    "Content-Type": "application/atom+xml",
                    "Content-Length": "999",
                },
                content=b"small",
            )
        ) as client,
        pytest.raises(CollectorFetchError, match="exceeds maximum size"),
    ):
        ArxivCollector(
            max_response_bytes=50,
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        ).collect(_make_source())

    with (
        _mock_client(lambda _: httpx.Response(200, content=SAMPLE_ARXIV_ATOM)) as c,
        pytest.raises(CollectorValidationError),
    ):
        ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=c,
            resolver=_make_resolver({"export.arxiv.org": [PUBLIC_IP, "127.0.0.1"]}),
        ).collect(_make_source())

    with (
        _mock_client(lambda _: (_ for _ in ()).throw(httpx.ReadTimeout("t"))) as c,
        pytest.raises(CollectorTimeoutError),
    ):
        ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=c,
            resolver=_make_resolver(),
        ).collect(_make_source())

    with (
        _mock_client(lambda _: (_ for _ in ()).throw(httpx.ConnectError("c"))) as c,
        pytest.raises(CollectorConnectionError),
    ):
        ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=c,
            resolver=_make_resolver(),
        ).collect(_make_source())


# --- Multi-source pipeline integration ---


def test_four_source_pipeline_corroborates_arxiv_versions() -> None:
    """arXiv v2, HN http://v1, and RSS unversioned corroborate into one cluster."""
    pub_ts = int((REF_TIME - timedelta(hours=1)).timestamp())

    rss_xml = b"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0"><channel><title>AI RSS</title>
      <item>
        <title>Paper review on local reasoning</title>
        <link>https://arxiv.org/abs/2612.12345</link>
        <pubDate>Thu, 24 Dec 2026 11:00:00 +0000</pubDate>
      </item>
    </channel></rss>"""

    def arxiv_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/atom+xml"},
            content=SAMPLE_ARXIV_ATOM,
        )

    def hn_handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/v0/topstories.json":
            return httpx.Response(
                200, headers={"Content-Type": "application/json"}, content=b"[1]"
            )
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={
                "id": 1,
                "type": "story",
                "title": "HN discussion of paper",
                "url": "http://arxiv.org/abs/2612.12345v1",
                "time": pub_ts,
            },
        )

    def rss_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, headers={"Content-Type": "application/rss+xml"}, content=rss_xml
        )

    def gh_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"Content-Type": "application/json"},
            json={"total_count": 0, "items": []},
        )

    with (
        _mock_client(arxiv_handler) as arxiv_c,
        _mock_client(hn_handler) as hn_c,
        _mock_client(rss_handler) as rss_c,
        _mock_client(gh_handler) as gh_c,
    ):
        report = run_discovery(
            [
                _make_source(name="arXiv"),
                Source(
                    name="Hacker News",
                    source_type=SourceType.HACKER_NEWS,
                    base_url="https://hacker-news.firebaseio.com/v0/topstories.json",
                ),
                Source(
                    name="AI RSS",
                    source_type=SourceType.RSS,
                    base_url="https://feeds.example.com/rss.xml",
                ),
                Source(
                    name="GitHub",
                    source_type=SourceType.GITHUB,
                    base_url="https://api.github.com/search/repositories?q=ai",
                ),
            ],
            collectors={
                SourceType.ARXIV: ArxivCollector(
                    min_request_interval_seconds=0.0,
                    throttle=_fast_throttle(),
                    client=arxiv_c,
                    resolver=_make_resolver(),
                ),
                SourceType.HACKER_NEWS: HackerNewsCollector(
                    client=hn_c, resolver=_make_resolver()
                ),
                SourceType.RSS: RSSCollector(client=rss_c, resolver=_make_resolver()),
                SourceType.GITHUB: GitHubCollector(
                    token=None, client=gh_c, resolver=_make_resolver()
                ),
            },
            reference_time=REF_TIME,
        )

    assert report.overall_status == "ok"
    paper_trend = next(
        t
        for t in report.report.trends
        if t.cluster.canonical_url == "https://arxiv.org/abs/2612.12345"
    )
    assert paper_trend.cluster.source_names == ("ai rss", "arxiv", "hacker news")
    assert paper_trend.cluster.original_urls == (
        "http://arxiv.org/abs/2612.12345v1",
        "https://arxiv.org/abs/2612.12345",
        "https://arxiv.org/abs/2612.12345v2",
    )
    assert paper_trend.signals[SignalName.CORROBORATION].score == 1.0


def test_arxiv_rejects_missing_content_type() -> None:
    """Official arXiv Atom API must return an explicit XML Content-Type."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=SAMPLE_ARXIV_ATOM)

    with _mock_client(handler) as client:
        collector = ArxivCollector(
            min_request_interval_seconds=0.0,
            throttle=_fast_throttle(),
            client=client,
            resolver=_make_resolver(),
        )
        with pytest.raises(CollectorFetchError, match="Unsupported feed Content-Type"):
            collector.collect(_make_source())


def test_arxiv_throttle_aborts_on_deadline_wait_and_cooldown() -> None:
    """Throttle wait and cooldown respect active deadline and clean up tickets."""
    from fomo_labs.collectors.base import CollectorDeadlineExceededError
    from fomo_labs.collectors.http import discovery_deadline

    # 1. Cooldown exceeding remaining deadline aborts without calling sleep().
    fake = _FakeClock(start=0.0)
    throttle = RequestThrottle(clock=fake.clock, sleep=fake.sleep)
    with throttle.acquire(3.0):
        fake.now = 0.0
    fake.now = 0.5  # cooldown remaining = 2.5s

    with (
        discovery_deadline(1.0, clock=fake.clock),
        pytest.raises(CollectorDeadlineExceededError),
        throttle.acquire(3.0),
    ):
        raise AssertionError("Should not acquire when cooldown exceeds deadline")
    assert fake.sleeps == []
    assert throttle._in_flight is False
    assert throttle._last_completed_at == pytest.approx(0.0)
    with throttle._condition:
        assert len(throttle._active_waiters) == 0

    # 2. Waiter blocked behind an active holder aborts cleanly when deadline expires.
    real_throttle = RequestThrottle(clock=time.monotonic, sleep=time.sleep)
    a_entered = threading.Event()
    release_a = threading.Event()
    b_error: list[BaseException] = []

    def holder() -> None:
        with real_throttle.acquire(0.0):
            a_entered.set()
            assert release_a.wait(timeout=2.0)

    def waiter() -> None:
        try:
            with (
                discovery_deadline(0.08, clock=time.monotonic),
                real_throttle.acquire(0.0),
            ):
                raise AssertionError("Waiter must time out before A releases")
        except BaseException as exc:
            b_error.append(exc)

    t_a = threading.Thread(target=holder)
    t_b = threading.Thread(target=waiter)
    t_a.start()
    assert a_entered.wait(timeout=2.0)
    t_b.start()
    t_b.join(timeout=2.0)
    assert not t_b.is_alive()
    assert len(b_error) == 1
    assert isinstance(b_error[0], CollectorDeadlineExceededError)
    release_a.set()
    t_a.join(timeout=2.0)
    assert real_throttle._in_flight is False
    with real_throttle._condition:
        assert len(real_throttle._active_waiters) == 0
