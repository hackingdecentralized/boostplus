# Architecture, versions and layout

What runs where, which versions are pinned and why, and where every file lives.

> **TEST-ONLY CREDENTIALS.** Every private key, mnemonic, BLS secret and JWT in this repository is public and well known. Never use any of them on a network that holds value.

[🔙 back to the README](../README.md)

---

## Service topology

```
                     ┌──────────────────────────────────────────────────────────┐
                     │            docker network: boostplus-devnet                │
                     │                  (172.31.77.0/24)                         │
                     └──────────────────────────────────────────────────────────┘

  devnet-init  ──────► /shared  (genesis.json, jwt.hex, metadata/, validator-keys/)
  (one-shot,          ▲   ▲   ▲   ▲
   genesis            │   │   │   └──────────────────────────────┐
   generator)         │   │   │                                  │
                      │   │   │                                  │
        ┌─────────────┘   │   └────────────┐                     │
        │                 │                │                     │
┌───────┴────────┐  ┌─────┴────────┐  ┌────┴─────────┐   ┌───────┴────────┐
│     reth       │  │ lighthouse   │  │ lighthouse   │   │   relay-api    │
│  (execution)   │  │  beacon node │  │  validator   │   │ mev-boost-relay│
│                │  │              │  │  64 keys     │   │                │
│ HTTP  :8545    │◄─┤ engine :8551 │◄─┤ --builder-   │   │ builder :9062  │
│ WS    :8546    │  │ (JWT)        │  │  proposals   │   │ proposer:9062  │
│ auth  :8551    │  │              │  │ --prefer-    │   │ data    :9062  │
│ IPC /shared/   │  │ HTTP  :5052  │  │  builder-    │   └───┬────────┬───┘
│    reth.ipc    │  │ SSE payload_ │  │  proposals   │       │        │
│ MDBX /shared/  │  │  attributes  │  └──────┬───────┘       │        │
│    reth        │  │              │         │               │        │
└──┬──────────┬──┘  └──────┬───────┘         │               │        │
   │          │            │                 │               │        │
   │ direct   │ IPC        │ SSE             │ builder API   │        │ blocksim
   │ MDBX     │ mempool    │ payload_attrs   ▼               │        │ (flashbots_
   │ read     │            │          ┌─────────────┐        │        │  validateBuilder
   │          │            │          │  mev-boost  │────────┘        │  SubmissionV4)
   │          │            │          │   :18550    │                 │
   │          │            │          └─────────────┘                 │
   ▼          ▼            ▼                                          │
┌──────────────────────────────────────┐                              │
│              rbuilder                │   submit bids                │
│                                      │──────────────────────────────┘
│  JSON-RPC     :8645                  │
│    eth_sendBundle                    │        ┌──────────────────┐
│    eth_cancelBundle                  │        │ relay-postgres   │
│    eth_sendRawTransaction            │        │ relay-redis      │
│  telemetry    :6060 (Prometheus)     │        │ relay-housekeeper│
│  redacted     :6070                  │        └──────────────────┘
│  traces  /shared/rbuilder/traces     │
│  builders: mgp-ordering, mp-ordering │
└───────┬──────────────────────────────┘
        ▲                    │
        │ eth_sendBundle     │ per-block gz+bincode traces
        │                    ▼
┌───────┴────────┐    ┌──────────────┐    ┌────────────────────┐
│ orderflow-shim │    │trace-decoder │───►│ experiment-recorder│
│  :8646         │    │              │    │                    │
│ mev_sendBundle │    │ orderflow-   │    │ /experiments/slots │
│  → eth_send    │    │ report-      │    │  *.jsonl           │
│    Bundle      │    │ decoder      │    └────────────────────┘
└───────┬────────┘    └──────────────┘              ▲
        ▲                                           │
        │                                           │
┌───────┴──────────────────────────────┐            │
│              txgen                   │────────────┘
│  deterministic workload (seeded)     │  /experiments/workload/*.jsonl
│  txs, bundles, replacements, cancels │  raw signed txs + full bundle bodies
└──────────────────────────────────────┘
```

**Block production, slot by slot**

1. Lighthouse BN, started with `--always-prepare-payload`, emits a `payload_attributes` SSE event `--prepare-payload-lookahead` ms before every slot.
2. rbuilder consumes that event, reads state from reth's MDBX database directly, and collects orders from three sources: reth's mempool over the IPC socket, its own JSON-RPC server, and the `mev_sendBundle` adapter.
3. Each configured algorithm (`mgp-ordering`, `mp-ordering`) builds a candidate block; the highest-value one is signed with the builder BLS key and submitted to the local relay.
4. The relay re-executes the submission against reth (`flashbots_validateBuilderSubmissionV4`) and stores it.
5. At the slot, the validator client asks the beacon node for a builder block; the beacon node asks mev-boost; mev-boost asks the relay; the relay returns its best bid.
6. The validator signs the blinded block, the relay unblinds it and publishes the full payload, and the block lands on chain.
7. rbuilder flushes an order-flow trace for the block; `trace-decoder` renders it to text; `experiment-recorder` joins everything into one JSON Lines record per slot.

