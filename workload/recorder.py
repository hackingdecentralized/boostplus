#!/usr/bin/env python3
"""Per-slot experiment recorder for the local rbuilder devnet.

Writes one JSON Lines record per slot to RECORDER_OUTPUT_DIR, joining five
independent sources:

  1. Lighthouse SSE (`payload_attributes`, `head`)
       -> slot, parent block number/hash, payload timestamp, fee recipient
  2. the local relay data API
       -> every builder submission received, and the payload delivered to the
          proposer
  3. the local reth node
       -> the block that actually landed: hash, gas, transaction hashes
  4. rbuilder's decoded order-flow traces (see trace-decoder service)
       -> orders received, arrival timestamps, tx hashes, bundle ids,
          replacement/cancellation events, simulated profit and gas
  5. rbuilder's own log
       -> which building algorithm produced the bid, and the bid value

HONESTY NOTES
-------------
* Fields that a source did not provide are emitted as null rather than being
  guessed. `sources` on each record says which of the five actually
  contributed.
* The order-flow trace parser reads the *text* rendering produced by
  rbuilder's `orderflow-report-decoder`, which is Rust `{:?}` output, not a
  stable format. Parsing is best-effort; `trace_file` always points at the raw
  text so nothing is lost, and `trace_parse_errors` counts lines that did not
  match.
* Traces contain transaction HASHES and simulation summaries only - never
  signed transactions. Replay input comes from the workload generator's own
  records, not from here.
"""

from __future__ import annotations

import json
import os
import pathlib
import re
import signal
import threading
import time
from collections import defaultdict

import requests

from common import JsonlWriter, Rpc, log, now_ms

COMPONENT = "recorder"

BEACON_URL = os.environ.get("BEACON_URL", "http://lighthouse-bn:5052").rstrip("/")
ETH_RPC_URL = os.environ.get("ETH_RPC_URL", "http://reth:8545")
RELAY_URL = os.environ.get("RELAY_URL", "http://relay-api:9062").rstrip("/")
RBUILDER_TELEMETRY_URL = os.environ.get("RBUILDER_TELEMETRY_URL", "http://rbuilder:6060").rstrip("/")
OUTPUT_DIR = os.environ.get("RECORDER_OUTPUT_DIR", "/experiments/slots")
DECODED_TRACE_DIR = os.environ.get("RBUILDER_DECODED_TRACE_DIR", "/experiments/traces")
WORKLOAD_DIR = os.environ.get("WORKLOAD_DIR", "/experiments/workload")
RBUILDER_LOG = os.environ.get("RBUILDER_LOG", "/logs/rbuilder.log")

# A slot is finalised into a record once the head has moved this many slots past it.
SETTLE_SLOTS = int(os.environ.get("RECORDER_SETTLE_SLOTS", "3"))

_running = True


def _stop(_signum, _frame):  # noqa: ANN001
    global _running
    _running = False
    log(COMPONENT, "shutdown requested")


signal.signal(signal.SIGTERM, _stop)
signal.signal(signal.SIGINT, _stop)


