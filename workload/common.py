"""Shared helpers for the local devnet workload tooling.

TEST-ONLY: every private key in this module is a published Anvil/Hardhat test
key. They exist in public documentation and must never be used on a network
that holds value.
"""

from __future__ import annotations

import json
import os
import pathlib
import sys
import threading
import time
from typing import Any, Iterable

import requests
from eth_account import Account
from eth_utils import keccak, to_checksum_address, to_hex

# =============================================================================
# Well-known TEST-ONLY accounts
# =============================================================================
# Derived from the canonical Hardhat/Anvil mnemonic
#   "test test test test test test test test test test test junk"
# at m/44'/60'/0'/0/{0..9}. Addresses verified against `cast wallet address`.
#
# Index 0 is rbuilder's coinbase; the workload never sends from it so that its
# balance only moves through builder payouts.
TEST_ACCOUNTS: list[tuple[str, str]] = [
    ("0xf39Fd6e51aad88F6F4ce6aB8827279cffFb92266",
     "0xac0974bec39a17e36ba4a6b4d238ff944bacb478cbed5efcae784d7bf4f2ff80"),
    ("0x70997970C51812dc3A010C7d01b50e0d17dc79C8",
     "0x59c6995e998f97a5a0044966f0945389dc9e86dae88c7a8412f4603b6b78690d"),
    ("0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC",
     "0x5de4111afa1a4b94908f83103eb1f1706367c2e68ca870fc3fb9a804cdab365a"),
    ("0x90F79bf6EB2c4f870365E785982E1f101E93b906",
     "0x7c852118294e51e653712a81e05800f419141751be58f605c371e15141b007a6"),
    ("0x15d34AAf54267DB7D7c367839AAf71A00a2C6A65",
     "0x47e179ec197488593b187f80a00eb0da91f1b9d0b13f8733639f19c30a34926a"),
    ("0x9965507D1a55bcC2695C58ba16FB37d819B0A4dc",
     "0x8b3a350cf5c34c9194ca85829a2df0ec3153be0318b5e2d3348e872092edffba"),
    ("0x976EA74026E726554dB657fA54763abd0C3a0aa9",
     "0x92db14e403b83dfe3df233f83dfa3a0d7096f21ca9b0d6d6b8d88b2b4ec1564e"),
    ("0x14dC79964da2C08b23698B3D3cc7Ca32193d9955",
     "0x4bbbf85ce3377467afe5d46f804f221813b2bb87f24d81f60f1fcdbf7cbf4356"),
    ("0x23618e81E3f5cdF7f54C3d65f7FBc0aBf5B21E8f",
     "0xdbda1821b80551c9d65939329250298aa3472ba22feea921c0cf5d620ea67b97"),
    ("0xa0Ee7A142d267C1f36714E4a8F75612F20a79720",
     "0x2a871d0798f97d79848a013d4936a73bf4cc922c825d33c1cf7073dff6d409c6"),
]

WEI = 10 ** 18
GWEI = 10 ** 9


def log(component: str, message: str) -> None:
    # stderr, not stdout: send.py and the other one-shot tools print a JSON
    # document on stdout that callers pipe straight into jq. A diagnostic line
    # such as "[jsonl] writing ..." on stdout makes that jq fail with
    #     parse error: Invalid numeric literal at line 1, column 7
    # Docker captures stderr in `docker compose logs` exactly like stdout, so
    # the long-running services (txgen, recorder, mev_shim) are unaffected.
    print(f"[{component}] {message}", file=sys.stderr, flush=True)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


def now_ms() -> int:
    return int(time.time() * 1000)


# =============================================================================
# Minimal JSON-RPC client
# =============================================================================
class RpcError(RuntimeError):
    def __init__(self, method: str, payload: Any):
        super().__init__(f"{method} failed: {payload}")
        self.method = method
        self.payload = payload


class Rpc:
    """Tiny JSON-RPC client. No web3 dependency, no public endpoints."""

    def __init__(self, url: str, timeout: float = 10.0, name: str | None = None):
        self.url = url.rstrip("/")
        self.timeout = timeout
        self.name = name or url
        self._id = 0
        self._lock = threading.Lock()
        self._session = requests.Session()

    def call(self, method: str, params: list | None = None, raise_on_error: bool = True) -> Any:
        with self._lock:
            self._id += 1
            rid = self._id
        body = {"jsonrpc": "2.0", "id": rid, "method": method, "params": params or []}
        response = self._session.post(self.url, json=body, timeout=self.timeout)
        response.raise_for_status()
        data = response.json()
        if "error" in data and data["error"] is not None:
            if raise_on_error:
                raise RpcError(method, data["error"])
            return data
        return data.get("result")

    # --- convenience -------------------------------------------------------
    def chain_id(self) -> int:
        return int(self.call("eth_chainId"), 16)

    def block_number(self) -> int:
        return int(self.call("eth_blockNumber"), 16)

    def nonce(self, address: str, tag: str = "pending") -> int:
        return int(self.call("eth_getTransactionCount", [address, tag]), 16)

    def balance(self, address: str, tag: str = "latest") -> int:
        return int(self.call("eth_getBalance", [address, tag]), 16)

    def base_fee(self) -> int:
        block = self.call("eth_getBlockByNumber", ["latest", False])
        return int(block.get("baseFeePerGas") or "0x0", 16)

    def get_block(self, number: int | str, full: bool = False) -> dict | None:
        tag = number if isinstance(number, str) else hex(number)
        return self.call("eth_getBlockByNumber", [tag, full])

    def receipt(self, tx_hash: str) -> dict | None:
        return self.call("eth_getTransactionReceipt", [tx_hash])

    def wait_ready(self, what: str, attempts: int = 300, delay: float = 1.0) -> None:
        last = None
        for _ in range(attempts):
            try:
                self.call("eth_chainId")
                log("wait", f"{what} is up at {self.url}")
                return
            except Exception as exc:  # noqa: BLE001 - startup polling
                last = exc
                time.sleep(delay)
        raise RuntimeError(f"{what} never became ready at {self.url}: {last}")


