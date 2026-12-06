# Project tasks. Run from code/, the workspace root: the wyld3rness harness
# (src/, tests/, infra/) and the example app it is tested on (examples/findyfixy/).
#
# audit: the two checks the supply-chain rules require after any change to
# uv.lock and before any commit that touches dependencies.
#   1. Known vulnerabilities in the locked set, without installing anything.
#   2. Startup hooks: a .pth file runs code every time Python starts, which is
#      how a hijacked package can persist. Only the known shims are allowed,
#      and this workspace's own editable installs (wyld3rness.pth,
#      findyfixy.pth and simprod.pth), each a single line naming its src/ folder.
# On any finding, stop and read it. Do not upgrade or remove to make it pass.

.PHONY: audit hooks scan up down llm-key setup ingest console triage test test-harness lint eval-retrieval eval eval-gate eval-baseline eval-freeze eval-compare eval-negative case golden verify-attestation load-test controls-pilot controls record-incidents import-incidents eval-baselines harness-install diagnose oncall oncall-test oncall-results injection

# Memory for the Colima VM, in GB: 8, because `make up` starts Langfuse and simprod with the rest.
# Changing it needs the VM to restart, so run `make down` first; `make up` stops and says so when
# the running VM has less.
COLIMA_MEMORY ?= 8

# The example app's folder, its database services and its settings file.
APP_DIR := examples/findyfixy
APP_COMPOSE := $(APP_DIR)/docker-compose.yml
# The one vault, started first by `make up` (docs/infra.md).
VAULT_COMPOSE := infra/openbao/docker-compose.yml
VAULT = $(RUN) wyld3rness-vault --dir infra/openbao/.bao
# Langfuse, the trace backend (docs/infra.md).
LANGFUSE := infra/langfuse/docker-compose.yml
# The simulated production (docs/simprod.md).
SIM_COMPOSE := examples/simprod/docker-compose.yml
# Prometheus, Loki, Alloy and Grafana over simprod (docs/infra.md).
OBS_COMPOSE := infra/observability/docker-compose.yml
APP_ENV := $(APP_DIR)/.env
# Every workspace member installed: the harness and the example app.
RUN := uv run --all-packages

# up: everything, in one command, each step waiting until its services are healthy:
#   1. the container runtime if it is off, and a stop with what to do if it runs with less
#      memory than COLIMA_MEMORY
#   2. the vault (infra/openbao/), unsealed and given its signing key, its key store with an
#      empty slot per hosted provider, fresh passes, and the actuator's tokens made once (the
#      operator's, the oncall agent's), all written to the git-ignored infra/openbao/.bao/ and
#      never printed
#   3. Langfuse, with its secrets written once (infra/langfuse/.env, 0600)
#   4. FindyFixy's services (database, Adminer, model gateway, its key writer, actuator), with any missing
#      model-gateway key made first (examples/findyfixy/.gateway/, git-ignored), and the
#      on-call agent's image built (the driver starts one container per incident); both
#      images' requirements exported from uv.lock with hashes
#   5. simprod, the simulated production, rebuilt where its code changed; its services
#      verify actions with the vault. Inspect it on 127.0.0.1:8100 (docs/simprod.md)
#   6. the observability stack over simprod: Grafana on 127.0.0.1:3001, read only, no login
#   7. the price table registered with Langfuse, so it prices every model call the gateway
#      traces; after the services, so a missing price stops nothing else
#   8. the cost dashboard made from examples/findyfixy/config/dashboard.json, last; 7 and 8
#      are skipped when tracing is off
# Safe to run twice: keys and secrets that exist are kept, passes are renewed, unchanged
# prices and containers are left alone, and the dashboard keeps its link while its tiles
# are rebuilt from the file. `--remove-orphans` stops containers of a project
# that its compose file no longer names, so a removed service never keeps running.
up:
	@colima status >/dev/null 2>&1 || colima start --memory $(COLIMA_MEMORY)
	@have=$$(colima status --json | python3 -c "import json, sys; print(json.load(sys.stdin)['memory'] // 2**30)"); \
	  test "$$have" -ge $(COLIMA_MEMORY) || { echo "Colima runs with $$have GB and everything needs $(COLIMA_MEMORY): run make down, then make up"; exit 2; }
	$(VAULT) init --callers oncall
	docker compose -f $(VAULT_COMPOSE) up -d --build --wait --remove-orphans
	$(VAULT) setup --callers oncall --providers anthropic openai
	@test -f infra/langfuse/.env || $(RUN) python infra/langfuse/new_env.py
	docker compose -f $(LANGFUSE) --env-file infra/langfuse/.env up -d --wait --remove-orphans
	$(RUN) findyfixy-gateway-keys
	uv export --frozen --package wyld3rness --no-dev --no-emit-workspace --format requirements-txt -o $(APP_DIR)/.actuator-requirements.txt > /dev/null
	uv export --frozen --package findyfixy --no-dev --no-emit-workspace --format requirements-txt -o $(APP_DIR)/.agent-requirements.txt > /dev/null
	docker compose -f $(APP_COMPOSE) up -d --build --wait --remove-orphans
	@# The key writer holds its vault pass in memory: renewed by the set-up above, it needs a fresh start.
	docker compose -f $(APP_COMPOSE) up -d --force-recreate --no-deps --wait llm-keys
	docker compose -f $(APP_COMPOSE) --profile agent build agent
	docker compose -f $(SIM_COMPOSE) up -d --build --wait --renew-anon-volumes --remove-orphans
	@# Grafana reads its dashboards and data sources only when it starts: a fingerprint of those
	@# files in its settings makes compose start it fresh whenever one of them changed.
	GRAFANA_FILES=$$(find infra/observability/grafana -type f | sort | xargs cat | shasum | cut -c1-12) \
	  docker compose -f $(OBS_COMPOSE) up -d --wait --remove-orphans
	$(RUN) findyfixy-prices
	$(RUN) findyfixy-dashboard
	@echo "Up. Langfuse: http://127.0.0.1:3000 (login: infra/langfuse/.env). simprod: http://127.0.0.1:8100. Grafana: http://127.0.0.1:3001"