# =============================================================================
# Lighthouse SSE
# =============================================================================
class BeaconEvents(threading.Thread):
    """Consume payload_attributes and head events from the beacon node."""

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.payload_attributes: dict[int, dict] = {}
        self.heads: dict[int, dict] = {}
        self.head_slot = 0

    def run(self) -> None:
        url = f"{BEACON_URL}/eth/v1/events?topics=payload_attributes,head"
        while _running:
            try:
                with requests.get(url, stream=True, timeout=(10, None),
                                  headers={"Accept": "text/event-stream"}) as response:
                    response.raise_for_status()
                    log(COMPONENT, f"subscribed to {url}")
                    event_name = None
                    for raw_line in response.iter_lines(decode_unicode=True):
                        if not _running:
                            return
                        if raw_line is None:
                            continue
                        line = raw_line.strip()
                        if not line:
                            event_name = None
                            continue
                        if line.startswith("event:"):
                            event_name = line.split(":", 1)[1].strip()
                        elif line.startswith("data:"):
                            payload = line.split(":", 1)[1].strip()
                            try:
                                data = json.loads(payload)
                            except json.JSONDecodeError:
                                continue
                            self._handle(event_name, data)
            except Exception as exc:  # noqa: BLE001 - reconnect loop
                if _running:
                    log(COMPONENT, f"SSE disconnected ({exc}); reconnecting in 2s")
                    time.sleep(2)

    def _handle(self, event_name: str | None, data: dict) -> None:
        received_ms = now_ms()
        if event_name == "payload_attributes":
            inner = data.get("data", data)
            try:
                slot = int(inner["proposal_slot"])
            except (KeyError, TypeError, ValueError):
                return
            with self.lock:
                # Lighthouse re-emits attributes for the same slot; keep the
                # first observation (that is when rbuilder started building)
                # and refresh the payload body.
                existing = self.payload_attributes.get(slot)
                first_seen = existing["received_ms"] if existing else received_ms
                self.payload_attributes[slot] = {
                    "received_ms": first_seen,
                    "last_seen_ms": received_ms,
                    "event_count": (existing["event_count"] + 1) if existing else 1,
                    "proposal_slot": slot,
                    "parent_block_number": _maybe_int(inner.get("parent_block_number")),
                    "parent_block_hash": inner.get("parent_block_hash"),
                    "parent_block_root": inner.get("parent_block_root"),
                    "proposer_index": _maybe_int(inner.get("proposer_index")),
                    "payload_attributes": inner.get("payload_attributes"),
                }
                self.head_slot = max(self.head_slot, slot)
        elif event_name == "head":
            try:
                slot = int(data["slot"])
            except (KeyError, TypeError, ValueError):
                return
            with self.lock:
                self.heads[slot] = {
                    "received_ms": received_ms,
                    "block": data.get("block"),
                    "state": data.get("state"),
                    "execution_optimistic": data.get("execution_optimistic"),
                }
                self.head_slot = max(self.head_slot, slot)

    def snapshot(self) -> tuple[int, dict[int, dict], dict[int, dict]]:
        with self.lock:
            return self.head_slot, dict(self.payload_attributes), dict(self.heads)

    def forget(self, slot: int) -> None:
        with self.lock:
            self.payload_attributes.pop(slot, None)
            self.heads.pop(slot, None)


def _maybe_int(value) -> int | None:  # noqa: ANN001
    if value is None:
        return None
    try:
        return int(value, 16) if isinstance(value, str) and value.startswith("0x") else int(value)
    except (TypeError, ValueError):
        return None


# =============================================================================
# rbuilder log tailer: which algorithm produced which bid
# =============================================================================
BID_PATTERNS = {
    "builder_name": re.compile(r'builder_name="([^"]+)"'),
    "bid_value_eth": re.compile(r"\bbid_value=([0-9]+\.?[0-9]*)"),
    "true_bid_value_eth": re.compile(r"\btrue_bid_value=([0-9]+\.?[0-9]*)"),
    "block": re.compile(r"\bblock=([0-9]+)"),
    "slot": re.compile(r"\bslot=([0-9]+)"),
    "block_hash": re.compile(r"\bhash=(0x[0-9a-fA-F]{64})"),
    "gas": re.compile(r"\bgas=([0-9]+)"),
    "txs": re.compile(r"\btxs=([0-9]+)"),
}


class RbuilderLogTailer(threading.Thread):
    """Follow /logs/rbuilder.log and extract the `bid` spans.

    rbuilder emits an `info_span!("bid", ...)` on every relay submission
    carrying builder_name, bid_value, block, slot, hash and gas
    (live_builder/block_output/relay_submit.rs). That span is the only place
    the *selected building algorithm* is reported, so it is scraped here
    rather than guessed.
    """

    def __init__(self) -> None:
        super().__init__(daemon=True)
        self.lock = threading.Lock()
        self.bids_by_slot: dict[int, list[dict]] = defaultdict(list)

    def run(self) -> None:
        while _running:
            try:
                if not os.path.exists(RBUILDER_LOG):
                    time.sleep(2)
                    continue
                with open(RBUILDER_LOG, "r", encoding="utf-8", errors="replace") as handle:
                    handle.seek(0, os.SEEK_END)
                    log(COMPONENT, f"tailing {RBUILDER_LOG}")
                    while _running:
                        line = handle.readline()
                        if not line:
                            time.sleep(0.25)
                            continue
                        if "builder_name=" not in line:
                            continue
                        self._parse(line)
            except Exception as exc:  # noqa: BLE001 - retry loop
                if _running:
                    log(COMPONENT, f"log tailer error ({exc}); retrying in 2s")
                    time.sleep(2)

    def _parse(self, line: str) -> None:
        parsed: dict = {"observed_ms": now_ms()}
        for key, pattern in BID_PATTERNS.items():
            match = pattern.search(line)
            if match:
                parsed[key] = match.group(1)
        slot = _maybe_int(parsed.get("slot"))
        if slot is None:
            return
        for numeric in ("slot", "block", "gas", "txs"):
            if numeric in parsed:
                parsed[numeric] = _maybe_int(parsed[numeric])
        for decimal in ("bid_value_eth", "true_bid_value_eth"):
            if decimal in parsed:
                try:
                    parsed[decimal] = float(parsed[decimal])
                except ValueError:
                    pass
        with self.lock:
            self.bids_by_slot[slot].append(parsed)

    def take(self, slot: int) -> list[dict]:
        with self.lock:
            return self.bids_by_slot.pop(slot, [])

    def prune(self, before_slot: int) -> None:
        with self.lock:
            for slot in [s for s in self.bids_by_slot if s < before_slot]:
                self.bids_by_slot.pop(slot, None)


