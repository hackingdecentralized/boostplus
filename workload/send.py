#!/usr/bin/env python3
"""One-shot order submission helper for the local devnet.

Used by scripts/send-test-tx.sh, scripts/send-test-bundle.sh and the smoke
test. Prints a single JSON object on stdout so callers can parse it with jq.

    python /app/send.py tx          [--to ADDR] [--value WEI] [--priority-gwei N]
                                    [--endpoint rbuilder|reth|both]
    python /app/send.py bundle      [--txs N] [--tip-wei N] [--reverting]
                                    [--replaceable] [--uuid UUID] [--nonce N]
    python /app/send.py mev-bundle  [--tip-wei N]
    python /app/send.py cancel      --uuid UUID --nonce N

TEST-ONLY keys, local endpoints only.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import uuid as uuid_mod

from common import (
    GWEI,
    TEST_ACCOUNTS,
    JsonlWriter,
    REVERT_INITCODE,
    Rpc,
    now_ms,
    post_jsonrpc,
    sign_tx,
)

ETH_RPC_URL = os.environ.get("ETH_RPC_URL", "http://reth:8545")
RBUILDER_RPC_URL = os.environ.get("RBUILDER_RPC_URL", "http://rbuilder:8645")
SHIM_RPC_URL = os.environ.get("SHIM_RPC_URL", "http://orderflow-shim:8646")
OUTPUT_DIR = os.environ.get("TXGEN_OUTPUT_DIR", "/experiments/workload")
CHAIN_ID = int(os.environ.get("CHAIN_ID", "7788"))
BUILDER_COINBASE = os.environ.get(
    "BUILDER_COINBASE_ADDRESS", "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
)

# Dedicated accounts so manual submissions never fight the running workload
# generator for nonces (txgen only uses indices 1-7).
MANUAL_TX_ACCOUNT = 8
MANUAL_BUNDLE_ACCOUNT = 9


def _writer() -> JsonlWriter:
    # Separate prefix so manual submissions are distinguishable from the
    # generated workload while still being picked up by local-backtest.
    return JsonlWriter(OUTPUT_DIR, "manual")


def _fees(eth: Rpc, priority_wei: int) -> tuple[int, int]:
    base = eth.base_fee() or GWEI
    return base * 3 + priority_wei, priority_wei


def cmd_tx(args: argparse.Namespace) -> dict:
    eth = Rpc(ETH_RPC_URL)
    address, key = TEST_ACCOUNTS[MANUAL_TX_ACCOUNT]
    nonce = eth.nonce(address, "pending")
    max_fee, priority = _fees(eth, int(args.priority_gwei * GWEI))
    target_block = eth.block_number() + 1

    tx = {
        "chainId": CHAIN_ID,
        "nonce": nonce,
        "to": args.to,
        "value": int(args.value),
        "gas": 21000,
        "maxFeePerGas": max_fee,
        "maxPriorityFeePerGas": priority,
        "data": b"",
    }
    raw, tx_hash = sign_tx(key, tx)

    endpoints, responses = [], {}
    if args.endpoint in ("rbuilder", "both"):
        responses["rbuilder"] = post_jsonrpc(
            RBUILDER_RPC_URL, "eth_sendRawTransaction", [raw], signer_key=key
        )
        endpoints.append("rbuilder")
    if args.endpoint in ("reth", "both"):
        responses["reth"] = post_jsonrpc(ETH_RPC_URL, "eth_sendRawTransaction", [raw])
        endpoints.append("reth-mempool")

    record = {
        "kind": "tx",
        "timestamp_ms": now_ms(),
        "target_block": target_block,
        "raw_tx": raw,
        "tx_hash": tx_hash,
        "scenario": "manual_tx",
        "sender": address,
        "recipient": args.to,
        "nonce": nonce,
        "value_wei": int(args.value),
        "priority_fee_wei": priority,
        "endpoints": endpoints,
    }
    _writer().write(record)
    return {"tx_hash": tx_hash, "sender": address, "nonce": nonce,
            "target_block": target_block, "endpoints": endpoints,
            "responses": responses}


def cmd_bundle(args: argparse.Namespace) -> dict:
    eth = Rpc(ETH_RPC_URL)
    address, key = TEST_ACCOUNTS[MANUAL_BUNDLE_ACCOUNT]
    nonce = eth.nonce(address, "pending")
    max_fee, priority = _fees(eth, int(args.priority_gwei * GWEI))
    target_block = eth.block_number() + 1

    raws, hashes, reverting = [], [], []
    count = max(1, int(args.txs))
    for i in range(count):
        is_last = i == count - 1
        if args.reverting and i == count // 2 and count > 1:
            tx = {
                "chainId": CHAIN_ID, "nonce": nonce + i, "value": 0, "gas": 100000,
                "maxFeePerGas": max_fee, "maxPriorityFeePerGas": priority,
                "data": REVERT_INITCODE,
            }
            raw, tx_hash = sign_tx(key, tx)
            reverting.append(tx_hash)
        else:
            tx = {
                "chainId": CHAIN_ID, "nonce": nonce + i,
                "to": BUILDER_COINBASE if is_last else TEST_ACCOUNTS[3][0],
                "value": int(args.tip_wei) if is_last else 10 ** 13,
                "gas": 21000, "maxFeePerGas": max_fee,
                "maxPriorityFeePerGas": priority, "data": b"",
            }
            raw, tx_hash = sign_tx(key, tx)
        raws.append(raw)
        hashes.append(tx_hash)

    bundle: dict = {
        "txs": raws,
        "blockNumber": hex(target_block),
        "signingAddress": address,
    }
    if reverting:
        bundle["revertingTxHashes"] = reverting

    bundle_uuid = None
    if args.replaceable or args.uuid:
        bundle_uuid = args.uuid or str(uuid_mod.uuid4())
        bundle["replacementUuid"] = bundle_uuid
        bundle["replacementNonce"] = int(args.nonce)

    response = post_jsonrpc(RBUILDER_RPC_URL, "eth_sendBundle", [bundle], signer_key=key)

    _writer().write({
        "kind": "bundle",
        "timestamp_ms": now_ms(),
        "target_block": target_block,
        "bundle": bundle,
        "tx_hashes": hashes,
        "scenario": "manual_bundle",
        "method": "eth_sendBundle",
        "endpoint": RBUILDER_RPC_URL,
        "signing_address": address,
        "bundle_uuid": bundle_uuid,
        "response": response,
    })
    return {"bundle_uuid": bundle_uuid, "tx_hashes": hashes, "sender": address,
            "target_block": target_block, "reverting_tx_hashes": reverting,
            "response": response}


def cmd_mev_bundle(args: argparse.Namespace) -> dict:
    eth = Rpc(ETH_RPC_URL)
    address, key = TEST_ACCOUNTS[MANUAL_BUNDLE_ACCOUNT]
    nonce = eth.nonce(address, "pending")
    max_fee, priority = _fees(eth, int(args.priority_gwei * GWEI))
    target_block = eth.block_number() + 1

    tx_a = {"chainId": CHAIN_ID, "nonce": nonce, "to": TEST_ACCOUNTS[3][0],
            "value": 10 ** 13, "gas": 21000, "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": priority, "data": b""}
    tx_b = {"chainId": CHAIN_ID, "nonce": nonce + 1, "to": BUILDER_COINBASE,
            "value": int(args.tip_wei), "gas": 21000, "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": priority, "data": b""}
    raw_a, hash_a = sign_tx(key, tx_a)
    raw_b, hash_b = sign_tx(key, tx_b)

    mev_bundle = {
        "version": "v0.1",
        "inclusion": {"block": hex(target_block), "maxBlock": hex(target_block + 2)},
        "body": [{"tx": raw_a, "canRevert": False}, {"tx": raw_b, "canRevert": True}],
        "metadata": {"signingAddress": address},
    }
    response = post_jsonrpc(SHIM_RPC_URL, "mev_sendBundle", [mev_bundle], signer_key=key)

    _writer().write({
        "kind": "bundle",
        "timestamp_ms": now_ms(),
        "target_block": target_block,
        "bundle": {"txs": [raw_a, raw_b], "blockNumber": hex(target_block),
                   "revertingTxHashes": [hash_b], "signingAddress": address},
        "tx_hashes": [hash_a, hash_b],
        "scenario": "manual_mev_send_bundle",
        "method": "mev_sendBundle",
        "endpoint": SHIM_RPC_URL,
        "signing_address": address,
        "mev_send_bundle_request": mev_bundle,
        "response": response,
    })
    return {"tx_hashes": [hash_a, hash_b], "target_block": target_block,
            "endpoint": SHIM_RPC_URL, "response": response}


def cmd_cancel(args: argparse.Namespace) -> dict:
    eth = Rpc(ETH_RPC_URL)
    address, key = TEST_ACCOUNTS[MANUAL_BUNDLE_ACCOUNT]
    target_block = eth.block_number() + 1
    bundle = {
        "txs": [],
        "blockNumber": hex(target_block),
        "replacementUuid": args.uuid,
        "replacementNonce": int(args.nonce),
        "signingAddress": address,
    }
    response = post_jsonrpc(RBUILDER_RPC_URL, "eth_sendBundle", [bundle], signer_key=key)
    _writer().write({
        "kind": "cancel",
        "timestamp_ms": now_ms(),
        "target_block": target_block,
        "uuid": args.uuid,
        "signing_address": address,
        "replacement_nonce": int(args.nonce),
        "scenario": "manual_cancel",
    })
    return {"cancelled_uuid": args.uuid, "response": response}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)

    p_tx = sub.add_parser("tx")
    p_tx.add_argument("--to", default=TEST_ACCOUNTS[3][0])
    p_tx.add_argument("--value", default=str(10 ** 15))
    p_tx.add_argument("--priority-gwei", type=float, default=5.0)
    p_tx.add_argument("--endpoint", choices=["rbuilder", "reth", "both"], default="both")
    p_tx.set_defaults(func=cmd_tx)

    p_bundle = sub.add_parser("bundle")
    p_bundle.add_argument("--txs", type=int, default=2)
    p_bundle.add_argument("--tip-wei", default=str(2 * 10 ** 15))
    p_bundle.add_argument("--priority-gwei", type=float, default=5.0)
    p_bundle.add_argument("--reverting", action="store_true")
    p_bundle.add_argument("--replaceable", action="store_true")
    p_bundle.add_argument("--uuid", default=None)
    p_bundle.add_argument("--nonce", type=int, default=1)
    p_bundle.set_defaults(func=cmd_bundle)

    p_mev = sub.add_parser("mev-bundle")
    p_mev.add_argument("--tip-wei", default=str(2 * 10 ** 15))
    p_mev.add_argument("--priority-gwei", type=float, default=5.0)
    p_mev.set_defaults(func=cmd_mev_bundle)

    p_cancel = sub.add_parser("cancel")
    p_cancel.add_argument("--uuid", required=True)
    p_cancel.add_argument("--nonce", type=int, required=True)
    p_cancel.set_defaults(func=cmd_cancel)

    args = parser.parse_args()
    try:
        result = args.func(args)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": str(exc)}), file=sys.stdout)
        return 1
    print(json.dumps(result, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