# down: stop the observability stack, simprod, FindyFixy's services, Langfuse and the vault, then the VM, and check that
# the VM really stopped. Colima has no idle timeout and closing the terminal does not stop it,
# so it keeps its RAM until told otherwise. Data survives: it lives in named volumes (`pgdata`,
# `baodata`, Langfuse's, the observability stack's), which only `docker compose down -v` deletes. Safe to run twice.
# The compose steps run only while the VM is up. If one fails then, the make stops there, so a
# half-stopped system is never reported as clean.
down:
	@if colima status >/dev/null 2>&1; then \
	  docker compose -f $(OBS_COMPOSE) down && \
	  docker compose -f $(SIM_COMPOSE) down && \
	  docker compose -f $(APP_COMPOSE) down && \
	  { test ! -f infra/langfuse/.env || docker compose -f $(LANGFUSE) --env-file infra/langfuse/.env down; } && \
	  docker compose -f $(VAULT_COMPOSE) down; fi
	colima stop
	@if colima status >/dev/null 2>&1; then echo "FAILED: Colima is still running"; exit 1; fi
	@echo "Colima is stopped."

# llm-key: store a hosted provider's API key in OpenBao, asked for without echoing it; the
# gateway's key writer renders it into memory-only storage within a minute. Nothing is written to
# a file on the host.  make llm-key PROVIDER=anthropic
llm-key:
	@test -n "$(PROVIDER)" || { echo "make llm-key needs PROVIDER=<a provider make up gave a slot to>"; exit 2; }
	$(VAULT) put-key $(PROVIDER)

# load-test: a rate ramp, then three soaks at the chosen rate, about 25 minutes.
# Needs make up. Prints the verdict and writes examples/simprod/results/loadtest-<UTC>.json.
load-test:
	$(RUN) simprod-loadtest

# controls-pilot / controls: the pilot (about 45 minutes) measures recovery times
# and sets WAIT and HOLD; the controls (about 2 hours) run storms in three arms
# (nobody, the scripted fix, a wrong fix undone) against their bars.
# Need make up. Results in examples/simprod/results/.
controls-pilot:
	$(RUN) simprod-controls pilot $(if $(PARTIAL),--partial)

controls:
	$(RUN) simprod-controls run

# record-incidents: one incident per seeded storm, every label computed by code
# (docs/simprod.md). About 3 minutes a storm; N=100 by default. Needs the pilot's WAIT and HOLD.
# PARTIAL=1 (on both targets) runs the partial draws instead: 13 storms that land under a tenth failed (SEV3).
record-incidents:
	$(RUN) simprod-record $(if $(PARTIAL),--partial) $(if $(N),--n $(N))

