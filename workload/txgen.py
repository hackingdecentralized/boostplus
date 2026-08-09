#!/usr/bin/env python3
"""Deterministic order-flow generator for the local rbuilder devnet.

Produces the order shapes that exercise a block builder's ordering, nonce and
replacement logic:

  simple_transfer     plain EIP-1559 transfer, priority fee drawn from tiers
  nonce_chain         3 txs from one sender, consecutive nonces, sent out of order
  coinbase_payment    direct value transfer to the builder's coinbase address
  conflicting         two different txs sharing one (sender, nonce)
  bundle_simple       2-transaction bundle via eth_sendBundle
  bundle_replaceable  bundle with replacementUuid, later replaced at a higher
                      replacementNonce with a larger coinbase payment
  bundle_reverting    bundle whose middle transaction always reverts and is
                      listed in revertingTxHashes
  bundle_cancelled    replaceable bundle followed by an eth_sendBundle
                      cancellation (empty txs + uuid)
  mev_send_bundle     mev_sendBundle, sent through the local adapter service

Everything is driven by a seeded PRNG (TXGEN_SEED), so the same seed against a
fresh chain produces the same sequence of scenarios, senders, fee tiers and
values.

Every submission is appended to JSON Lines under TXGEN_OUTPUT_DIR with the raw
signed transaction and the full bundle body, which is what makes local replay
possible (rbuilder's own order-flow traces store hashes only).

TEST-ONLY. Talks exclusively to the local reth node, the local rbuilder and the
local mev_sendBundle adapter.
"""

from __future__ import annotations

import os
import random
import signal
import time
import uuid
from dataclasses import dataclass, field

import requests

from common import (
    GWEI,
    TEST_ACCOUNTS,
    WEI,
    JsonlWriter,
    Rpc,
    env_bool,
    log,
    now_ms,
    post_jsonrpc,
    REVERT_INITCODE,
    sign_tx,
    wait_for_http,
)

COMPONENT = "txgen"

ETH_RPC_URL = os.environ.get("ETH_RPC_URL", "http://reth:8545")
RBUILDER_RPC_URL = os.environ.get("RBUILDER_RPC_URL", "http://rbuilder:8645")
SHIM_RPC_URL = os.environ.get("SHIM_RPC_URL", "http://orderflow-shim:8646")
OUTPUT_DIR = os.environ.get("TXGEN_OUTPUT_DIR", "/experiments/workload")
CHAIN_ID = int(os.environ.get("CHAIN_ID", "7788"))
BUILDER_COINBASE = os.environ.get(
    "BUILDER_COINBASE_ADDRESS", "0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266"
)
TPS = float(os.environ.get("TXGEN_TPS", "6"))
SEED = int(os.environ.get("TXGEN_SEED", "42"))
BUNDLE_RATIO = float(os.environ.get("TXGEN_BUNDLE_RATIO", "0.35"))
USE_PUBLIC_MEMPOOL = env_bool("TXGEN_USE_PUBLIC_MEMPOOL", True)
ENABLED = env_bool("TXGEN_ENABLED", True)

# Priority-fee tiers, in wei. Deliberately spread so that "sort by effective
# MEV gas price" and "sort by absolute profit" disagree about ordering.
PRIORITY_TIERS = [1 * GWEI, 3 * GWEI, 10 * GWEI, 40 * GWEI, 150 * GWEI]

GAS_TRANSFER = 21_000
GAS_REVERT = 100_000

_running = True


def _stop(_signum, _frame):  # noqa: ANN001
    global _running
    _running = False
    log(COMPONENT, "shutdown requested")


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


# =============================================================================
# Sender bookkeeping
# =============================================================================
@dataclass
class Sender:
    index: int
    address: str
    key: str
    nonce: int = 0
    role: str = ""
    replacement_nonce: int = field(default=0)

    def take_nonce(self) -> int:
        value = self.nonce
        self.nonce += 1
        return value

    def next_replacement_nonce(self) -> int:
        self.replacement_nonce += 1
        return self.replacement_nonce