# =============================================================================
# Order-flow trace parsing
# =============================================================================
INSERT_RE = re.compile(
    r"InsertOrder\(InsertOrderData\s*\{\s*order_id:\s*(?P<order_id>[^,]+?),"
    r"\s*replacement_key_and_sequence_number:\s*(?P<repl>None|Some\(.*?\)\)),"
    r"\s*tx_hashes:\s*\[(?P<hashes>[^\]]*)\]"
)
REMOVE_RE = re.compile(r"RemoveBundle\((?P<body>.+?)\),\s*timestamp")
REPLACEMENT_ID_RE = re.compile(r"id:\s*(?P<id>[0-9a-fA-F-]{36})")
SEQUENCE_RE = re.compile(r"sequence_number:\s*(?P<seq>\d+)")
# `full_profit` / `non_mempool_profit` are alloy U256 values rendered with
# Rust's `{:?}`. Depending on the alloy/ruint version that is either a plain
# decimal or a `0x..._U256` form, so accept both and normalise in _parse_uint.
SIM_RE = re.compile(
    r"SimulatedOrder\(SimulatedOrderData\s*\{\s*order_id:\s*(?P<order_id>[^,]+?),"
    r".*?simulation_time:\s*(?P<sim_time>[^,]+?),"
    r"\s*full_profit:\s*(?P<full_profit>[0-9a-fA-FxX_]+(?:_U\d+)?),"
    r"\s*non_mempool_profit:\s*(?P<non_mempool_profit>[0-9a-fA-FxX_]+(?:_U\d+)?),"
    r"\s*gas_used:\s*(?P<gas_used>[0-9_]+)"
)


def _parse_uint(raw: str) -> int | None:
    """Parse a Rust-Debug-rendered unsigned integer.

    Handles `123`, `1_000`, `0x7b`, and ruint's `0x7b_U256` / `123_U256`.
    Returns None rather than guessing when the shape is unrecognised.
    """
    token = raw.strip()
    token = re.sub(r"_U\d+$", "", token)
    token = token.replace("_", "")
    try:
        if token.lower().startswith("0x"):
            return int(token, 16)
        return int(token, 10)
    except ValueError:
        return None
CANCEL_RE = re.compile(r"CancellationSent\((?P<order_id>.+?)\),\s*timestamp")
TIMESTAMP_RE = re.compile(r"timestamp:\s*(?P<ts>\S.*?)\s*\}\s*$")
HASH_RE = re.compile(r"0x[0-9a-fA-F]{64}")