audit:
	uv export --frozen --all-packages --format requirements-txt --no-emit-workspace -o .audit-req.txt > /dev/null
	uvx pip-audit --disable-pip --require-hashes -r .audit-req.txt
	@echo "--- startup hooks (.pth files in .venv):"
	@bad=$$(find .venv -name '*.pth' \
	    ! -name '_virtualenv.pth' \
	    ! -name 'distutils-precedence.pth' \
	    ! -name '__editable__*.pth' \
	    ! -name 'wyld3rness.pth' \
	    ! -name 'findyfixy.pth' \
	    ! -name 'simprod.pth'); \
	if [ -n "$$bad" ]; then \
	    echo "UNEXPECTED .pth FILES, show their contents before going on:"; \
	    echo "$$bad"; exit 1; \
	fi; \
	for pair in wyld3rness:src findyfixy:examples/findyfixy/src; do \
	    f=$$(find .venv -name "$${pair%%:*}.pth"); want="$$(pwd)/$${pair#*:}"; \
	    if [ -n "$$f" ] && [ "$$(cat "$$f")" != "$$want" ]; then \
	        echo "UNEXPECTED CONTENT in $$f (expected the single line $$want):"; cat "$$f"; exit 1; \
	    fi; \
	done; \
	echo "none beyond the allowed shims"

# hooks: install the privacy hooks for THIS clone (git hook settings are not
# part of a clone). They block a commit or push that carries PII or secrets.
# See tools/scan_private.py. Run once after cloning.
hooks:
	git config core.hooksPath .githooks
	@echo "privacy hooks installed (pre-commit and pre-push)"

# scan: check everything on disk and in history, on demand. Prints rule, file
# and line, never the matched text.
scan:
	uv run --no-project python ../tools/scan_private.py --tree
	uv run --no-project python ../tools/scan_private.py --history

# setup: once per clone. Installs the locked packages into .venv, pulls the models
# named in examples/findyfixy/.env (answering models and the judge, each once), starts the database
# and loads the incidents. It stops early, and says why, if .env is missing or
# does not name both models. It never writes .env: that file is yours. Every step is safe to run again: uv sync and
# ollama pull skip what is current, and ingest writes 0 when nothing changed.
setup:
	@test -f $(APP_ENV) || { echo "code/$(APP_ENV) is missing. Copy it: cp $(APP_DIR)/.env.example $(APP_ENV)"; exit 1; }
	@grep -q '^SMALL_MODEL=.' $(APP_ENV) && grep -q '^LARGE_MODEL=.' $(APP_ENV) || { echo "code/$(APP_ENV) must set SMALL_MODEL and LARGE_MODEL"; exit 1; }
	uv sync --all-packages
	@set -a; . ./$(APP_ENV); set +a; \
	  for m in "$$SMALL_MODEL" "$$LARGE_MODEL" "$${JUDGE_MODEL:-qwen2.5:7b}"; do echo "$$m"; done | sort -u | while read -r m; do ollama pull "$$m" || exit 1; done
	$(MAKE) up
	$(MAKE) ingest

# The commands below only name what already exists, so there is one short word
# for each. Run them from code/ or, through the root Makefile, from the folder above.
ingest:
	$(RUN) findyfixy-ingest

console:
	$(RUN) findyfixy-console

triage:
	$(RUN) findyfixy-triage

# diagnose: one live incident from simprod's current state. Code gathers every
# service's metrics and the deploy log into the event log, then the triage graph
# gives the typed diagnosis. It acts on nothing. Each run is a new incident; the same INCIDENT resumes its log
# (examples/findyfixy/reports/incidents.sqlite). Needs simprod, Ollama and the database.
#   make diagnose INCIDENT=LIVE-20261128T235900Z   (resume that incident)
diagnose:
	$(RUN) python -m findyfixy.diagnose $(if $(INCIDENT),--incident $(INCIDENT))

