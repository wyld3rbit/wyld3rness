# infra

Services the harness and FindyFixy talk to, but that are part of neither. Each runs as containers from its own compose file, separate from `code/examples/findyfixy/docker-compose.yml`, so it can be stopped without touching the database.

## OpenBao: the vault

One OpenBao holds every credential the harness hands out: the Ed25519 key that signs each action (it never leaves the vault), a pass that may only sign (mounted into the actuator alone) and one that may only verify. The same folder holds the actuator's tokens, made once: the operator's, with which the driver opens each incident, and one per agent (`--callers`). OpenBao also keeps the hosted providers' API keys in a key store (`kv/data/llm/<provider>`): `make llm-key PROVIDER=anthropic` asks for one without echoing it and stores it there, and a key writer beside the model gateway (OpenBao Agent, with a pass that may only read those keys and look up and renew itself) renders each into memory-only storage the gateway reads from. A key never sits in a file on the host's disk. `make up` starts it first, because simprod's services verify actions with it.

```
 host 127.0.0.1:8200 ─► openbao ◄── bao network (internal: no route out) ◄── simprod's gateway, ledger, notifications; FindyFixy's actuator and key writer
                          └─ storage: the named volume baodata
```

- `make up` runs `wyld3rness-vault init`, starts `code/infra/openbao/docker-compose.yml`, then `wyld3rness-vault setup`: it initialises an empty vault or unseals a sealed one, makes the signing key once, and issues fresh passes, revoking the ones they replace. The root token, the unseal key and the passes go to `code/infra/openbao/.bao/` (0700, git-ignored, never printed).
- `wyld3rness-vault check` signs a probe and compares the host's clock with the VM's; every experiment runs it first.
- Storage is OpenBao's integrated storage (Raft) as one node on the `baodata` volume, so a restart of the VM or the machine keeps the key and starts sealed. `docker compose -f code/infra/openbao/docker-compose.yml down -v` deletes it; delete the vault folder with it, since its unseal key and passes belong to the old vault.

The trade-off: the unseal key and the root token sit on the host's disk, readable by the host's user, so anything that must not reach them does not run as that user's process. Production unseals from a key service and revokes the root token after set-up. The image is OpenBao 2.7.2 pinned by digest, with Alpine fixes at pinned versions ([Dockerfile](../code/infra/openbao/Dockerfile)); the code is `code/src/wyld3rness/vault.py`.

## Langfuse: the trace backend

Langfuse v4 receives the harness's OpenTelemetry traces and shows them at `http://127.0.0.1:3000`. Six containers: the web app, a worker, Postgres (its own, not FindyFixy's), ClickHouse (traces), Valkey (queues) and MinIO (raw event files).

`make up` starts it with everything else, in four steps; `make down` stops it and keeps its data.

- The first time, it writes `code/infra/langfuse/.env` once (`code/infra/langfuse/new_env.py`), with random secrets and a headless first start (org and project `findyfixy`, its API keys, the login `admin@example.com`). Mode 0600, git-ignored, never overwritten, because the data volumes keep the first passwords.
- It starts the stack and waits until every container is healthy. With Langfuse, the VM needs 8 GB, which `make up` checks.
- Then it registers `code/examples/findyfixy/config/prices.toml` with the running stack (`findyfixy-prices`, skipped when tracing is off), so Langfuse prices every model call it receives from then on, with a price for each token type the gateway reports (uncached input, cache reads, output). Local models cost nothing per token; each gets the price of a hosted model of its size class, named in the table, as a yardstick for comparing runs. Traces stored before keep no cost. Unchanged prices are left alone.
- Last, it makes the cost dashboard, "FindyFixy · model cost", from `code/examples/findyfixy/config/dashboard.json` (`findyfixy-dashboard`, skipped when tracing is off). Every tile counts only priced records, the gateway's one record per model call, so its numbers are the event log's and the evaluation report's: total cost and calls, cost per caller (`oncall`, `eval`, `tools`, one tile each, since the backend groups by model but not by a metadata key), cost over time by model, cost and tokens by token type, and a table per model with p95 latency. The dashboard keeps its link across runs; its tiles are rebuilt from the file each time, so a change made in Langfuse's page is overwritten: change the file instead. Each tile is a widget in Langfuse's own request shape, documented in its API reference under the unstable dashboard widgets.

`code/infra/langfuse/docker-compose.yml` is the official file of Langfuse v4.72.0 with a short list of changes at its top: images pinned by digest, the upstream `redis:7` replaced by Valkey (Redis 7.4 is RSALv2/SSPL only, not OSI-licensed), every published port on 127.0.0.1, telemetry off, no default secrets. Upgrade by diffing against the next release's file. `code/tests/test_langfuse_env.py` fails when the file requires a secret the generator does not write, or when a secret falls back to a default.

Image choices and their Grype scans (critical and high only) are recorded in the build log linked from the History section of `CHANGELOG.md`. Accepted because everything is local, the data is synthetic, and only ports 3000 and 9090 on 127.0.0.1 are reachable. Rescan when a digest moves.

## Observability: metrics and logs over simprod

Prometheus, Loki, Alloy and Grafana, in `code/infra/observability/` ([ADR 12-01, Parts 8 and 9](adr/12-01-agent-boundary.md)). `make up` starts them after simprod; `make down` stops them first and keeps their data. Grafana has no login: it is read only for anyone on this machine, and its data sources and dashboard come from committed files.

```
 simprod edge ──/<service>/metrics, every 1 s──► Prometheus ◄┄┄ the agent (planned: agents network, read-only API)
 container log files (read-only) ──► Alloy ──► Loki ──► Grafana (127.0.0.1:3001, anonymous viewer) ◄── Prometheus
                                       └── line counts by service and event ──► Prometheus
```

- Prometheus scrapes each simprod service through the edge, which forwards only `GET /<service>/metrics`, so it sees what the agent sees. Port 127.0.0.1:9091.
- Alloy reads the container log files read-only, never the container runtime's socket, keeps only simprod's lines, ships them to Loki and counts them by service and event. A label value outside a fixed word pattern is dropped, and the fault controller's own lines are never counted.
- Loki and Alloy sit on an internal network of their own: nothing outside the stack reaches them, the agent included.
- Grafana (127.0.0.1:3001, anonymous viewer, no login) takes its data sources and its dashboard, "simprod", from committed files (`code/infra/observability/grafana/`), read when Grafana starts; `make up` starts it fresh when one of them changed. A change made in Grafana's page is not kept: change the file.

Disk is capped everywhere: Prometheus keeps at most 1 GB or 7 days, Loki 3 days (it limits by age, not size), and every container of every stack keeps at most 3 log files of 10 MB on the VM's disk. The configurations are checked with each tool's own validator (`promtool check config`, `loki -verify-config`, `alloy validate`). Images are pinned by digest and scanned with Grype before first use, as above. Loki 3.7.10 and Alloy 1.22.0 had no critical or high finding. Two were accepted with findings that had no fixed release: Grafana 13.3.2 (the distroless build, the newest release) has one critical in Go's networking code (GO-2026-6612, fixed in Go 1.26.9 and x/net 0.60.0, not yet in a Grafana build) and 16 high; Prometheus 3.16.0 has three high in its busybox 1.38.0 (CVE-2026-38753, CVE-2026-38754, CVE-2026-38755). Accepted because both listen on 127.0.0.1 only, Grafana is read only with no login, and the data is synthetic; rescan at the next release.

