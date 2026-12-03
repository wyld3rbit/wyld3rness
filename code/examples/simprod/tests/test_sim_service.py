"""Tests for simprod/service.py: dispatch, metrics text, the generated spec, the restart action."""

import json

import pytest

from simprod.service import BUCKETS_MS, Metrics, Request, Response, Route, Service, env_flag, restart_route


def echo(req: Request) -> Response:
    return Response(200, {"got": req.body, "actor": req.actor})


def svc(**kw) -> Service:
    return Service("demo", [Route("POST", "/echo", echo, "Echo", body={"type": "object"})], **kw)


def test_dispatch_routes_parses_and_counts() -> None:
    s = svc()
    resp = s.dispatch("POST", "/echo?x=1", b'{"a": 1}', {"X-Actor": "tester"})
    assert resp.status == 200 and resp.body == {"got": {"a": 1}, "actor": "tester"}
    assert s.metrics.value("http_requests_total", {"route": "/echo", "status": "200"}) == 1


def test_bad_json_is_400_and_an_unknown_path_is_404() -> None:
    s = svc()
    assert s.dispatch("POST", "/echo", b"{not json", {}).status == 400
    assert s.dispatch("POST", "/echo", b"[1]", {}).status == 400
    assert s.dispatch("GET", "/nowhere", b"", {}).status == 404
    assert s.metrics.value("http_requests_total", {"route": "other", "status": "404"}) == 1


def test_a_handler_bug_is_a_500_not_a_dead_thread(capsys) -> None:
    def boom(req: Request) -> Response:
        raise RuntimeError("bug")

    s = Service("demo", [Route("POST", "/boom", boom, "Boom")])
    assert s.dispatch("POST", "/boom", b"", {}).status == 500
    assert "handler_error" in capsys.readouterr().out


def test_an_action_is_logged_as_json_with_its_actor(capsys) -> None:
    s = Service("demo", [Route("POST", "/actions/x", echo, "X", action=True)])
    s.dispatch("POST", "/actions/x", b'{"v": 2}', {"X-Actor": "agent-7"})
    line = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert line["event"] == "action" and line["actor"] == "agent-7" and line["params"] == {"v": 2}


def test_metrics_render_in_the_prometheus_text_format() -> None:
    m = Metrics()
    m.counter("c_total", "a counter")
    m.histogram("h_ms", "a histogram")
    m.gauge("g", "a gauge", lambda: {(("shard", "0"),): 3.0})
    m.inc("c_total", {"outcome": "ok"}, 2)
    m.observe("h_ms", 7.0)
    text = m.render()
    assert "# TYPE c_total counter" in text and 'c_total{outcome="ok"} 2' in text
    assert 'h_ms_bucket{le="5"} 0' in text and 'h_ms_bucket{le="10"} 1' in text  # cumulative
    assert 'h_ms_bucket{le="+Inf"} 1' in text and "h_ms_count 1" in text and "h_ms_sum 7" in text
    assert 'g{shard="0"} 3' in text
    assert len([ln for ln in text.splitlines() if ln.startswith("h_ms_bucket")]) == len(BUCKETS_MS) + 1


def test_the_spec_is_generated_from_the_routes() -> None:
    spec = svc(public_url="http://x/demo").openapi()
    assert spec["openapi"] == "3.1.0" and spec["servers"] == [{"url": "http://x/demo"}]
    assert set(spec["paths"]) == {"/healthz", "/metrics", "/openapi.json", "/echo"}
    assert "requestBody" in spec["paths"]["/echo"]["post"]


def test_restart_answers_then_exits_the_process() -> None:
    exited: list[int] = []
    route = restart_route("demo", exit=exited.append, delay_s=0.0)
    resp = route.handler(Request({}, {}))
    import time

    time.sleep(0.05)
    assert resp.status == 202 and exited == [0] and route.action


def test_label_values_are_escaped() -> None:
    m = Metrics()
    m.counter("c_total", "a counter")
    m.inc("c_total", {"key": 'a"b\\c\nd'})
    assert 'c_total{key="a\\"b\\\\c\\nd"} 1' in m.render()


def test_nan_and_infinity_are_not_json() -> None:
    s = svc()
    assert s.dispatch("POST", "/echo", b'{"a": NaN}', {}).status == 400
    assert s.dispatch("POST", "/echo", b'{"a": Infinity}', {}).status == 400


def test_numbers_counts_and_keys() -> None:
    from simprod.service import count, is_key, number

    assert number(True) is None and number(float("inf")) is None and number(2) == 2.0
    assert count(True) is None and count(3) == 3 and count(3.0) is None
    assert is_key("acct-0001") and not is_key('a"b') and not is_key("") and not is_key("x" * 65)


def test_a_switch_is_0_or_1_and_nothing_else(monkeypatch) -> None:
    monkeypatch.delenv("SIM_FLAG", raising=False)
    assert env_flag("SIM_FLAG") is False and env_flag("SIM_FLAG", default=True) is True
    monkeypatch.setenv("SIM_FLAG", "1")
    assert env_flag("SIM_FLAG") is True
    for bad in ("true", "yes", "", "2"):
        monkeypatch.setenv("SIM_FLAG", bad)
        with pytest.raises(ValueError):
            env_flag("SIM_FLAG")


def test_counter_values_print_exactly_past_a_million() -> None:
    """With {:g}, 1000001 printed as 1e+06 and a scraper's per-second deltas read 0."""
    m = Metrics()
    m.counter("big_total", "A big counter")
    m.inc("big_total", by=1_000_001)
    assert "big_total 1000001\n" in m.render()
    m.inc("big_total", by=0.5)
    assert "big_total 1000001.5\n" in m.render()


def test_a_caller_that_hangs_up_is_counted_not_raised() -> None:
    import socket
    import struct
    import threading
    import time

    from simprod.service import start

    gone = threading.Event()

    def slow(req: Request) -> Response:
        gone.wait(5)  # answer only after the caller has reset its connection
        time.sleep(0.1)
        return Response(200, {"x": "y" * 100_000})  # larger than one send, so the write meets the reset

    s = Service("demo", [Route("GET", "/slow", slow, "Slow")])
    server = start(s, 0, "127.0.0.1")
    try:
        c = socket.create_connection(("127.0.0.1", server.server_address[1]))
        c.sendall(b"GET /slow HTTP/1.1\r\nHost: x\r\n\r\n")
        time.sleep(0.1)
        c.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))  # close with a reset
        c.close()
        gone.set()
        deadline = time.monotonic() + 5
        while s.metrics.value("http_client_gone_total") < 1 and time.monotonic() < deadline:
            time.sleep(0.05)
        assert s.metrics.value("http_client_gone_total") == 1
    finally:
        server.shutdown()


def test_the_server_turns_nagle_off_so_reused_connections_do_not_stall() -> None:
    # A timing test cannot stand in for this: loopback on a developer machine does not delay
    # acknowledgments the way the container network does, where every call took about 41 ms.
    from simprod.service import _handler_for

    assert _handler_for(Service("demo", [])).disable_nagle_algorithm is True