The live configuration intentionally runs the two ordering baselines. The
artifact's paper-algorithm comparison is the deterministic replay path:
`make backtest BLOCK=<n>` hands the same captured parent state and order set to
`mgp-ordering`, `mp-ordering`, `parallel`, and Boost+ `default`.

---

## Service ports

All bound to `127.0.0.1` only.

| Service | Host port | Purpose |
|---|---|---|
| reth | `8545` | HTTP JSON-RPC (`eth,net,web3,txpool,debug,trace,rpc,reth,admin,flashbots`) |
| reth | `8546` | WebSocket JSON-RPC |
| reth | `9001` | Prometheus metrics |
| reth | *(internal only)* `8551` | Engine API, JWT-authenticated |
| reth | *(volume)* `/shared/reth.ipc` | IPC endpoint rbuilder subscribes to |
| lighthouse-bn | `5052` | Beacon API + SSE events |
| lighthouse-bn | `5054` | Prometheus metrics |
| lighthouse-vc | `5064` | Prometheus metrics |
| relay-api | `9062` | Builder API, proposer API, data API |
| relay-housekeeper | `9064` | Metrics / debug |
| relay-website | `9060` | Web UI (`--profile observability`) |
| mev-boost | `18550` | Builder API seen by the beacon node |
| mev-boost | `18551` | Prometheus metrics |
| rbuilder | `8645` | Order-input JSON-RPC |
| rbuilder | `6060` | Full telemetry (`/debug/metrics/prometheus`) |
| rbuilder | `6070` | Redacted telemetry |
| orderflow-shim | `8646` | `mev_sendBundle` adapter |
| relay-postgres | `5432` | Relay database |
| relay-redis | `6379` | Relay datastore |
| prometheus | `9090` | `--profile observability` |

---

## Repository layout

```
.
├── docker-compose.yml              14 services, healthchecks, no sleeps
├── .env.example                    every pinned version and test key
├── Makefile                        up/down/clean/logs/status/backtest/...
├── README.md                       project overview + reviewer entry
├── docs/
│   ├── EXTERNAL-RETH.md             rbuilder-only use with an archive Reth
│   ├── CUSTOM-ALGORITHM.md           optional pinned-fork extension workflow
│   ├── ARCHITECTURE.md             this file
│   ├── ORDERFLOW.md                submitting txs and bundles
│   └── REFERENCE.md                test accounts and keys
├── Dockerfile.rbuilder             multi-stage build of rbuilder + tooling
├── configs/
│   ├── genesis/
│   │   ├── values.env              generator inputs (forks, slot time, premine)
│   │   ├── cl/config.yaml          CL config template
│   │   ├── cl/mnemonics.yaml       validator mnemonic block
│   │   └── el/genesis-config.yaml  EL premine template
│   ├── rbuilder/
│   │   ├── rbuilder.toml.tmpl      live config (2 building algorithms)
│   │   ├── backtest.toml.tmpl      replay config
│   │   ├── external-reth-backtest.toml.example
│   │   └── custom-algo.example.toml.tmpl
│   └── prometheus/prometheus.yml
├── scripts/
│   ├── init-devnet.sh              genesis + keystores (idempotent)
│   ├── entrypoint-rbuilder.sh      waits, renders config, execs rbuilder
│   ├── entrypoint-relay.sh         NETWORK=custom fork versions
│   ├── entrypoint-mevboost.sh      custom genesis fork version + time
│   ├── trace-decoder.sh            gz+bincode -> text, continuously
│   ├── smoke-test.sh               10 checks, non-zero exit on failure
│   ├── send-test-tx.sh
│   ├── send-test-bundle.sh
│   ├── cancel-test-bundle.sh
│   ├── relay-blocks.sh
│   ├── gen-mempool-data.sh
│   ├── fetch-blocks.sh
│   ├── replay.sh
│   └── hc/                         container healthchecks (bash /dev/tcp)
├── workload/
│   ├── Dockerfile
│   ├── requirements.txt
│   ├── common.py                   RPC client, JSONL writer, test accounts
│   ├── txgen.py                    deterministic order-flow generator
│   ├── send.py                     one-shot submissions for the scripts
│   ├── mev_shim.py                 mev_sendBundle -> eth_sendBundle adapter
│   ├── mempool_parquet.py          JSONL -> mempool-dumpster parquet
│   └── recorder.py                 per-slot experiment records
└── local-backtest/                 extra cargo workspace member
    ├── Cargo.toml
    └── src/main.rs                 ingest / fetch / list / remove
```