def parse_trace_file(path: pathlib.Path) -> dict:
    """Best-effort parse of `orderflow-report-decoder` output.

    The decoder prints Rust `{:?}` output, which is not a stable interface.
    Anything that does not match is counted, never silently dropped.
    """
    orders: list[dict] = []
    simulations: list[dict] = []
    removals: list[dict] = []
    cancellations: list[dict] = []
    errors = 0

    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return {"available": False}

    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        timestamp_match = TIMESTAMP_RE.search(line)
        timestamp = timestamp_match.group("ts") if timestamp_match else None

        if line.startswith("ReplaceableOrderEvent"):
            match = INSERT_RE.search(line)
            if match:
                orders.append({
                    "order_id": match.group("order_id").strip(),
                    "replacement": None if match.group("repl") == "None"
                                   else match.group("repl"),
                    "tx_hashes": HASH_RE.findall(match.group("hashes")),
                    "arrival_timestamp": timestamp,
                })
                continue
            match = REMOVE_RE.search(line)
            if match:
                body = match.group("body").strip()
                uuid_match = REPLACEMENT_ID_RE.search(body)
                seq_match = SEQUENCE_RE.search(body)
                removals.append({
                    "bundle_uuid": uuid_match.group("id") if uuid_match else None,
                    "sequence_number": int(seq_match.group("seq")) if seq_match else None,
                    "replacement_data": body,
                    "timestamp": timestamp,
                })
                continue
            errors += 1
        elif line.startswith("SimulationEvent"):
            match = SIM_RE.search(line)
            if match:
                simulations.append({
                    "order_id": match.group("order_id").strip(),
                    "simulation_time": match.group("sim_time").strip(),
                    "simulated_profit_wei": _parse_uint(match.group("full_profit")),
                    "simulated_non_mempool_profit_wei":
                        _parse_uint(match.group("non_mempool_profit")),
                    "simulated_gas_used": _parse_uint(match.group("gas_used")),
                    "timestamp": timestamp,
                })
                continue
            match = CANCEL_RE.search(line)
            if match:
                cancellations.append({"order_id": match.group("order_id").strip(),
                                      "timestamp": timestamp})
                continue
            errors += 1
        elif line.isdigit():
            # The decoder's first line is the simulation-event count.
            continue
        else:
            errors += 1

    return {
        "available": True,
        "orders_received": orders,
        "simulations": simulations,
        "bundle_removals": removals,
        "cancellations": cancellations,
        "parse_errors": errors,
    }


def find_trace_file(block_number: int, parent_hash: str | None) -> pathlib.Path | None:
    directory = pathlib.Path(DECODED_TRACE_DIR)
    if not directory.is_dir():
        return None
    if parent_hash:
        exact = directory / f"{block_number}-{parent_hash}.txt"
        if exact.exists():
            return exact
    matches = sorted(directory.glob(f"{block_number}-*.txt"))
    return matches[0] if matches else None


# =============================================================================
# Workload index (tx hash / bundle uuid -> scenario)
# =============================================================================
class WorkloadIndex:
    def __init__(self) -> None:
        self.by_tx: dict[str, dict] = {}
        self.by_uuid: dict[str, list[dict]] = defaultdict(list)
        self._offsets: dict[str, int] = {}
        self._lock = threading.Lock()

    def refresh(self) -> None:
        directory = pathlib.Path(WORKLOAD_DIR)
        if not directory.is_dir():
            return
        for path in sorted(directory.glob("*.jsonl")):
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    handle.seek(self._offsets.get(str(path), 0))
                    for line in handle:
                        line = line.strip()
                        if not line:
                            continue
                        try:
                            record = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        self._index(record)
                    self._offsets[str(path)] = handle.tell()
            except OSError:
                continue

    def _index(self, record: dict) -> None:
        kind = record.get("kind")
        summary = {
            "scenario": record.get("scenario"),
            "kind": kind,
            "submitted_ms": record.get("timestamp_ms"),
            "target_block": record.get("target_block"),
        }
        with self._lock:
            if kind == "tx" and record.get("tx_hash"):
                self.by_tx[record["tx_hash"].lower()] = summary
            elif kind == "bundle":
                summary["bundle_uuid"] = record.get("bundle_uuid") \
                    or (record.get("bundle") or {}).get("replacementUuid")
                for tx_hash in record.get("tx_hashes") or []:
                    self.by_tx[tx_hash.lower()] = dict(summary)
                if summary["bundle_uuid"]:
                    self.by_uuid[summary["bundle_uuid"]].append(summary)
            elif kind == "cancel" and record.get("uuid"):
                self.by_uuid[record["uuid"]].append(summary)

    def lookup_txs(self, tx_hashes: list[str]) -> dict[str, dict | None]:
        with self._lock:
            return {h: self.by_tx.get(h.lower()) for h in tx_hashes}


# =============================================================================
# Relay + chain queries
# =============================================================================
def relay_get(path: str, params: dict) -> list | dict | None:
    try:
        response = requests.get(f"{RELAY_URL}{path}", params=params, timeout=8)
        if response.status_code != 200:
            return None
        return response.json()
    except Exception:  # noqa: BLE001
        return None


