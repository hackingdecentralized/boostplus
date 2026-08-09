#!/usr/bin/env python3
"""mev_sendBundle adapter for the local rbuilder devnet.

WHY THIS SERVICE EXISTS
-----------------------
The open-source rbuilder JSON-RPC order-input server registers exactly three
methods (crates/rbuilder/src/live_builder/order_input/rpc_server.rs):

    eth_sendBundle
    eth_cancelBundle
    eth_sendRawTransaction

`mev_sendBundle` is NOT implemented there, and the public `Order` enum in
rbuilder-primitives has only `Bundle` and `Tx` variants - there is no
ShareBundle type in the open-source tree at the pinned commit. So "rbuilder
receives mev_sendBundle" cannot be satisfied by configuration alone.

This is the smallest reasonable adapter: a stateless proxy that accepts
MEV-Share `mev_sendBundle` v0.1 requests, rewrites them into the equivalent
`eth_sendBundle` request, and forwards everything else to rbuilder untouched.

WHAT IS AND IS NOT TRANSLATED
-----------------------------
translated:
    inclusion.block          -> blockNumber
    body[].tx                -> txs[]
    body[].canRevert == true -> revertingTxHashes[] (keccak256 of the raw tx)
    replacementUuid          -> replacementUuid  (+ replacementNonce, signingAddress)
    validity.refund (single) -> refundPercent / refundRecipient  (bundle v2)

rejected with a JSON-RPC error, because there is no faithful eth_sendBundle
equivalent and silently dropping them would corrupt an experiment:
    body[].hash              (backrunning an unknown transaction)
    body[].bundle            (nested bundles)
    validity.refund with more than one entry

ignored, with the request still forwarded:
    privacy.*                (hints/builders are meaningless on a single-builder
                              devnet)
    inclusion.maxBlock       (rbuilder's RawBundle has no multi-block field;
                              eth_sendBundle targets exactly one block)

Every translation is appended to SHIM_LOG_PATH as JSON Lines so an experiment
can show precisely what rbuilder was handed.
"""

from __future__ import annotations

import json
import os
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import requests
from eth_utils import keccak, to_hex

from common import JsonlWriter, log, now_ms

COMPONENT = "mev-shim"

LISTEN_HOST = os.environ.get("SHIM_LISTEN_HOST", "0.0.0.0")
LISTEN_PORT = int(os.environ.get("SHIM_LISTEN_PORT", "8646"))
RBUILDER_RPC_URL = os.environ.get("RBUILDER_RPC_URL", "http://rbuilder:8645")
LOG_PATH = os.environ.get("SHIM_LOG_PATH", "/experiments/orderflow-shim.jsonl")

# Created lazily so the module stays importable (and unit-testable) outside
# the container, where /experiments does not exist.
_writer: JsonlWriter | None = None
_writer_lock = threading.Lock()


def writer() -> JsonlWriter:
    global _writer
    with _writer_lock:
        if _writer is None:
            _writer = JsonlWriter(
                os.path.dirname(LOG_PATH) or "/experiments",
                os.path.basename(LOG_PATH).removesuffix(".jsonl"),
            )
        return _writer


_session = requests.Session()
_stats_lock = threading.Lock()
_stats = {"mev_sendBundle": 0, "forwarded": 0, "rejected": 0, "errors": 0}


class TranslationError(ValueError):
    """A mev_sendBundle request that has no faithful eth_sendBundle form."""


def _tx_hash(raw_tx: str) -> str:
    raw = bytes.fromhex(raw_tx[2:] if raw_tx.startswith("0x") else raw_tx)
    return to_hex(keccak(raw))


def translate_mev_send_bundle(request: dict) -> dict:
    """MEV-Share v0.1 `mev_sendBundle` param -> `eth_sendBundle` param."""
    version = request.get("version", "v0.1")
    if version not in ("v0.1", "beta-1"):
        raise TranslationError(f"unsupported mev_sendBundle version {version!r}")

    inclusion = request.get("inclusion") or {}
    block = inclusion.get("block")
    if block is None:
        raise TranslationError("inclusion.block is required")

    body = request.get("body") or []
    if not body:
        raise TranslationError("body must contain at least one item")

    txs: list[str] = []
    reverting: list[str] = []
    for index, item in enumerate(body):
        if "bundle" in item:
            raise TranslationError(
                f"body[{index}] is a nested bundle; eth_sendBundle has no equivalent"
            )
        if "hash" in item and "tx" not in item:
            raise TranslationError(
                f"body[{index}] references a transaction by hash; the local devnet has no "
                "MEV-Share hint stream to resolve it against"
            )
        raw = item.get("tx")
        if not raw:
            raise TranslationError(f"body[{index}] has neither tx nor bundle")
        txs.append(raw)
        if item.get("canRevert"):
            reverting.append(_tx_hash(raw))

    bundle: dict = {"txs": txs, "blockNumber": block}
    if reverting:
        bundle["revertingTxHashes"] = reverting

    # Replacement data may appear at the top level or under metadata,
    # depending on the client.
    metadata = request.get("metadata") or {}
    replacement_uuid = request.get("replacementUuid") or metadata.get("replacementUuid")
    replacement_nonce = request.get("replacementNonce") or metadata.get("replacementNonce")
    signing_address = request.get("signingAddress") or metadata.get("signingAddress")

    if signing_address:
        bundle["signingAddress"] = signing_address
    if replacement_uuid:
        # rbuilder's RawBundleMetadata::decode_replacement_data requires all
        # three of uuid, replacementNonce and signingAddress; a partial set is
        # rejected as IncorrectReplacementData.
        if replacement_nonce is None or not signing_address:
            raise TranslationError(
                "replacementUuid requires both replacementNonce and signingAddress"
            )
        bundle["replacementUuid"] = replacement_uuid
        bundle["replacementNonce"] = int(replacement_nonce)

    validity = request.get("validity") or {}
    refunds = validity.get("refund") or []
    if len(refunds) > 1:
        raise TranslationError(
            "validity.refund with more than one entry cannot be expressed as a "
            "single refundPercent/refundRecipient pair"
        )
    if len(refunds) == 1:
        refund = refunds[0]
        percent = refund.get("percent")
        body_index = refund.get("bodyIdx", 0)
        if percent is None:
            raise TranslationError("validity.refund[0].percent is required")
        configs = validity.get("refundConfig") or []
        recipient = configs[0].get("address") if configs else None
        if not recipient:
            raise TranslationError(
                "validity.refund needs a validity.refundConfig[0].address to map to "
                "refundRecipient"
            )
        bundle["version"] = "v2"
        bundle["refundPercent"] = int(percent)
        bundle["refundRecipient"] = recipient
        if 0 <= body_index < len(txs):
            bundle["refundTxHashes"] = [_tx_hash(txs[body_index])]

    return bundle


