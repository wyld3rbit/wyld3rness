"""Run the tiny agent on one alert: `python -m tinyagent --alert A.json --log L.sqlite --outbox O.jsonl`.

It prints every event of the incident when it ends. Run it again with the
same log and it resumes: finished steps are not run again.

Two hooks exist for the crash test only (tests/test_tinyagent.py), read from
the environment so the agent's code path is the real one:
    TINYAGENT_KILL_AFTER=k    the process kills itself (SIGKILL) right after its k-th new event
    TINYAGENT_KILL_IN_NOTE=1  it kills itself inside post_note, after the note is written
    TINYAGENT_REPLY=<json>    a fixed model reply instead of a model server
"""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import json
import os
from pathlib import Path
import signal
import sys
from typing import Any

from tinyagent import agent
from wyld3rness.record import Journal, SQLiteStore


def ollama_ask(model: str, prompt: str) -> str:
    """One call to a local Ollama, the reply constrained to the finding's JSON Schema, at temperature 0."""
    import ollama  # a harness dependency, imported only when a model is really called

    reply = ollama.chat(
        model=model,
        messages=[{"role": "user", "content": prompt}],
        format=agent.Finding.model_json_schema(),
        options={"temperature": 0},
    )
    return str(reply.message.content)


def _die() -> None:
    os.kill(os.getpid(), signal.SIGKILL)


def main(argv: Sequence[str] | None = None) -> int:
    """Handle the alert, print the incident's events, return 0."""
    parser = argparse.ArgumentParser(prog="tinyagent")
    parser.add_argument("--alert", type=Path, required=True)
    parser.add_argument("--log", type=Path, required=True, help="the SQLite event log")
    parser.add_argument("--outbox", type=Path, required=True, help="where notes are written, one JSON line each")
    parser.add_argument("--model", default="qwen3:4b-instruct")
    args = parser.parse_args(argv)

    alert: dict[str, Any] = json.loads(args.alert.read_text(encoding="utf-8"))
    fixed = os.environ.get("TINYAGENT_REPLY")
    ask = (lambda model, prompt: fixed) if fixed else ollama_ask
    kill_after = int(os.environ.get("TINYAGENT_KILL_AFTER", "0"))
    written = 0

    def on_event(event: object) -> None:
        nonlocal written
        written += 1
        if written == kill_after:
            _die()

    if os.environ.get("TINYAGENT_KILL_IN_NOTE"):
        real = agent.post_note

        def post_then_die(outbox: Path, key: str, finding: dict[str, Any]) -> dict[str, Any]:
            real(outbox, key, finding)
            _die()
            raise AssertionError("unreachable")

        agent.post_note = post_then_die

    with SQLiteStore(args.log) as store, Journal(store, alert["id"], on_event=on_event) as journal:
        agent.handle(journal, alert, ask, args.model, args.outbox)
        for event in journal.events:
            print(event.model_dump_json())
    return 0


if __name__ == "__main__":
    sys.exit(main())