# Account 0 is rbuilder's coinbase; never send from it so its balance only
# changes through builder payouts and searcher coinbase transfers.
#
# Accounts 8 and 9 are deliberately NOT used here: they are reserved for
# scripts/send-test-*.sh and the smoke test (workload/send.py), so a manual
# submission can never race the generator for a nonce.
ROLES = {
    1: "mempool",
    2: "mempool",
    3: "bundle",
    4: "bundle",
    5: "conflict",
    6: "revert",
    7: "nonce-chain",
}


class Workload:
    def __init__(self) -> None:
        self.rng = random.Random(SEED)
        self.eth = Rpc(ETH_RPC_URL, name="reth")
        self.rbuilder_url = RBUILDER_RPC_URL
        self.shim_url = SHIM_RPC_URL
        self.writer = JsonlWriter(OUTPUT_DIR, "orders")
        self.senders: dict[int, Sender] = {}
        self.base_fee = 1 * GWEI
        self.target_block = 0
        self.submitted = 0
        self.errors = 0
        self.scenario_counts: dict[str, int] = {}

    # --- setup ------------------------------------------------------------
    def wait_for_stack(self) -> None:
        log(COMPONENT, "waiting for the execution node ...")
        self.eth.wait_ready("reth JSON-RPC")

        chain_id = self.eth.chain_id()
        if chain_id != CHAIN_ID:
            raise RuntimeError(
                f"chain id mismatch: node reports {chain_id}, expected {CHAIN_ID}. "
                "Refusing to submit transactions to an unexpected chain."
            )

        log(COMPONENT, "waiting for rbuilder JSON-RPC ...")
        for attempt in range(600):
            try:
                response = post_jsonrpc(
                    self.rbuilder_url, "eth_sendRawTransaction", ["0x00"], timeout=5
                )
                # An error response still proves the method is registered.
                if "jsonrpc" in response:
                    log(COMPONENT, "rbuilder JSON-RPC is up")
                    break
            except Exception:  # noqa: BLE001 - startup polling
                pass
            time.sleep(1)
        else:
            raise RuntimeError("rbuilder JSON-RPC never became ready")

        try:
            wait_for_http(self.shim_url + "/healthz", "mev_sendBundle adapter", attempts=60)
        except Exception as exc:  # noqa: BLE001
            log(COMPONENT, f"WARNING: adapter not reachable ({exc}); mev_sendBundle scenarios "
                           "will be skipped")

        # Wait until the chain is actually producing blocks, otherwise every
        # order would target block 1 forever.
        log(COMPONENT, "waiting for the chain to start producing blocks ...")
        start_block = self.eth.block_number()
        for _ in range(600):
            current = self.eth.block_number()
            if current > start_block or current > 0:
                log(COMPONENT, f"chain is at block {current}")
                break
            time.sleep(1)

        for index, role in ROLES.items():
            address, key = TEST_ACCOUNTS[index]
            nonce = self.eth.nonce(address, "pending")
            balance = self.eth.balance(address)
            if balance == 0:
                raise RuntimeError(
                    f"sender {address} has zero balance; the genesis premine did not apply"
                )
            self.senders[index] = Sender(index=index, address=address, key=key,
                                         nonce=nonce, role=role)
            log(COMPONENT,
                f"sender #{index} {address} role={role} nonce={nonce} "
                f"balance={balance / WEI:.2f} ETH")

        self.writer.write({
            "kind": "run_header",
            "timestamp_ms": now_ms(),
            "seed": SEED,
            "tps": TPS,
            "bundle_ratio": BUNDLE_RATIO,
            "chain_id": CHAIN_ID,
            "use_public_mempool": USE_PUBLIC_MEMPOOL,
            "eth_rpc_url": ETH_RPC_URL,
            "rbuilder_rpc_url": self.rbuilder_url,
            "shim_rpc_url": self.shim_url,
            "builder_coinbase": BUILDER_COINBASE,
            "priority_fee_tiers_wei": PRIORITY_TIERS,
            "senders": {str(i): {"address": s.address, "role": s.role}
                        for i, s in self.senders.items()},
        })

    def refresh_chain_state(self) -> None:
        try:
            block = self.eth.get_block("latest", False)
            self.base_fee = int(block.get("baseFeePerGas") or "0x0", 16) or GWEI
            self.target_block = int(block["number"], 16) + 1
        except Exception as exc:  # noqa: BLE001
            log(COMPONENT, f"WARNING: could not refresh chain state: {exc}")

    # --- transaction construction ----------------------------------------
    def _fee_caps(self, priority: int) -> tuple[int, int]:
        max_fee = self.base_fee * 3 + priority
        return max_fee, priority

    def build_transfer(self, sender: Sender, to: str, value: int, priority: int,
                       nonce: int | None = None) -> tuple[str, str, dict]:
        max_fee, prio = self._fee_caps(priority)
        tx = {
            "chainId": CHAIN_ID,
            "nonce": sender.take_nonce() if nonce is None else nonce,
            "to": to,
            "value": value,
            "gas": GAS_TRANSFER,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": prio,
            "data": b"",
        }
        raw, tx_hash = sign_tx(sender.key, tx)
        return raw, tx_hash, tx

    def build_reverting(self, sender: Sender, priority: int) -> tuple[str, str, dict]:
        """Contract creation with REVERT init code: always reverts on chain."""
        max_fee, prio = self._fee_caps(priority)
        tx = {
            "chainId": CHAIN_ID,
            "nonce": sender.take_nonce(),
            "value": 0,
            "gas": GAS_REVERT,
            "maxFeePerGas": max_fee,
            "maxPriorityFeePerGas": prio,
            "data": REVERT_INITCODE,
        }
        raw, tx_hash = sign_tx(sender.key, tx)
        return raw, tx_hash, tx

    # --- submission -------------------------------------------------------
    def submit_raw_tx(self, raw: str, tx_hash: str, scenario: str, extra: dict) -> None:
        endpoints = []
        try:
            post_jsonrpc(self.rbuilder_url, "eth_sendRawTransaction", [raw],
                         signer_key=self.senders[1].key)
            endpoints.append("rbuilder")
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log(COMPONENT, f"WARNING: rbuilder eth_sendRawTransaction failed: {exc}")

        if USE_PUBLIC_MEMPOOL:
            # Also send to reth so the transaction reaches rbuilder a second
            # time over the IPC mempool subscription. rbuilder deduplicates by
            # order id, so this is safe and it exercises the IPC path.
            try:
                self.eth.call("eth_sendRawTransaction", [raw])
                endpoints.append("reth-mempool")
            except Exception as exc:  # noqa: BLE001
                # "already known" is expected once rbuilder has gossiped it.
                if "already known" not in str(exc).lower():
                    log(COMPONENT, f"note: reth eth_sendRawTransaction: {exc}")

        record = {
            "kind": "tx",
            "timestamp_ms": now_ms(),
            "target_block": self.target_block,
            "raw_tx": raw,
            "tx_hash": tx_hash,
            "scenario": scenario,
            "endpoints": endpoints,
            "seed": SEED,
        }
        record.update(extra)
        self.writer.write(record)
        self.submitted += 1
        self.scenario_counts[scenario] = self.scenario_counts.get(scenario, 0) + 1

    def submit_bundle(self, bundle: dict, scenario: str, signer: Sender,
                      tx_hashes: list[str], extra: dict | None = None,
                      url: str | None = None, method: str = "eth_sendBundle",
                      params: list | None = None) -> None:
        target = url or self.rbuilder_url
        payload = params if params is not None else [bundle]
        response: dict | None = None
        try:
            response = post_jsonrpc(target, method, payload, signer_key=signer.key)
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log(COMPONENT, f"WARNING: {method} failed: {exc}")

        record = {
            "kind": "bundle",
            "timestamp_ms": now_ms(),
            "target_block": self.target_block,
            # `bundle` is the literal eth_sendBundle parameter object; the
            # local-backtest binary deserialises it straight into rbuilder's
            # RawBundle, so replay uses exactly what was submitted.
            "bundle": bundle,
            "tx_hashes": tx_hashes,
            "scenario": scenario,
            "method": method,
            "endpoint": target,
            "signing_address": signer.address,
            "response": response,
            "seed": SEED,
        }
        if extra:
            record.update(extra)
        self.writer.write(record)
        self.submitted += 1
        self.scenario_counts[scenario] = self.scenario_counts.get(scenario, 0) + 1

    def submit_cancel(self, signer: Sender, bundle_uuid: str, replacement_nonce: int,
                      scenario: str) -> None:
        # rbuilder treats an eth_sendBundle with an empty `txs` list and a
        # replacement uuid as a cancellation (see handle_eth_send_bundle).
        bundle = {
            "txs": [],
            "blockNumber": hex(self.target_block),
            "replacementUuid": bundle_uuid,
            "replacementNonce": replacement_nonce,
            "signingAddress": signer.address,
        }
        try:
            post_jsonrpc(self.rbuilder_url, "eth_sendBundle", [bundle], signer_key=signer.key)
        except Exception as exc:  # noqa: BLE001
            self.errors += 1
            log(COMPONENT, f"WARNING: cancellation failed: {exc}")

        self.writer.write({
            "kind": "cancel",
            "timestamp_ms": now_ms(),
            "target_block": self.target_block,
            "uuid": bundle_uuid,
            "signing_address": signer.address,
            "replacement_nonce": replacement_nonce,
            "scenario": scenario,
            "seed": SEED,
        })
        self.submitted += 1
        self.scenario_counts[scenario] = self.scenario_counts.get(scenario, 0) + 1

    # --- scenarios --------------------------------------------------------
    def scenario_simple_transfer(self) -> None:
        sender = self.senders[self.rng.choice([1, 2])]
        recipient = TEST_ACCOUNTS[self.rng.randrange(1, 10)][0]
        priority = self.rng.choice(PRIORITY_TIERS)
        value = self.rng.randrange(1, 1000) * 10 ** 12
        raw, tx_hash, _ = self.build_transfer(sender, recipient, value, priority)
        self.submit_raw_tx(raw, tx_hash, "simple_transfer", {
            "sender": sender.address,
            "recipient": recipient,
            "priority_fee_wei": priority,
            "value_wei": value,
        })

    def scenario_coinbase_payment(self) -> None:
        """A transaction whose entire point is to pay the builder directly.

        rbuilder measures an order's profit as the coinbase balance delta, so
        this shows up as profit even though the priority fee is minimal - which
        is exactly the case where mev-gas-price and max-profit ordering differ.
        """
        sender = self.senders[self.rng.choice([1, 2])]
        priority = PRIORITY_TIERS[0]
        value = self.rng.randrange(1, 200) * 10 ** 14
        raw, tx_hash, _ = self.build_transfer(sender, BUILDER_COINBASE, value, priority)
        self.submit_raw_tx(raw, tx_hash, "coinbase_payment", {
            "sender": sender.address,
            "recipient": BUILDER_COINBASE,
            "priority_fee_wei": priority,
            "value_wei": value,
            "note": "direct coinbase payment",
        })

    def scenario_nonce_chain(self) -> None:
        """Three dependent transactions submitted newest-nonce-first."""
        sender = self.senders[7]
        base_nonce = sender.nonce
        sender.nonce += 3
        recipient = TEST_ACCOUNTS[2][0]
        items = []
        for offset in range(3):
            priority = PRIORITY_TIERS[offset % len(PRIORITY_TIERS)]
            raw, tx_hash, _ = self.build_transfer(
                sender, recipient, 10 ** 13, priority, nonce=base_nonce + offset
            )
            items.append((base_nonce + offset, raw, tx_hash, priority))
        for nonce, raw, tx_hash, priority in reversed(items):
            self.submit_raw_tx(raw, tx_hash, "nonce_chain", {
                "sender": sender.address,
                "nonce": nonce,
                "chain_base_nonce": base_nonce,
                "priority_fee_wei": priority,
                "note": "submitted in reverse nonce order",
            })

    def scenario_conflicting(self) -> None:
        """Two transactions competing for the same (sender, nonce)."""
        sender = self.senders[5]
        nonce = sender.take_nonce()
        low = self.rng.choice(PRIORITY_TIERS[:2])
        high = self.rng.choice(PRIORITY_TIERS[-2:])
        recipient_a = TEST_ACCOUNTS[3][0]
        recipient_b = TEST_ACCOUNTS[4][0]

        raw_a, hash_a, _ = self.build_transfer(sender, recipient_a, 10 ** 13, low, nonce=nonce)
        raw_b, hash_b, _ = self.build_transfer(sender, recipient_b, 2 * 10 ** 13, high, nonce=nonce)

        self.submit_raw_tx(raw_a, hash_a, "conflicting", {
            "sender": sender.address, "nonce": nonce, "variant": "low-fee",
            "conflicts_with": hash_b, "priority_fee_wei": low,
        })
        self.submit_raw_tx(raw_b, hash_b, "conflicting", {
            "sender": sender.address, "nonce": nonce, "variant": "high-fee",
            "conflicts_with": hash_a, "priority_fee_wei": high,
        })

    def _bundle_body(self, signer: Sender, count: int, priority: int,
                     coinbase_tip: int = 0) -> tuple[list[str], list[str]]:
        raws, hashes = [], []
        for i in range(count):
            if coinbase_tip and i == count - 1:
                raw, tx_hash, _ = self.build_transfer(
                    signer, BUILDER_COINBASE, coinbase_tip, priority
                )
            else:
                recipient = TEST_ACCOUNTS[self.rng.randrange(1, 10)][0]
                raw, tx_hash, _ = self.build_transfer(
                    signer, recipient, 10 ** 13, priority
                )
            raws.append(raw)
            hashes.append(tx_hash)
        return raws, hashes

    def scenario_bundle_simple(self) -> None:
        signer = self.senders[self.rng.choice([3, 4])]
        priority = self.rng.choice(PRIORITY_TIERS)
        tip = self.rng.randrange(1, 50) * 10 ** 14
        raws, hashes = self._bundle_body(signer, 2, priority, coinbase_tip=tip)
        bundle = {
            "txs": raws,
            "blockNumber": hex(self.target_block),
            "signingAddress": signer.address,
        }
        self.submit_bundle(bundle, "bundle_simple", signer, hashes, {
            "priority_fee_wei": priority, "coinbase_tip_wei": tip,
        })

    def scenario_bundle_reverting(self) -> None:
        """A bundle whose middle transaction reverts but is allowed to."""
        signer = self.senders[6]
        priority = self.rng.choice(PRIORITY_TIERS)
        tip = self.rng.randrange(1, 30) * 10 ** 14

        raw1, hash1, _ = self.build_transfer(signer, TEST_ACCOUNTS[2][0], 10 ** 13, priority)
        raw2, hash2, _ = self.build_reverting(signer, priority)
        raw3, hash3, _ = self.build_transfer(signer, BUILDER_COINBASE, tip, priority)

        bundle = {
            "txs": [raw1, raw2, raw3],
            "blockNumber": hex(self.target_block),
            "revertingTxHashes": [hash2],
            "signingAddress": signer.address,
        }
        self.submit_bundle(bundle, "bundle_reverting", signer, [hash1, hash2, hash3], {
            "reverting_tx": hash2,
            "priority_fee_wei": priority,
            "coinbase_tip_wei": tip,
            "note": "middle tx is a REVERT-initcode contract creation",
        })

    def scenario_bundle_replaceable(self) -> None:
        """Submit a replaceable bundle, then replace it with a better one.

        Requires ignore_cancellable_orders = false in the rbuilder config,
        otherwise every bundle carrying a replacement uuid is dropped on
        arrival.
        """
        signer = self.senders[self.rng.choice([3, 4])]
        bundle_uuid = str(uuid.UUID(int=self.rng.getrandbits(128), version=4))
        priority = PRIORITY_TIERS[1]

        first_tip = 5 * 10 ** 14
        raws, hashes = self._bundle_body(signer, 2, priority, coinbase_tip=first_tip)
        nonce_v1 = signer.next_replacement_nonce()
        bundle_v1 = {
            "txs": raws,
            "blockNumber": hex(self.target_block),
            "replacementUuid": bundle_uuid,
            "replacementNonce": nonce_v1,
            "signingAddress": signer.address,
        }
        self.submit_bundle(bundle_v1, "bundle_replaceable", signer, hashes, {
            "bundle_uuid": bundle_uuid, "replacement_nonce": nonce_v1,
            "version": 1, "coinbase_tip_wei": first_tip,
        })

        time.sleep(max(0.2, 1.0 / max(TPS, 1.0)))

        second_tip = 20 * 10 ** 14
        raws2, hashes2 = self._bundle_body(signer, 2, priority, coinbase_tip=second_tip)
        nonce_v2 = signer.next_replacement_nonce()
        bundle_v2 = {
            "txs": raws2,
            "blockNumber": hex(self.target_block),
            "replacementUuid": bundle_uuid,
            "replacementNonce": nonce_v2,
            "signingAddress": signer.address,
        }
        self.submit_bundle(bundle_v2, "bundle_replaceable", signer, hashes2, {
            "bundle_uuid": bundle_uuid, "replacement_nonce": nonce_v2,
            "version": 2, "coinbase_tip_wei": second_tip,
            "replaces": nonce_v1,
        })

    def scenario_bundle_cancelled(self) -> None:
        signer = self.senders[self.rng.choice([3, 4])]
        bundle_uuid = str(uuid.UUID(int=self.rng.getrandbits(128), version=4))
        priority = PRIORITY_TIERS[2]
        tip = 3 * 10 ** 14
        raws, hashes = self._bundle_body(signer, 2, priority, coinbase_tip=tip)
        nonce_v1 = signer.next_replacement_nonce()
        bundle = {
            "txs": raws,
            "blockNumber": hex(self.target_block),
            "replacementUuid": bundle_uuid,
            "replacementNonce": nonce_v1,
            "signingAddress": signer.address,
        }
        self.submit_bundle(bundle, "bundle_cancelled", signer, hashes, {
            "bundle_uuid": bundle_uuid, "replacement_nonce": nonce_v1,
            "coinbase_tip_wei": tip,
        })
        time.sleep(max(0.2, 1.0 / max(TPS, 1.0)))
        self.submit_cancel(signer, bundle_uuid, signer.next_replacement_nonce(),
                           "bundle_cancelled")

    def scenario_mev_send_bundle(self) -> None:
        """mev_sendBundle, through the local adapter.

        The open-source rbuilder JSON-RPC server registers only
        eth_sendBundle / eth_cancelBundle / eth_sendRawTransaction, so
        mev_sendBundle is translated by the orderflow-shim service. The record
        below stores the *translated* eth_sendBundle body so replay works, plus
        the original mev_sendBundle request for reference.
        """
        signer = self.senders[self.rng.choice([3, 4])]
        priority = self.rng.choice(PRIORITY_TIERS)
        tip = self.rng.randrange(1, 20) * 10 ** 14
        raw1, hash1, _ = self.build_transfer(signer, TEST_ACCOUNTS[5][0], 10 ** 13, priority)
        raw2, hash2, _ = self.build_transfer(signer, BUILDER_COINBASE, tip, priority)

        mev_bundle = {
            "version": "v0.1",
            "inclusion": {
                "block": hex(self.target_block),
                "maxBlock": hex(self.target_block + 2),
            },
            "body": [
                {"tx": raw1, "canRevert": False},
                {"tx": raw2, "canRevert": True},
            ],
            "privacy": {"hints": ["hash"]},
            "metadata": {"signingAddress": signer.address},
        }
        translated = {
            "txs": [raw1, raw2],
            "blockNumber": hex(self.target_block),
            "revertingTxHashes": [hash2],
            "signingAddress": signer.address,
        }
        self.submit_bundle(
            translated, "mev_send_bundle", signer, [hash1, hash2],
            extra={
                "mev_send_bundle_request": mev_bundle,
                "priority_fee_wei": priority,
                "coinbase_tip_wei": tip,
                "note": "sent as mev_sendBundle to the adapter; recorded as the "
                        "equivalent eth_sendBundle body",
            },
            url=self.shim_url,
            method="mev_sendBundle",
            params=[mev_bundle],
        )

    # --- main loop --------------------------------------------------------
    def pick_scenario(self) -> str:
        if self.rng.random() < BUNDLE_RATIO:
            return self.rng.choice([
                "bundle_simple",
                "bundle_simple",
                "bundle_reverting",
                "bundle_replaceable",
                "bundle_cancelled",
                "mev_send_bundle",
            ])
        return self.rng.choice([
            "simple_transfer",
            "simple_transfer",
            "simple_transfer",
            "coinbase_payment",
            "nonce_chain",
            "conflicting",
        ])

    def run(self) -> None:
        self.wait_for_stack()
        interval = 1.0 / max(TPS, 0.01)
        last_refresh = 0.0
        last_report = time.time()

        dispatch = {
            "simple_transfer": self.scenario_simple_transfer,
            "coinbase_payment": self.scenario_coinbase_payment,
            "nonce_chain": self.scenario_nonce_chain,
            "conflicting": self.scenario_conflicting,
            "bundle_simple": self.scenario_bundle_simple,
            "bundle_reverting": self.scenario_bundle_reverting,
            "bundle_replaceable": self.scenario_bundle_replaceable,
            "bundle_cancelled": self.scenario_bundle_cancelled,
            "mev_send_bundle": self.scenario_mev_send_bundle,
        }

        log(COMPONENT, f"starting workload: seed={SEED} tps={TPS} bundle_ratio={BUNDLE_RATIO}")
        while _running:
            start = time.time()
            if start - last_refresh > 1.0:
                self.refresh_chain_state()
                last_refresh = start

            scenario = self.pick_scenario()
            try:
                dispatch[scenario]()
            except requests.RequestException as exc:
                self.errors += 1
                log(COMPONENT, f"WARNING: {scenario} transport error: {exc}")
            except Exception as exc:  # noqa: BLE001
                self.errors += 1
                log(COMPONENT, f"WARNING: {scenario} failed: {exc}")
                # A nonce may now be burnt; resynchronise from the node.
                self._resync_nonces()

            if time.time() - last_report > 30:
                log(COMPONENT,
                    f"submitted={self.submitted} errors={self.errors} "
                    f"target_block={self.target_block} scenarios={self.scenario_counts}")
                last_report = time.time()

            elapsed = time.time() - start
            if elapsed < interval:
                time.sleep(interval - elapsed)

        self.writer.write({
            "kind": "run_footer",
            "timestamp_ms": now_ms(),
            "submitted": self.submitted,
            "errors": self.errors,
            "scenario_counts": self.scenario_counts,
        })
        self.writer.close()
        log(COMPONENT, "stopped")

    def _resync_nonces(self) -> None:
        for sender in self.senders.values():
            try:
                sender.nonce = self.eth.nonce(sender.address, "pending")
            except Exception:  # noqa: BLE001
                pass


def main() -> None:
    if not ENABLED:
        log(COMPONENT, "TXGEN_ENABLED is false; idling")
        while _running:
            time.sleep(5)
        return
    Workload().run()


if __name__ == "__main__":
    main()