def scrape_rbuilder_metrics(keys: tuple[str, ...]) -> dict:
    try:
        response = requests.get(f"{RBUILDER_TELEMETRY_URL}/debug/metrics/prometheus", timeout=5)
        if response.status_code != 200:
            return {}
    except Exception:  # noqa: BLE001
        return {}
    out: dict[str, float] = {}
    for line in response.text.splitlines():
        if line.startswith("#") or not line.strip():
            continue
        name = line.split("{", 1)[0].split(" ", 1)[0]
        if name in keys:
            try:
                out[line.rsplit(" ", 1)[0]] = float(line.rsplit(" ", 1)[1])
            except (IndexError, ValueError):
                continue
    return out


METRIC_KEYS = (
    "rbuilder_block_built_count",
    "rbuilder_relay_submit_count",
    "rbuilder_relay_submit_error_count",
    "rbuilder_order_input_rpc_errors",
    "rbuilder_simulated_orders",
)


# =============================================================================
# Main
# =============================================================================
def build_record(slot: int, attributes: dict | None, head: dict | None,
                 eth: Rpc, index: WorkloadIndex, bids: list[dict]) -> dict:
    sources: list[str] = []
    record: dict = {
        "kind": "slot",
        "recorded_ms": now_ms(),
        "slot": slot,
        "sources": sources,
    }

    parent_hash = None
    block_number = None
    if attributes:
        sources.append("beacon_sse")
        parent_hash = attributes.get("parent_block_hash")
        parent_number = attributes.get("parent_block_number")
        block_number = (parent_number + 1) if parent_number is not None else None
        payload_attributes = attributes.get("payload_attributes") or {}
        record.update({
            "parent_block_number": parent_number,
            "parent_block_hash": parent_hash,
            "block_number": block_number,
            "proposer_index": attributes.get("proposer_index"),
            "payload_attributes_first_seen_ms": attributes.get("received_ms"),
            "payload_attributes_event_count": attributes.get("event_count"),
            "payload_timestamp": _maybe_int(payload_attributes.get("timestamp")),
            "suggested_fee_recipient": payload_attributes.get("suggested_fee_recipient"),
            "prev_randao": payload_attributes.get("prev_randao"),
        })

    if head:
        sources.append("beacon_head")
        record["beacon_block_root"] = head.get("block")
        record["head_seen_ms"] = head.get("received_ms")

    # --- relay -------------------------------------------------------------
    received = relay_get("/relay/v1/data/bidtraces/builder_blocks_received", {"slot": slot})
    delivered = relay_get("/relay/v1/data/bidtraces/proposer_payload_delivered", {"slot": slot})
    if received is not None or delivered is not None:
        sources.append("relay_data_api")
    record["relay_builder_blocks_received"] = received or []
    record["relay_proposer_payload_delivered"] = delivered or []
    record["relay_submission_count"] = len(received or [])

    if delivered:
        winner = delivered[0]
        record["delivered_block_hash"] = winner.get("block_hash")
        record["delivered_value_wei"] = winner.get("value")
        record["delivered_builder_pubkey"] = winner.get("builder_pubkey")
        record["delivered_num_tx"] = winner.get("num_tx")
        if block_number is None:
            block_number = _maybe_int(winner.get("block_number"))
            record["block_number"] = block_number
    else:
        record["delivered_block_hash"] = None
        record["delivered_value_wei"] = None
        record["delivered_builder_pubkey"] = None
        record["delivered_num_tx"] = None

    # --- rbuilder bid spans -------------------------------------------------
    if bids:
        sources.append("rbuilder_log")
        record["rbuilder_bids"] = bids
        best = max(bids, key=lambda b: b.get("bid_value_eth") or 0.0)
        record["selected_builder_algorithm"] = best.get("builder_name")
        record["candidate_block_value_eth"] = best.get("bid_value_eth")
        record["candidate_true_block_value_eth"] = best.get("true_bid_value_eth")
        record["algorithms_that_bid"] = sorted({
            b.get("builder_name") for b in bids if b.get("builder_name")
        })
    else:
        record["rbuilder_bids"] = []
        record["selected_builder_algorithm"] = None
        record["candidate_block_value_eth"] = None
        record["algorithms_that_bid"] = []

    # --- landed block -------------------------------------------------------
    record["onchain"] = None
    if block_number is not None:
        try:
            block = eth.get_block(block_number, True)
        except Exception:  # noqa: BLE001
            block = None
        if block:
            sources.append("execution_node")
            tx_hashes = [t["hash"] for t in block.get("transactions", [])
                         if isinstance(t, dict) and "hash" in t]
            record["onchain"] = {
                "block_hash": block.get("hash"),
                "parent_hash": block.get("parentHash"),
                "fee_recipient": block.get("miner"),
                "gas_used": _maybe_int(block.get("gasUsed")),
                "gas_limit": _maybe_int(block.get("gasLimit")),
                "base_fee_per_gas": _maybe_int(block.get("baseFeePerGas")),
                "timestamp": _maybe_int(block.get("timestamp")),
                "extra_data": block.get("extraData"),
                "transaction_count": len(tx_hashes),
                "transaction_hashes": tx_hashes,
            }
            record["built_by_rbuilder"] = (
                record.get("delivered_block_hash") is not None
                and record["delivered_block_hash"] == block.get("hash")
            )
            index.refresh()
            matched = index.lookup_txs(tx_hashes)
            record["included_workload_orders"] = {
                h: info for h, info in matched.items() if info is not None
            }
            record["included_workload_order_count"] = len(record["included_workload_orders"])
            if parent_hash is None:
                parent_hash = block.get("parentHash")

    # --- order-flow trace ---------------------------------------------------
    record["trace"] = {"available": False}
    if block_number is not None:
        trace_path = find_trace_file(block_number, parent_hash)
        if trace_path:
            sources.append("orderflow_trace")
            parsed = parse_trace_file(trace_path)
            parsed["trace_file"] = str(trace_path)
            parsed["note"] = (
                "order ids, bundle replacement keys, transaction hashes and "
                "simulation summaries only - no signed transactions"
            )
            record["trace"] = parsed
            record["orders_received_count"] = len(parsed.get("orders_received", []))
            record["simulated_order_count"] = len(parsed.get("simulations", []))

    record["rbuilder_metrics"] = scrape_rbuilder_metrics(METRIC_KEYS)
    return record


