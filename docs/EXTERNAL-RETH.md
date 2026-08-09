# Backtest with an existing Reth archive

Yes: run only the rbuilder image and mount the evaluator's Reth datadir at `/reth`. The datadir must come from Reth and contain `db/` and `static_files/`.

[🔙 back to the README](../README.md)

## Run

From this repository:

```bash
docker compose build rbuilder

export RBUILDER_IMAGE=boostplus-devnet/rbuilder:db8e5b57f7d3d086131eb9f48502fde85763fae6
export RETH_DATADIR=/absolute/path/to/reth-mainnet-snapshot
export BACKTEST_DIR="$PWD/external-backtest"
export BLOCK=REPLACE_WITH_BLOCK_NUMBER
export RBUILDER_COINBASE_SECRET_KEY="0x$(openssl rand -hex 32)"

mkdir -p "$BACKTEST_DIR/mempool-data"
cp configs/rbuilder/external-reth-backtest.toml.example \
  "$BACKTEST_DIR/backtest.toml"
```

The example expects mainnet Reth RPC at `127.0.0.1:8545`. Edit `$BACKTEST_DIR/backtest.toml` if the address differs.

Populate the historical-input database:

```bash
docker run --rm --network host \
  -e RBUILDER_COINBASE_SECRET_KEY \
  -v "$BACKTEST_DIR:/work" \
  -v "$BACKTEST_DIR/backtest.toml:/config/backtest.toml:ro" \
  --entrypoint backtest-fetch \
  "$RBUILDER_IMAGE" \
  --config /config/backtest.toml fetch "$BLOCK"
```

If the evaluator already provides a compatible
`$BACKTEST_DIR/backtest.sqlite`, skip that command.

Mount the Reth database and run the four configured builder instances:

```bash
docker run --rm \
  -e RBUILDER_COINBASE_SECRET_KEY \
  -v "$RETH_DATADIR:/reth" \
  -v "$BACKTEST_DIR:/work" \
  -v "$BACKTEST_DIR/backtest.toml:/config/backtest.toml:ro" \
  --entrypoint backtest-build-block \
  "$RBUILDER_IMAGE" \
  --config /config/backtest.toml \
  --builders mgp-ordering \
  --builders mp-ordering \
  --builders parallel \
  --builders default \
  --block-building-time-ms 1000 \
  --show-sim --show-orders --show-missing --sim-landed-block \
  "$BLOCK"
```

That is the complete historical path: one rbuilder container, one mounted Reth datadir, and one work directory for inputs and results.

## Important notes

- Reth RPC alone is not enough: rbuilder reads parent state directly from the mounted database.
- An archive node does not contain historical mempool/private orders. The stock fetcher supplies public-mempool data only; a full private-bundle replay needs an evaluator-provided compatible `backtest.sqlite`.
- Do not mount a live Reth datadir as a normal sibling container. Use a snapshot, or share its PID namespace with `--pid=host` for native Reth or `--pid=container:<RETH_CONTAINER>` for containerized Reth.
- Live block building needs additional Reth IPC, consensus-client SSE, relay and key configuration. `docker compose up rbuilder` is wired to this local devnet and is not the external-Reth command.