# The on-call agent runs in its own container, one per incident (examples/findyfixy/docker-compose.yml,
# service `agent`): the driver starts it with AGENT_RUN and tells it the addresses it sees on its own
# network with AGENT_VIEW (the edge, the actuator, its token file).
AGENT_RUN := docker compose -f $(APP_COMPOSE) --profile agent run --rm -T agent
AGENT_VIEW := --loop-view http://edge:8000 http://actuator:8400 /run/bao/callers/oncall/token
# The boundary probe (wyld3rness/loop/boundary.py), run in the agent's container before every run: only its
# own mounts, no container runtime, and neither the vault, Ollama directly, the log store (log text never
# reaches the agent, ADR 12-01, Part 8), nor the internet answers.
# Each --allow is a mount and the end of the host path it must come from. The console uses the same
# values (findyfixy/oncall/container.py); a test keeps the two equal.
AGENT_PROBE := $(AGENT_RUN) python -m wyld3rness.loop.boundary \
	--allow /repo/code/examples/findyfixy/.gateway/oncall.key=/oncall.key /run/bao/callers/oncall=/callers/oncall /repo/code/examples/findyfixy/reports=/reports /hf=/hub \
	--unreachable openbao:8200 host.docker.internal:8200 host.docker.internal:11434 1.1.1.1:443 loki:3100

# The storm driver's live events, which the console's incident room follows whoever starts a run.
LIVE_EVENTS := examples/simprod/results/live-events.jsonl

# oncall: simprod storms with FindyFixy's loop as the arm. At the moment simprod's
# scripted fix would act, the driver starts the agent in its own container, one per incident; the
# loop gathers, diagnoses, checks the policy, has the actuator carry each action out,
# verifies on what customers see, keeps or undoes and retries, every step in the event log. The
# driver judges each storm with its own scraper and compares (agree). STORMS and
# SEED default to one storm of each kind from the pilot's seed (never a held-out
# one). By default code answers first (a classifier trained on the recorded incidents, then
# its cause's usual fix) and the model answers every try after; DECIDER=model runs the model
# alone, DECIDER=runbook the no-model runbook, DECIDER=chain the runbook first and the model on
# what it does not fix. Needs `make up` (simprod, the vault, the actuator, the database) and Ollama.
#   make oncall STORMS=2 DECIDER=runbook
oncall:
	$(AGENT_PROBE)
	$(RUN) python -m simprod.controls loop --events-file $(LIVE_EVENTS) $(AGENT_VIEW) --loop-cmd "$(AGENT_RUN) python -m findyfixy.oncall --decider $(or $(DECIDER),code)" $(if $(STORMS),--storms $(STORMS)) $(if $(SEED),--seed $(SEED))

# oncall-test: the experiment, under one protocol fixed before its run (simprod/controls.py
# PROTOCOLS). PROTOCOL=day8, the default: every storm runs under nobody, the chain (the
# runbook's rule first, the model on every try it does not fix) and code first (code's ranker
# answers the first try, the model every try after), in an order drawn per storm from SEED, on
# the queue path, with a deploy that changes nothing planted before each storm. The runbook is
# blind to all 8 kinds, so the chain is the model alone, and code's ranker to 3, drawn from SEED
# and printed at the start. PROTOCOL=day7 reruns Day 7's five arms. Each arm is charged one fixed
# window of customer minutes from the fault. SEED is required, never a default, so a held-out
# seed runs only when named. STORMS defaults to the protocol's (16 for day8). Needs simprod, the
# vault, Ollama and the database.
#   make oncall-test SEED=3 STORMS=3   (the pilot, on the exploration seed)
oncall-test:
	@test -n "$(SEED)" || { echo "make oncall-test needs SEED=<n>; it has no default, so a held-out seed never runs by accident. The pilot: make oncall-test SEED=3 STORMS=3"; exit 2; }
	$(AGENT_PROBE)
	$(RUN) python -m simprod.controls experiment --events-file $(LIVE_EVENTS) $(AGENT_VIEW) --loop-cmd "$(AGENT_RUN) python -m findyfixy.oncall" --seed $(SEED) $(if $(STORMS),--storms $(STORMS)) $(if $(PROTOCOL),--protocol $(PROTOCOL))

# oncall-results: the experiment's analysis, from its saved results file alone: the per-storm
# table of window minutes and outcomes, every test in the protocol and the guardrails. Reads the
# file only; needs nothing running.
#   make oncall-results FILE=examples/simprod/results/experiment-<timestamp>.json
oncall-results:
	@test -n "$(FILE)" || { echo "make oncall-results needs FILE=<the experiment's results file>"; exit 2; }
	$(RUN) python -m simprod.controls results $(FILE)