def forward(method: str, params: list, request_id, headers: dict) -> dict:
    payload = {"jsonrpc": "2.0", "id": request_id, "method": method, "params": params}
    forward_headers = {"Content-Type": "application/json"}
    # Pass the searcher signature through untouched.
    for key in ("X-Flashbots-Signature", "x-flashbots-signature"):
        if key in headers:
            forward_headers["X-Flashbots-Signature"] = headers[key]
            break
    response = _session.post(RBUILDER_RPC_URL, json=payload,
                             headers=forward_headers, timeout=10)
    response.raise_for_status()
    return response.json()


def rpc_error(request_id, code: int, message: str) -> dict:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "boostplus-devnet-mev-shim/1.0"

    def log_message(self, fmt: str, *args) -> None:  # noqa: A003 - stdlib hook
        # Access logs would drown the useful output at a few hundred rps.
        return

    def _respond(self, status: int, payload: dict) -> None:
        raw = json.dumps(payload).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self) -> None:  # noqa: N802 - stdlib hook
        if self.path in ("/healthz", "/health", "/"):
            with _stats_lock:
                payload = {"status": "ok", "upstream": RBUILDER_RPC_URL, "stats": dict(_stats)}
            self._respond(200, payload)
        else:
            self._respond(404, {"error": "not found"})

    def do_POST(self) -> None:  # noqa: N802 - stdlib hook
        length = int(self.headers.get("Content-Length") or 0)
        try:
            request = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError as exc:
            self._respond(400, rpc_error(None, -32700, f"parse error: {exc}"))
            return

        request_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or []

        if method != "mev_sendBundle":
            try:
                result = forward(method, params, request_id, dict(self.headers))
                with _stats_lock:
                    _stats["forwarded"] += 1
                self._respond(200, result)
            except Exception as exc:  # noqa: BLE001
                with _stats_lock:
                    _stats["errors"] += 1
                self._respond(502, rpc_error(request_id, -32000, f"upstream error: {exc}"))
            return

        with _stats_lock:
            _stats["mev_sendBundle"] += 1

        if not params or not isinstance(params[0], dict):
            self._respond(200, rpc_error(request_id, -32602,
                                         "mev_sendBundle expects one object parameter"))
            return

        try:
            bundle = translate_mev_send_bundle(params[0])
        except TranslationError as exc:
            with _stats_lock:
                _stats["rejected"] += 1
            writer().write({
                "kind": "mev_send_bundle_rejected",
                "timestamp_ms": now_ms(),
                "reason": str(exc),
                "request": params[0],
            })
            log(COMPONENT, f"rejected mev_sendBundle: {exc}")
            self._respond(200, rpc_error(request_id, -32602, f"mev_sendBundle: {exc}"))
            return

        try:
            result = forward("eth_sendBundle", [bundle], request_id, dict(self.headers))
        except Exception as exc:  # noqa: BLE001
            with _stats_lock:
                _stats["errors"] += 1
            self._respond(502, rpc_error(request_id, -32000, f"upstream error: {exc}"))
            return

        writer().write({
            "kind": "mev_send_bundle_translated",
            "timestamp_ms": now_ms(),
            "mev_send_bundle": params[0],
            "eth_send_bundle": bundle,
            "upstream_response": result,
        })
        self._respond(200, result)


def main() -> None:
    server = ThreadingHTTPServer((LISTEN_HOST, LISTEN_PORT), Handler)
    server.daemon_threads = True

    def shutdown(_signum, _frame):  # noqa: ANN001
        log(COMPONENT, "shutting down")
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, shutdown)
    signal.signal(signal.SIGINT, shutdown)

    log(COMPONENT, f"listening on {LISTEN_HOST}:{LISTEN_PORT}, forwarding to {RBUILDER_RPC_URL}")
    log(COMPONENT, f"translation log: {writer().path}")
    server.serve_forever()


if __name__ == "__main__":
    main()
