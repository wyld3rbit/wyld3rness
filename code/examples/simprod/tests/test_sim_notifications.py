"""Tests for simprod/notifications.py: one notification per request, and the sealed slowdown fault."""

from simprod.notifications import Notifications, build
from simprod.service import Metrics, Request


def test_a_slowdown_delays_every_notification_until_it_ends() -> None:
    now, slept = [0.0], []
    n = Notifications(0.005, Metrics(), sleep=slept.append, clock=lambda: now[0])
    note = Request({"key": "acct-0001", "id": "p1"}, {})
    n.notify(note)
    n.set_fault(Request({"kind": "slowdown", "extra_ms": 3000, "seconds": 60}, {}))
    n.notify(note)
    now[0] = 61.0
    n.notify(note)
    assert slept == [0.005, 3.005, 0.005]


def test_clearing_ends_the_slowdown_and_bad_input_is_refused() -> None:
    n = Notifications(0.0, Metrics(), sleep=lambda s: None, clock=lambda: 0.0)
    n.set_fault(Request({"kind": "slowdown", "extra_ms": 100, "seconds": 60}, {}))
    assert n.fault_state()["active"]
    n.clear_fault(Request({}, {}))
    assert not n.fault_state()["active"]
    assert n.set_fault(Request({"kind": "slowdown", "extra_ms": -1, "seconds": 60}, {})).status == 400


def test_the_fault_port_is_a_separate_service_with_no_actions() -> None:
    public, admin = build(Notifications(0.0, Metrics()), exit=lambda code: None)
    assert ("POST", "/fault") in admin.routes and ("POST", "/fault") not in public.routes


def test_a_restart_keeps_the_slowdown_until_its_end(tmp_path) -> None:
    from simprod.service import StateFile

    state, wall = StateFile(tmp_path / "state.json"), [1000.0]
    n = Notifications(0.0, Metrics(), clock=lambda: 0.0, state=state, wall=lambda: wall[0])
    n.set_fault(Request({"kind": "slowdown", "extra_ms": 4000, "seconds": 60}, {}))
    wall[0] = 1030.0
    again = Notifications(0.0, Metrics(), clock=lambda: 5.0, state=state, wall=lambda: wall[0])
    assert again.delay_s() == 4.0
    wall[0] = 1061.0
    later = Notifications(0.0, Metrics(), clock=lambda: 9.0, state=state, wall=lambda: wall[0])
    assert later.delay_s() == 0.0
