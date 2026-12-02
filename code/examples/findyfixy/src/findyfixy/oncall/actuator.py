"""`python -m findyfixy.oncall.actuator`: FindyFixy's actuator, the harness's service with FindyFixy's rules.

    agent ──► :8400 actuator ──► FindyFixy's rules (rules.py, reading simprod's edge now)
                            ──► OpenBao signs, the pass naming the caller
                            ──► apply_action (env.py): POST to the edge with the pass

It runs as its own container (FindyFixy's compose file), which holds the sign
pass and the actuator's tokens; the agent holds only its own token. The
harness does the checking, signing and keeping of undos
(wyld3rness/loop/actuator.py); this module only supplies the app's parts.
"""

from __future__ import annotations

import argparse
from functools import partial
from pathlib import Path
import sys

from findyfixy.oncall.env import apply_action
from findyfixy.oncall.rules import rules
from wyld3rness.loop.actuator import Actuator, serve
from wyld3rness.loop.credential import TransitSigner
from wyld3rness.loop.policy import Policy
from wyld3rness.vault import Folder


def main(argv: list[str] | None = None) -> int:
    """Serve until stopped."""
    p = argparse.ArgumentParser(prog="findyfixy-actuator", description=__doc__.splitlines()[0])
    p.add_argument("--edge", default="http://edge:8000", help="simprod's edge, on the agents network")
    p.add_argument("--vault", default="http://openbao:8200", help="OpenBao, on the vault's network")
    p.add_argument("--secrets", type=Path, default=Path("/run/bao"), help="the vault folder's actuator/ and callers/")
    p.add_argument("--callers", nargs="+", required=True, help="the agents that may ask (the compose file names them)")
    p.add_argument("--port", type=int, default=8400)
    args = p.parse_args(argv)
    folder = Folder(args.secrets)

    def signer_for(caller: str) -> TransitSigner:
        # The pass is read at every action, so a pass renewed by `make up` needs no restart.
        return TransitSigner(args.vault, folder.sign.read_text().strip(), caller=caller)

    actuator = Actuator(
        rules_for=lambda alert_unix: Policy(rules(args.edge, alert_unix=alert_unix)),
        apply=partial(apply_action, args.edge),
        signer_for=signer_for,
    )
    server = serve(actuator, {c: folder.caller(c) for c in args.callers}, folder.operator, port=args.port)
    print(f"actuator: serving on :{args.port} for {', '.join(args.callers)}", flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
