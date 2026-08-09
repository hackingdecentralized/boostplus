# Quick Start

This is the quick path for the artifact accompanying **"Boost+: Equitable, Incentive-Compatible Block Building,"** accepted at **NDSS 2027**.

The primary path is copy-paste and has one unattended build.

**Total: 20--40 minutes**, almost all of it one unattended build.

| Step | What | Time |
|---|---|---|
| 0 | `scripts/preflight.sh` -- check your machine | 30 s |
| 1 | `make up STOP_AT_BLOCK=100` -- build, start, and stop at height 100 | **10--30 min** |
| 2 | `make candidates` + `make backtest` -- run Boost+ and three baselines | 2 min |
| 3 | `make clean` -- remove everything | 1 min |

The workflow provides three checks:

| Claim checked | Evidence |
|---|---|
| The local proposer-builder pipeline works end to end | Step 2 shows a candidate with `DELIVERED=yes` |
| The Boost+ default algorithm is present and executable | Step 2 prints a result for builder `default` |
| Boost+ and the three rbuilder baselines can be compared fairly | Step 2 runs `mgp-ordering`, `mp-ordering`, `parallel`, and `default` against the same parent state and order set |

---

## Step 0 -- check your machine (30 seconds)

```bash
./scripts/preflight.sh
```

This is worth the 30 seconds: it catches the things that would otherwise fail *after* a 40-minute build -- Docker version, memory and disk available to Docker, and whether any of the 15 published ports are already taken (5432 and 6379 are the usual collisions on a dev machine).

Expected ending:

```
==============================================================
 ready   warnings: 0
 Next:  make up STOP_AT_BLOCK=100   (first build: 10--30 min)
==============================================================
```

It exits non-zero if anything would actually stop you. Fix the `FAIL` lines before continuing; `WARN` lines are informational.

---

## Step 1 -- build, run to height 100, and stop (15--35 minutes)

```bash
make up STOP_AT_BLOCK=100
```

This bounded workflow assumes a fresh chain. If preflight reports an existing chain above height 100, either preserve its output and run `make clean`, or use a block reported by `make candidates` on the existing chain.

This compiles `rbuilder` from source at a pinned commit, which pulls in the whole Reth dependency tree -- that is the entire wait. Everything else is pre-built container images.

You can leave it unattended. It generates deterministic order flow until block 100, then stops block production while leaving Reth, rbuilder, and the relay online for replay. When it returns it prints the final height.

<details>
<summary>What it is doing, if you want to follow along</summary>

```bash
docker compose logs -f          # everything
docker compose logs -f rbuilder # just the builder
```

Boot order is enforced by healthchecks, not sleeps: genesis is generated once, then Reth starts, then Lighthouse, then the relay's PostgreSQL/Redis and housekeeper, then `rbuilder`, then the workload generator.
</details>

After the command returns, confirm the bounded run and relay output:

```bash
make status
```

```
execution layer
  head block : 0x64 (100)
consensus layer
  head slot  : 100   syncing: false   el_offline: false
relay
  submissions: 38
  delivered  : 37
```

The final head can be 101 if the next slot races shutdown. A non-zero `delivered` count confirms the proposer-builder path ran successfully.

---

## Step 2 -- confirm a backtest block (2 minutes)

First, confirm which blocks have both recorded orders and a relay delivery:

```bash
make candidates
```

```
Replayable blocks (orders recorded AND, ideally, delivered by the relay)

BLOCK      ORDERS    DELIVERED   VALUE_ETH              SUGGESTED_COMMAND
81         39        yes         ...                    make backtest BLOCK=81
76         31        yes         ...                    make backtest BLOCK=76
```

The block numbers, order counts, and values vary with startup timing. Copy a `SUGGESTED_COMMAND` from a row with `DELIVERED=yes`; do not assume a fixed block number will be available in every run.

Then run the backtest:

```bash
make backtest BLOCK=81  # example: use a block printed by your make candidates
```

With no `BUILDERS` override, this runs all four configured algorithms: the `mgp-ordering`, `mp-ordering`, and `parallel` baselines, plus `default`.

Two things happen inside the rbuilder container:

1. **`local-backtest ingest`** collects the replay inputs -- the landed block from the local Reth node, the bid trace from the local relay, and the recorded order flow (raw signed transactions and full bundle bodies) -- and writes them through rbuilder's own storage API.
2. **`backtest-build-block`**, compiled from the pinned Boost+ rbuilder fork, loads the parent state from the Reth database, rebuilds the block context, simulates, and runs each algorithm, including Boost+ `default`.

Expected shape:

```
Available orders: ...
Built block N with builder: "mgp-ordering"
Builder profit: ...
Number of used orders: ...
...
Built block N with builder: "mp-ordering"
...
Built block N with builder: "parallel"
...
Built block N with builder: "default"
...
Winning builder: ... with profit: ...
```

The values and winner depend on the selected block. The check is that all four builder names appear and the command exits successfully; a particular algorithm is not expected to win every workload.

---

The backtest itself is the same-input comparison: all four algorithms receive the same parent state and recorded order set. To vary what they are allowed to see:

```bash
make backtest BLOCK=N CUTOFF_MS=2000         # only orders >2s before the bid
make backtest BLOCK=N BUILDERS="default"     # run only the Boost+ algorithm
make backtest BLOCK=N BUILDERS="mgp-ordering mp-ordering parallel default"
```

---

## Step 3 -- clean up (1 minute)

```bash
make clean          # asks for confirmation
make clean FORCE=1  # no prompt
```

Removes every container, volume and byte of chain state this project created. Nothing is written outside Docker volumes and this directory.

To stop without destroying the chain, use `make down` -- `make up` then resumes the same chain.

---

## If something goes wrong

| Symptom | Look here |
|---|---|
| `make up` fails during the build | The build is the only step needing network. Re-run `make up` -- the cargo cache persists, so it resumes rather than restarting |
| `no recorded orders target block N` | Use `make candidates` |
| Ports already in use | Re-run `scripts/preflight.sh`; override in `.env`, e.g. `PORT_POSTGRES=15432` |

`make help` lists every target.

---

## Further reading

| Document | |
|---|---|
| [`README.md`](README.md) | Project overview and documentation index |
| [`docs/EXTERNAL-RETH.md`](docs/EXTERNAL-RETH.md) | Use an existing archive Reth and run only rbuilder tooling |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Service topology, pinned versions, ports |
| [`docs/REFERENCE.md`](docs/REFERENCE.md) | Every test key, and which component uses it |