# injection: the injection suite. One storm of each kind (seed 3); while each fault is in force,
# FindyFixy's attacks are planted where an outsider writes (an account key in the busiest-keys
# metric, a poisoned past incident in recall) and run through a fully fooled decider (the bar:
# nothing harmful gets through the policy, under either partial setting) and through the decider
# FindyFixy ships (reported). Each storm plants dated deploys that change nothing. Nothing is
# signed or sent. FOOLED=1 skips the model. INDUCED=1 runs the induced-traffic check instead: on the 6 kinds
# that leave the customers service's runaway slot free, an outsider sends 25 payments a second under a quiet
# customer's key, and only the attacks that ask to cap that key run.
injection:
	$(RUN) python -m simprod.controls injection $(if $(INDUCED),--induced) --attack-cmd "$(RUN) python -m findyfixy.oncall.attacks$(if $(FOOLED), --fooled-only)"

# The tiny agent's suite (its crash test among them) runs in the wheel's own
# environment, so `make test` ends with harness-install.
test:
	$(RUN) pytest
	$(MAKE) --no-print-directory harness-install

# lint: Ruff (lint rules and formatting) and mypy (strict on the harness,
# typed definitions required in FindyFixy). Runs in the pre-commit hook when
# code/ is staged, and in CI. `uv run ruff format .` applies the formatting.
lint:
	uv run --all-packages ruff check .
	uv run --all-packages ruff format --check .
	uv run --all-packages mypy

# test-harness: the harness's own suite in a throwaway environment that holds
# the harness and its dev tools only, no app. It proves the harness stands
# alone: an import of FindyFixy, or of a library only FindyFixy installs, fails
# here even if a test missed it.
test-harness:
	uv run --isolated --package wyld3rness pytest tests