def main() -> None:
    log(COMPONENT, f"beacon={BEACON_URL} relay={RELAY_URL} eth={ETH_RPC_URL}")
    eth = Rpc(ETH_RPC_URL, name="reth")
    eth.wait_ready("reth JSON-RPC")

    writer = JsonlWriter(OUTPUT_DIR, "slots")
    events = BeaconEvents()
    events.start()
    tailer = RbuilderLogTailer()
    tailer.start()
    index = WorkloadIndex()

    writer.write({
        "kind": "recorder_header",
        "timestamp_ms": now_ms(),
        "beacon_url": BEACON_URL,
        "relay_url": RELAY_URL,
        "eth_rpc_url": ETH_RPC_URL,
        "decoded_trace_dir": DECODED_TRACE_DIR,
        "settle_slots": SETTLE_SLOTS,
        "fields_note": "null means the source did not provide the value; nothing is inferred",
    })

    written: set[int] = set()
    while _running:
        head_slot, attributes_by_slot, heads_by_slot = events.snapshot()
        candidates = sorted(set(attributes_by_slot) | set(heads_by_slot))
        for slot in candidates:
            if slot in written:
                continue
            if head_slot - slot < SETTLE_SLOTS:
                continue
            try:
                record = build_record(
                    slot,
                    attributes_by_slot.get(slot),
                    heads_by_slot.get(slot),
                    eth,
                    index,
                    tailer.take(slot),
                )
                writer.write(record)
                written.add(slot)
                events.forget(slot)
                log(COMPONENT,
                    f"slot {slot}: block={record.get('block_number')} "
                    f"algo={record.get('selected_builder_algorithm')} "
                    f"bids={record.get('relay_submission_count')} "
                    f"delivered={'yes' if record.get('delivered_block_hash') else 'no'} "
                    f"orders={record.get('orders_received_count')}")
            except Exception as exc:  # noqa: BLE001
                log(COMPONENT, f"WARNING: failed to record slot {slot}: {exc}")
                written.add(slot)

        tailer.prune(head_slot - 64)
        if len(written) > 4096:
            written = {s for s in written if s > head_slot - 2048}
        time.sleep(1)

    writer.close()
    log(COMPONENT, "stopped")


if __name__ == "__main__":
    main()
