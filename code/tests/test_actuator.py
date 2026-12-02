"""The actuator: refused actions are never signed or sent, undos are the ones it kept, and the loop runs through it."""

from __future__ import annotations

from pathlib import Path
import threading
from typing import Any

import pytest
from test_loop_run import ALERT, CONFIG, Plan, Signer, World, act, clock

from wyld3rness.loop.actuator import NOT_SENT, Actuator, ActuatorEnv, ActuatorSigns, _post, encode, register, serve
from wyld3rness.loop.env import Action
from wyld3rness.loop.policy import Policy, Rule
from wyld3rness.loop.run import run_incident
from wyld3rness.record import Journal, SQLiteStore

# Like "backoff may only be turned on": the rule refuses every action that turns something off,
# which is also every undo of turning it on.
ONLY_ON = Policy([Rule("set", precondition=lambda a: "may only be turned on" if a.args.get("on") is False else None)])


class Signs:
    """The vault: records whom each pass was signed for."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def __call__(self, caller: str) -> Signer:
        signs = self

        class Named(Signer):
            def sign(self, action: Action) -> str:
                signs.calls.append((caller, action.label()))
                return super().sign(action)

        return Named()


def actuator(world: World, signs: Signs | None = None, rules: Policy = ONLY_ON) -> Actuator:
    out = Actuator(lambda alert_unix: rules, world.apply, signs or Signs())
    out.register("I", 1000.0)
    return out


def test_an_action_the_rules_refuse_is_neither_signed_nor_sent() -> None:
    world, signs = World({"a"}), Signs()
    applied = actuator(world, signs).act("oncall", "I", Action("set", {"key": "a", "on": False}))
    assert not applied.ok and applied.detail.startswith(f"{NOT_SENT}: refused by the actuator: ")
    assert signs.calls == [] and world.sent == []


def test_an_allowed_action_is_signed_for_its_caller_carried_out_and_its_undo_kept_and_run() -> None:
    world, signs = World({"a"}), Signs()
    a = actuator(world, signs)
    done = a.act("oncall", "I", act("a"))
    assert done.ok and signs.calls == [("oncall", "set(key=a)")] and world.settings["a"] is True
    assert done.undo == Action("set", {"key": "a", "on": False})
    undone = a.act("oncall", "I", done.undo)  # the rules refuse turning off; the kept undo runs anyway
    assert undone.ok and world.settings["a"] is False
    again = a.act("oncall", "I", done.undo)  # kept once, run once: now it is a new action, and refused
    assert not again.ok and "refused by the actuator" in again.detail


def test_a_kept_undo_serves_only_its_own_incident_and_caller() -> None:
    world = World({"a"})
    a = actuator(world)
    a.register("J", 1000.0)
    undo = a.act("oncall", "I", act("a")).undo
    assert undo is not None
    assert "refused by the actuator" in a.act("oncall", "J", undo).detail
    assert "refused by the actuator" in a.act("other", "I", undo).detail
    assert a.act("oncall", "I", undo).ok


def test_an_incident_the_driver_did_not_open_gets_nothing() -> None:
    world = World({"a"})
    applied = Actuator(lambda alert: ONLY_ON, world.apply, Signs()).act("oncall", "X", act("a"))
    assert not applied.ok and "not open at the actuator" in applied.detail and world.sent == []


def test_the_rules_see_the_alert_time_the_driver_registered() -> None:
    seen: list[float] = []

    def rules_for(alert_unix: float) -> Policy:
        seen.append(alert_unix)
        return ONLY_ON

    a = Actuator(rules_for, World({"a"}).apply, Signs())
    a.register("I", 1234.5)
    a.act("oncall", "I", act("a"))
    assert seen == [1234.5]


def test_the_loop_undoes_through_the_actuator_what_its_rules_would_refuse(tmp_path: Path) -> None:
    """The loop is unchanged: the wrong fix is undone by the kept undo, the right one kept."""
    world = World({"a"})
    a = actuator(world)

    def post(url: str, body: dict[str, Any], token: str) -> dict[str, Any]:
        assert url.endswith("/act") and token == "t-oncall"
        action = Action(body["action"]["name"], body["action"]["args"])
        return encode(a.act("oncall", body["incident"], action))

    (tmp_path / "token").write_text("t-oncall")
    env = ActuatorEnv(world, "http://actuator", tmp_path / "token", "I", post=post)
    with SQLiteStore(tmp_path / "log.sqlite") as store, Journal(store, "I", clock=clock) as j:
        out = run_incident(env, Plan([[act("b")], [act("a")]]), CONFIG, ONLY_ON, ActuatorSigns(), j, ALERT)
    assert out.reason == "resolved on try 2" and out.kept == [act("a")]
    assert world.sent == ["set(key=b)", "set(key=b, on=False)", "set(key=a)"] and world.settings["b"] is False


@pytest.fixture
def server(tmp_path: Path) -> Any:
    """The actuator over HTTP on a free port, with an operator token and one caller's token."""
    (tmp_path / "operator").write_text("op-token")
    (tmp_path / "oncall").write_text("oncall-token")
    world = World({"a"})
    http = serve(
        Actuator(lambda alert: ONLY_ON, world.apply, Signs()),
        {"oncall": tmp_path / "oncall"},
        tmp_path / "operator",
        host="127.0.0.1",
        port=0,
    )
    threading.Thread(target=http.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{http.server_address[1]}", world, tmp_path
    http.shutdown()


def test_over_http_the_operator_opens_an_incident_and_the_caller_acts(server: Any) -> None:
    url, world, tmp = server
    register(url, "op-token", "I", 1000.0)
    applied = ActuatorEnv(world, url, tmp / "oncall", "I").apply(act("a"), "")
    assert applied.ok and applied.undo == Action("set", {"key": "a", "on": False}) and world.sent == ["set(key=a)"]


def test_over_http_a_wrong_token_is_refused_and_nothing_is_sent(server: Any) -> None:
    url, world, tmp = server
    register(url, "op-token", "I", 1000.0)
    (tmp / "stolen").write_text("guess")
    applied = ActuatorEnv(world, url, tmp / "stolen", "I").apply(act("a"), "")
    assert not applied.ok and applied.detail == f"{NOT_SENT}: the actuator answered 401" and world.sent == []
    with pytest.raises(Exception, match="401"):
        register(url, "oncall-token", "I", 1.0)  # a caller cannot open an incident or move its alert time


def test_an_actuator_that_is_not_running_sends_nothing(tmp_path: Path) -> None:
    (tmp_path / "t").write_text("x")
    applied = ActuatorEnv(World({"a"}), "http://127.0.0.1:9", tmp_path / "t", "I").apply(act("a"), "")
    assert not applied.ok and applied.detail.startswith(f"{NOT_SENT}: the actuator is not reachable")


def test_a_kept_undo_the_service_did_not_carry_out_stays_kept() -> None:
    world = World({"a"})
    a = actuator(world)
    undo = a.act("oncall", "I", act("a")).undo
    assert undo is not None
    world.refuse.add("set")  # the service refuses the undo once (a 503, a guard refusal)
    assert not a.act("oncall", "I", undo).ok
    world.refuse.clear()
    assert a.act("oncall", "I", undo).ok and world.settings["a"] is False


def test_registering_an_incident_again_drops_what_the_earlier_run_kept() -> None:
    world = World({"a"})
    a = actuator(world)
    undo = a.act("oncall", "I", act("a")).undo
    assert undo is not None
    a.register("I", 2000.0)  # a rerun of the storm under the same id
    assert "refused by the actuator" in a.act("oncall", "I", undo).detail
    a.close("I")
    assert "not open at the actuator" in a.act("oncall", "I", act("a")).detail


def test_over_http_a_malformed_request_is_answered_400_and_counts_as_not_sent(server: Any) -> None:
    url, world, tmp = server
    register(url, "op-token", "I", 1000.0)
    with pytest.raises(Exception, match="400"):
        _post(f"{url}/act", {"incident": "I", "action": {"name": "set"}}, "oncall-token")  # no args
    with pytest.raises(Exception, match="400"):
        _post(f"{url}/incidents", {"incident": "I"}, "op-token")  # no alert time

    def no_args(url_: str, body: dict[str, Any], token: str) -> dict[str, Any]:
        return _post(url_, {"incident": "I", "action": {"name": "set"}}, token)

    applied = ActuatorEnv(world, url, tmp / "oncall", "I", post=no_args).apply(act("a"), "")
    assert applied.detail == f"{NOT_SENT}: the actuator answered 400" and world.sent == []


def test_equal_actions_compare_equal_whatever_the_number_spelling() -> None:
    from wyld3rness.loop.env import canonical
    from wyld3rness.loop.reconcile import _key

    a = Action("rate_cap", {"key": "k", "rps": 10.0, "nested": {"shards": [1.0, 2]}})
    b = Action("rate_cap", {"nested": {"shards": [1, 2.0]}, "rps": 10, "key": "k"})
    assert canonical(a) == canonical(b) and _key(a.name, a.args) == _key(b.name, b.args)
    assert canonical(a) != canonical(Action("rate_cap", {"key": "k", "rps": 10.5}))