def wait_for_http(url: str, what: str, attempts: int = 300, delay: float = 1.0) -> None:
    last = None
    for _ in range(attempts):
        try:
            response = requests.get(url, timeout=5)
            if response.status_code < 500:
                log("wait", f"{what} is up at {url}")
                return
            last = f"HTTP {response.status_code}"
        except Exception as exc:  # noqa: BLE001 - startup polling
            last = exc
        time.sleep(delay)
    raise RuntimeError(f"{what} never became ready at {url}: {last}")


# =============================================================================
# JSON Lines writer
# =============================================================================
class JsonlWriter:
    """Append-only JSON Lines sink with a bounded number of rotated files."""

    def __init__(self, directory: str, prefix: str, max_records_per_file: int = 20000):
        self.directory = pathlib.Path(directory)
        self.directory.mkdir(parents=True, exist_ok=True)
        self.prefix = prefix
        self.max_records_per_file = max_records_per_file
        self._lock = threading.Lock()
        self._count = 0
        self._index = 0
        self._path = self._next_path()
        self._fh = open(self._path, "a", encoding="utf-8")
        log("jsonl", f"writing {self._path}")

    def _next_path(self) -> pathlib.Path:
        # Wall-clock-free naming keeps output deterministic per run directory;
        # the run header record carries the real start time.
        return self.directory / f"{self.prefix}-{self._index:04d}.jsonl"

    def write(self, record: dict) -> None:
        line = json.dumps(record, separators=(",", ":"), sort_keys=True, default=str)
        with self._lock:
            self._fh.write(line + "\n")
            self._fh.flush()
            os.fsync(self._fh.fileno())
            self._count += 1
            if self._count >= self.max_records_per_file:
                self._fh.close()
                self._count = 0
                self._index += 1
                self._path = self._next_path()
                self._fh = open(self._path, "a", encoding="utf-8")
                log("jsonl", f"rotated to {self._path}")

    @property
    def path(self) -> pathlib.Path:
        return self._path

    def close(self) -> None:
        with self._lock:
            try:
                self._fh.close()
            except Exception:  # noqa: BLE001
                pass


# =============================================================================
# Transaction helpers
# =============================================================================
def tx_hash_of_raw(raw_tx: str | bytes) -> str:
    """Transaction hash == keccak256 of the canonical encoding, for both legacy
    and typed (EIP-2718) transactions."""
    if isinstance(raw_tx, str):
        raw = bytes.fromhex(raw_tx[2:] if raw_tx.startswith("0x") else raw_tx)
    else:
        raw = raw_tx
    return to_hex(keccak(raw))


def sign_tx(private_key: str, tx: dict) -> tuple[str, str]:
    """Sign a transaction dict; return (raw_tx_hex, tx_hash_hex)."""
    signed = Account.from_key(private_key).sign_transaction(tx)
    raw = to_hex(signed.raw_transaction)
    return raw, to_hex(signed.hash)


def flashbots_signature(private_key: str, body: str) -> str:
    """`X-Flashbots-Signature` header value.

    rbuilder's open-source JSON-RPC server does not verify this header, but
    sending it keeps the traffic shaped like a real searcher's and makes the
    setup usable against builders that do check it.
    """
    from eth_account.messages import encode_defunct

    account = Account.from_key(private_key)
    message = encode_defunct(text=to_hex(keccak(text=body)))
    signature = Account.sign_message(message, private_key)
    return f"{account.address}:{to_hex(signature.signature)}"


def post_jsonrpc(url: str, method: str, params: list, signer_key: str | None = None,
                 timeout: float = 10.0) -> dict:
    """POST a JSON-RPC request, optionally with an X-Flashbots-Signature."""
    body = {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}
    payload = json.dumps(body, separators=(",", ":"))
    headers = {"Content-Type": "application/json"}
    if signer_key:
        headers["X-Flashbots-Signature"] = flashbots_signature(signer_key, payload)
    response = requests.post(url, data=payload, headers=headers, timeout=timeout)
    response.raise_for_status()
    return response.json()


# =============================================================================
# Deterministic revert payload
# =============================================================================
# Contract-creation transaction whose init code is PUSH1 0x00 PUSH1 0x00 REVERT.
# It always reverts, deterministically, without needing any contract deployed
# in genesis. Used to build "bundle with an allowed reverting transaction".
REVERT_INITCODE = "0x60006000fd"


def eprint(*args: Iterable[Any]) -> None:
    print(*args, file=sys.stderr, flush=True)
