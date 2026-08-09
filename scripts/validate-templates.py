"""Render every rbuilder TOML template/example and assert the keys land where rbuilder
expects them.

The bug this exists to prevent: the templates were previously VALID TOML but
placed `backtest_*` keys after `[[relays]]`, which in TOML makes them fields of
RelayConfig. rbuilder rejected the config with `unknown field
backtest_fetch_eth_rpc_url` and the container died at start-up. Checking only
that the file parses is not enough — check WHERE each key ends up."""
import sys, tomllib, pathlib

SUBS = {
    "RBUILDER_LOG_LEVEL": "info,rbuilder=debug",
    "RBUILDER_CL_NODE_URL": "http://lighthouse-bn:5052",
    "RBUILDER_EXTRA_DATA": "boostplus-devnet",
    "RBUILDER_LIVE_BUILDERS": '["mgp-ordering", "mp-ordering"]',
    "RBUILDER_TRACE_MAX_BLOCKS": "2000",
    "RBUILDER_RELAY_URL": "http://relay-api:9062",
    "RBUILDER_MAX_BID_LINE": "",
}
# Every key that must be TOP LEVEL, i.e. not swallowed by a table header.
TOP_LEVEL_REQUIRED = {
    "chain", "reth_datadir", "el_node_ipc_path", "live_builders",
    "root_hash_use_sparse_trie", "root_hash_compare_sparse_trie",
    "ignore_cancellable_orders", "coinbase_secret_key", "relay_secret_key",
    "cl_node_url", "jsonrpc_server_port",
    "backtest_fetch_output_file", "backtest_fetch_mempool_data_dir",
    "backtest_builders",
}
# Keys that must NOT leak into a relay or builder table.
NEVER_IN_TABLES = {k for k in TOP_LEVEL_REQUIRED if k.startswith("backtest_")}

bad = 0
config_dir = pathlib.Path("configs/rbuilder")
config_files = list(config_dir.glob("*.tmpl")) + list(config_dir.glob("*.toml.example"))
for tmpl in sorted(config_files):
    text = tmpl.read_text()
    for k, v in SUBS.items():
        text = text.replace("${" + k + "}", v)
    leftovers = [l for l in text.splitlines() if "${" in l]
    if leftovers:
        print(f"FAIL {tmpl}: unsubstituted variable: {leftovers[0].strip()}"); bad += 1; continue
    try:
        cfg = tomllib.loads(text)
    except Exception as e:
        print(f"FAIL {tmpl}: not valid TOML: {e}"); bad += 1; continue

    is_backtest = "backtest" in tmpl.name
    required = TOP_LEVEL_REQUIRED if not is_backtest else {
        "chain", "reth_datadir", "backtest_fetch_output_file",
        "backtest_fetch_mempool_data_dir", "backtest_builders"}
    missing = sorted(required - set(cfg))
    if missing:
        print(f"FAIL {tmpl}: not top level (swallowed by a table header?): {missing}")
        bad += 1
        continue

    for table in ("relays", "builders"):
        for i, entry in enumerate(cfg.get(table, [])):
            leaked = sorted(NEVER_IN_TABLES & set(entry))
            if leaked:
                print(f"FAIL {tmpl}: {table}[{i}] contains top-level keys {leaked}")
                bad += 1
    print(f"OK   {tmpl.name}: {len(cfg)} top-level keys, "
          f"{len(cfg.get('relays', []))} relay(s), {len(cfg.get('builders', []))} builder(s)")

sys.exit(1 if bad else 0)