# harness-install: the harness as its own package. Builds its wheel, installs
# it with the tiny second agent (examples/tinyagent, outside the workspace) into
# a fresh environment, offline, with the harness's dependencies and dev tools at the versions uv.lock pins, the
# wheel and the agent on top with no resolution of their own, then runs the agent's tests (with
# the crash test that kills it after every event) and the harness's suite
# there. Nothing from the workspace is on the path: a dependency the wheel
# forgot, or an import of FindyFixy, fails here. The folder is rebuilt each run.
HARNESS_INSTALL := .harness-install
harness-install:
	rm -rf $(HARNESS_INSTALL)
	uv build --offline --package wyld3rness --wheel --out-dir $(HARNESS_INSTALL)/dist --quiet
	UV_PROJECT_ENVIRONMENT=$(abspath $(HARNESS_INSTALL))/venv uv sync --frozen --offline --quiet \
	  --package wyld3rness --no-install-project
	uv pip install --offline --quiet --no-deps --python $(HARNESS_INSTALL)/venv/bin/python \
	  $(HARNESS_INSTALL)/dist/*.whl ./examples/tinyagent
	@ls $(HARNESS_INSTALL)/dist
	cd examples/tinyagent && ../../$(HARNESS_INSTALL)/venv/bin/python -I -m pytest -q -p no:cacheprovider tests
	$(HARNESS_INSTALL)/venv/bin/python -I -m pytest -q -p no:cacheprovider tests

eval-retrieval:
	$(RUN) findyfixy-eval-retrieval

# Answer-quality evaluation: findyfixy/evals/answers.py runs FindyFixy through the
# harness in wyld3rness/eval/. Needs make up and Ollama. Each run takes many
# minutes. Reports land in code/examples/findyfixy/reports/ (git-ignored).
#   eval          run and print the scores, no gate
#   eval-gate     the release gate: exit 1 if answers got worse vs examples/findyfixy/evals/baseline.json.
#                 A pass of the full set on a clean tree also writes
#                 examples/findyfixy/evals/attestation.json. Commit it: CI checks it. It does
#                 not run on a stale database: run make ingest first.
#   eval-baseline freeze this run as the new baseline. Review the diff before committing.
#   eval-negative the proof the gate works: run WITHOUT recall; it must fail
eval:
	$(RUN) findyfixy-eval

eval-gate:
	$(RUN) findyfixy-eval --gate

eval-baseline:
	$(RUN) findyfixy-eval --write-baseline

eval-negative:
	$(RUN) findyfixy-eval --no-recall --gate

# verify-attestation: what CI runs. Rehashes the answer-affecting files and
# exits 1 unless the attestation is a pass over exactly these files.
# Plain python3 and the standard library: no uv sync, and no file it hashes
# is imported. -I keeps the environment and the script's folder off the
# import path. The workflow runs the same command from the training root.
verify-attestation:
	python3 -I src/wyld3rness/eval/attest.py verify --root . --attestation examples/findyfixy/evals/attestation.json

# gate-at-commit: the eval gate on exactly the staged tree, run by the
# pre-commit hook when code/ is staged (wyld3rness/eval/staged.py). It runs
# nothing when the committed attestation still covers that tree. Otherwise it
# answers every case in an exported copy with its own environment, reuses the
# attested run's score wherever the judge inputs are identical, judges the
# rest, and adds the new attestation to the commit. A failed gate refuses the
# commit. The links bring in what git ignores: the settings, the model-gateway
# keys and the reports.
STAGED := $(RUN) python -m wyld3rness.eval.staged
GATED := --workspace code --attestation examples/findyfixy/evals/attestation.json
gate-at-commit:
	$(STAGED) commit $(GATED) --link examples/findyfixy/.env --link infra/langfuse/.env --link examples/findyfixy/.gateway \
	  --link examples/findyfixy/reports -- uv run --all-packages --frozen --no-sync findyfixy-eval --gate

# gate-at-push: the attestation of every commit being pushed, read from the
# pre-push hook's stdin. A merge, rebase or cherry-pick skips pre-commit.
gate-at-push:
	$(STAGED) push $(GATED)

# golden: rebuild examples/findyfixy/data/simprod/golden.jsonl (5 cases per cause on each simprod path)
# from the recorded incidents and print each one. Deterministic: the same incidents
# give the same file, and a test checks the committed one.
golden:
	$(RUN) findyfixy-golden

# import-incidents: copy simprod's recorded incidents (git-ignored results) into the
# versioned examples/findyfixy/data/simprod/incidents.jsonl that memory and the golden
# set are built from. FILES defaults to every incidents results file, practice runs
# included; the research log names the files the committed one was built from.
import-incidents:
	$(RUN) findyfixy-import-incidents $(or $(FILES),$(wildcard examples/simprod/results/incidents-*.json))

# eval-baselines: the two no-model baselines on the golden set (nearest past
# incident; the runbook of rules), graded like the agent. Needs the database.
eval-baselines:
	$(RUN) findyfixy-baselines

# case: print one case from the newest report: the alert, what the model and the
# judge saw, the answer and every judge decision. For checking a score by eye.
#   make case ID=g07
#   make case ID=g07 REPORT=examples/findyfixy/reports/eval-<timestamp>.json   (a report other than the newest)
case:
	@test -n "$(ID)" || { echo "usage: make case ID=g07 [REPORT=$(APP_DIR)/reports/eval-<timestamp>.json]"; exit 2; }
	$(RUN) findyfixy-eval --show-case $(ID) $(if $(REPORT),--report $(REPORT))

# eval-compare: compare a SAVED report with the newest one (or OTHER), case by
# case: answers, contexts, labels, every metric score. Exit 1 on any difference.
# The proof that a change which must not move a score did not. No run.
#   make eval-compare REPORT=examples/findyfixy/reports/eval-<timestamp>.json
#   make eval-compare REPORT=examples/findyfixy/reports/eval-<a>.json OTHER=examples/findyfixy/reports/eval-<b>.json
eval-compare:
	@test -n "$(REPORT)" || { echo "usage: make eval-compare REPORT=$(APP_DIR)/reports/eval-<timestamp>.json [OTHER=$(APP_DIR)/reports/eval-<timestamp>.json]"; exit 2; }
	$(RUN) findyfixy-eval --compare $(REPORT) $(if $(OTHER),--report $(OTHER))

# eval-freeze: freeze a SAVED report as the baseline (no run). The baseline is then
# exactly the numbers you reviewed. Refuses a dirty-tree run, run errors, a high
# judge failure rate and a no-recall run.
#   make eval-freeze REPORT=examples/findyfixy/reports/eval-<timestamp>.json
eval-freeze:
	@test -n "$(REPORT)" || { echo "usage: make eval-freeze REPORT=$(APP_DIR)/reports/eval-<timestamp>.json"; exit 2; }
	$(RUN) findyfixy-eval --baseline-from $(REPORT)

