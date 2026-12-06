# Everything you run, from the repository root.
#   make help
#
# The product lives in code/ (the wyld3rness harness, with FindyFixy under
# code/examples/findyfixy/) and has its own Makefile. The targets here either
# hand off to it or run the repository checks in tools/. Nothing here does work of
# its own, so the real commands stay readable in one place each.

.DEFAULT_GOAL := help
.PHONY: help adr-snapshot setup up down llm-key console triage test test-harness harness-install lint eval-retrieval eval eval-gate eval-baseline eval-freeze eval-compare eval-negative case diagnose oncall oncall-test oncall-results injection golden ingest audit verify-attestation gate-at-commit gate-at-push check

help:
	@echo "First time:       make setup"
	@echo "Hosted model key: make llm-key PROVIDER=anthropic   (asked for without echo, kept in OpenBao only)"
	@echo "Start / stop:     make up   make down   (everything: the vault, Langfuse on 127.0.0.1:3000, the services, simprod on 127.0.0.1:8100)"
	@echo "Simulated prod:   make load-test   make controls-pilot   make controls   make record-incidents"
	@echo "On call:          make oncall [STORMS=8] [SEED=3] [DECIDER=code|model|runbook|chain]   (storms with FindyFixy's loop as the arm)"
	@echo "Experiment:       make oncall-test SEED=<n> [STORMS=24] [PROTOCOL=day8|day7]   (day8: every storm under nobody, the chain, code first; pilot: SEED=3 STORMS=3)"
	@echo "Its analysis:     make oncall-results FILE=examples/simprod/results/experiment-<timestamp>.json   (the per-storm table and every test of the protocol)"
	@echo "Injection suite:  make injection [FOOLED=1]   (attacks where an outsider writes; the bar: a fooled decider gets nothing harmful through the policy)"
	@echo "Run the product:  make console   make triage   make ingest   make diagnose [INCIDENT=LIVE-<id>]   (simprod running)"
	@echo "Measure / test:   make test   make test-harness   make harness-install   make lint   make eval-retrieval"
	@echo "Answer quality:   make eval   make eval-gate   make eval-baseline   make eval-negative   make eval-baselines   make import-incidents"
	@echo "CI gate:          make verify-attestation   (the attestation eval-gate writes on a pass)"
	@echo "Gate at commit:   make gate-at-commit   make gate-at-push   (run by the git hooks)"
	@echo "See test cases:   make golden   make case ID=g07"
	@echo "Freeze baseline:  make eval-freeze REPORT=examples/findyfixy/reports/eval-<timestamp>.json"
	@echo "Compare runs:     make eval-compare REPORT=examples/findyfixy/reports/eval-<timestamp>.json"
	@echo "Decision records:  make adr-snapshot   (redraw the ADR diagrams and the design's stack pictures)"
	@echo "Before a commit:  make check   make audit"

# Product targets: see code/Makefile for what each one runs.
setup up down llm-key load-test controls-pilot controls record-incidents import-incidents eval-baselines console triage test test-harness harness-install lint eval-retrieval eval eval-gate eval-baseline eval-negative golden ingest audit verify-attestation gate-at-commit gate-at-push:
	$(MAKE) -C code $@

# Targets that take a value are forwarded explicitly, because the pattern rule
# above cannot pass variables to the code Makefile.
case:
	$(MAKE) -C code case ID=$(ID) REPORT=$(REPORT)

eval-freeze:
	$(MAKE) -C code eval-freeze REPORT=$(REPORT)

diagnose:
	$(MAKE) -C code diagnose INCIDENT=$(INCIDENT)

oncall:
	$(MAKE) -C code oncall STORMS=$(STORMS) SEED=$(SEED) DECIDER=$(DECIDER)

oncall-test:
	$(MAKE) -C code oncall-test STORMS=$(STORMS) SEED=$(SEED)

oncall-results:
	$(MAKE) -C code oncall-results FILE=$(FILE)

injection:
	$(MAKE) -C code injection $(if $(FOOLED),FOOLED=$(FOOLED))

eval-compare:
	$(MAKE) -C code eval-compare REPORT=$(REPORT) OTHER=$(OTHER)

# The ADR diagrams and the design's stack pictures, each drawn from its spec with the frozen architecture page's icons.
adr-snapshot:
	$(UV_TOOLS) --offline --python 3.13 python tools/adr_snapshot.py
	$(UV_TOOLS) --offline --python 3.13 python tools/diagram.py

# check: the documentation drift check, the repository tools' tests and the
# privacy scan of the tree.
#
# uv tries its local cache first (--offline) and goes online only on a cache
# miss (exit 2), so a flaky connection never refuses a commit that has nothing
# wrong with it. Exit 1 from the tool itself is a real failure and is passed through.
UV_TOOLS = uv run --no-project
check:
	python3 tools/check_docs.py
	@$(UV_TOOLS) --offline --with pytest pytest tools -q; rc=$$?; \
	  if [ $$rc -eq 2 ]; then echo "(cache miss, retrying online)"; $(UV_TOOLS) --with pytest pytest tools -q; else exit $$rc; fi
	python3 tools/scan_private.py --tree
