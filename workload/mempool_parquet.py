#!/usr/bin/env python3
"""Generate mempool-dumpster-format parquet files from locally recorded orders.

WHAT THIS IS FOR
----------------
rbuilder's `backtest-fetch` reads mempool transactions through
`MempoolDumpsterDatasource` (crates/rbuilder/src/backtest/fetch/mempool.rs),
which calls `mempool_dumpster::get_raw_transactions(data_dir, from_ms, to_ms)`.
That function:

  * looks for `<data_dir>/transactions/<YYYY-MM-DD>.parquet` for every day the
    window touches, and errors with `DayFileNotFound` if one is missing;
  * `scan_parquet(...).filter(col("timestamp").gt(from_ms)
                                .and(col("timestamp").lt(to_ms)))
                      .select([col("timestamp"), col("rawTx")])`;
  * reads the results as `column("rawTx").binary()` and
    `column("timestamp").datetime()`, using the datetime column's raw i64 as
    `timestamp_ms`.

rbuilder's own wrapper (`MempoolDumpsterDatasource::get_data`) additionally
*downloads* any missing day file from the public mempool dumpster. Writing the
file ourselves is therefore also what keeps this devnet offline: the download
branch is only taken when the file does not exist.

So the contract this script has to satisfy is small and exact:

    <data_dir>/transactions/<YYYY-MM-DD>.parquet
        timestamp : arrow timestamp[ms]   (polars Datetime(Milliseconds))
        rawTx     : arrow binary          (polars Binary)

The millisecond unit is not cosmetic. `get_raw_transactions` compares the
datetime column's *physical* i64 against millisecond bounds and then returns
that same i64 as `timestamp_ms`. A `timestamp[us]` column would compare
microseconds against millisecond bounds, match nothing, and silently yield an
empty order set rather than an error.

The remaining columns (hash, chainId, from, to, value, nonce, gas, gasPrice,
gasTipCap, gasFeeCap, dataSize, data4Bytes) are not read by rbuilder. They are
written anyway so the files are inspectable with the same tooling as real
dumpster archives.

USAGE
-----
    python /app/mempool_parquet.py \
        --workload-dir /experiments/workload \
        --out-dir /shared/rbuilder/mempool-data

    # only orders for a block range, and include bundle transactions
    python /app/mempool_parquet.py --from-block 200 --to-block 260 --include-bundles

TEST-ONLY: reads locally recorded order flow, contacts nothing.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import pathlib
import sys
from collections import defaultdict

import pyarrow as pa
import pyarrow.parquet as pq
from eth_account import Account
from eth_utils import keccak, to_hex

# The exact schema `mempool_dumpster::get_raw_transactions` reads. `timestamp`
# and `rawTx` are load-bearing; the rest is padding for human inspection.
SCHEMA = pa.schema(
    [
        pa.field("timestamp", pa.timestamp("ms")),
        pa.field("hash", pa.string()),
        pa.field("chainId", pa.string()),
        pa.field("from", pa.string()),
        pa.field("to", pa.string()),
        pa.field("value", pa.string()),
        pa.field("nonce", pa.string()),
        pa.field("gas", pa.string()),
        pa.field("gasPrice", pa.string()),
        pa.field("gasTipCap", pa.string()),
        pa.field("gasFeeCap", pa.string()),
        pa.field("dataSize", pa.int64()),
        pa.field("data4Bytes", pa.string()),
        pa.field("rawTx", pa.binary()),
    ]
)


def log(message: str) -> None:
    print(f"[mempool-parquet] {message}", flush=True)


def _hexbytes(raw_tx: str) -> bytes:
    return bytes.fromhex(raw_tx[2:] if raw_tx.startswith("0x") else raw_tx)


# Field order per transaction type, from the EIP that defines each envelope.
# Only used for the cosmetic metadata columns; `rawTx` and `timestamp` - the
# two columns rbuilder actually reads - never depend on this table.
_TYPED_LAYOUT = {
    0x01: ["chainId", "nonce", "gasPrice", "gas", "to", "value", "data"],           # EIP-2930
    0x02: ["chainId", "nonce", "gasTipCap", "gasFeeCap", "gas", "to", "value", "data"],  # EIP-1559
    0x03: ["chainId", "nonce", "gasTipCap", "gasFeeCap", "gas", "to", "value", "data"],  # EIP-4844
    0x04: ["chainId", "nonce", "gasTipCap", "gasFeeCap", "gas", "to", "value", "data"],  # EIP-7702
}
_LEGACY_LAYOUT = ["nonce", "gasPrice", "gas", "to", "value", "data"]


def _int_or_blank(raw: bytes) -> str:
    return str(int.from_bytes(raw, "big")) if raw else "0"


def decode_tx(raw_tx: str) -> dict:
    """Recover the dumpster metadata columns from the signed transaction.

    Deliberately hand-rolled on top of plain RLP rather than eth-account's
    internal transaction classes, whose module paths move between releases.
    Only `hash` and `from` use library calls, and every field is best-effort:
    a decode failure yields blank metadata, never a dropped transaction,
    because rbuilder reads neither of these columns.
    """
    raw = _hexbytes(raw_tx)
    fields = {
        "hash": to_hex(keccak(raw)),
        "chainId": "", "from": "", "to": "", "value": "", "nonce": "",
        "gas": "", "gasPrice": "", "gasTipCap": "", "gasFeeCap": "",
        "dataSize": 0, "data4Bytes": "",
    }

    try:
        fields["from"] = Account.recover_transaction(raw_tx).lower()
    except Exception:  # noqa: BLE001
        pass

    try:
        import rlp

        if raw[0] <= 0x7F:                      # typed (EIP-2718) envelope
            layout = _TYPED_LAYOUT.get(raw[0])
            if layout is None:
                return fields
            items = rlp.decode(raw[1:])
        else:                                    # legacy
            layout = _LEGACY_LAYOUT
            items = rlp.decode(raw)

        for index, name in enumerate(layout):
            if index >= len(items):
                break
            value = items[index]
            if name == "to":
                # empty == contract creation, e.g. the REVERT-initcode tx
                fields["to"] = to_hex(value).lower() if value else ""
            elif name == "data":
                fields["dataSize"] = len(value)
                fields["data4Bytes"] = to_hex(value[:4]) if value else ""
            else:
                fields[name] = _int_or_blank(value)
    except Exception:  # noqa: BLE001 - metadata is best-effort by design
        pass

    return fields


def load_records(workload_dir: pathlib.Path, include_bundles: bool,
                 from_block: int | None, to_block: int | None) -> list[dict]:
    """Flatten the workload JSONL into one row per signed transaction."""
    if not workload_dir.is_dir():
        raise SystemExit(f"workload directory {workload_dir} does not exist")

    files = sorted(workload_dir.glob("*.jsonl"))
    if not files:
        raise SystemExit(f"no *.jsonl files in {workload_dir}")

    rows: list[dict] = []
    seen: set[tuple[str, int]] = set()
    skipped_range = 0
    skipped_bundle = 0

    for path in files:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                try:
                    record = json.loads(line)
                except json.JSONDecodeError:
                    continue

                kind = record.get("kind")
                timestamp_ms = record.get("timestamp_ms")
                target_block = record.get("target_block")
                if timestamp_ms is None:
                    continue
                if from_block is not None and (target_block or 0) < from_block:
                    skipped_range += 1
                    continue
                if to_block is not None and (target_block or 0) > to_block:
                    skipped_range += 1
                    continue

                if kind == "tx":
                    raws = [record["raw_tx"]]
                elif kind == "bundle":
                    if not include_bundles:
                        skipped_bundle += 1
                        continue
                    raws = list((record.get("bundle") or {}).get("txs") or [])
                else:
                    continue

                for raw in raws:
                    key = (raw, int(timestamp_ms))
                    if key in seen:
                        continue
                    seen.add(key)
                    rows.append({"timestamp_ms": int(timestamp_ms), "raw_tx": raw,
                                 "scenario": record.get("scenario"),
                                 "target_block": target_block})

    log(f"read {len(files)} file(s): {len(rows)} transactions "
        f"({skipped_range} outside the block range, {skipped_bundle} bundle records skipped)")
    return rows


def write_day_files(rows: list[dict], out_dir: pathlib.Path) -> list[pathlib.Path]:
    """Group rows by UTC day and write one parquet per day, as the reader expects."""
    transactions_dir = out_dir / "transactions"
    transactions_dir.mkdir(parents=True, exist_ok=True)

    by_day: dict[str, list[dict]] = defaultdict(list)
    for row in rows:
        day = dt.datetime.fromtimestamp(row["timestamp_ms"] / 1000, dt.timezone.utc)
        by_day[day.strftime("%Y-%m-%d")].append(row)

    written: list[pathlib.Path] = []
    for day, day_rows in sorted(by_day.items()):
        day_rows.sort(key=lambda r: r["timestamp_ms"])
        columns: dict[str, list] = {name: [] for name in SCHEMA.names}
        for row in day_rows:
            meta = decode_tx(row["raw_tx"])
            columns["timestamp"].append(row["timestamp_ms"])
            columns["rawTx"].append(_hexbytes(row["raw_tx"]))
            for name, value in meta.items():
                columns[name].append(value)

        table = pa.Table.from_pydict(
            # `timestamp` is built from int64 milliseconds and cast to
            # timestamp[ms] so the physical value stays exactly what the
            # reader compares against.
            {
                **{k: v for k, v in columns.items() if k != "timestamp"},
                "timestamp": pa.array(columns["timestamp"], type=pa.int64())
                .cast(pa.timestamp("ms")),
            },
            schema=SCHEMA,
        )
        path = transactions_dir / f"{day}.parquet"
        pq.write_table(table, path, compression="gzip")
        written.append(path)
        first = min(r["timestamp_ms"] for r in day_rows)
        last = max(r["timestamp_ms"] for r in day_rows)
        log(f"wrote {path}  rows={len(day_rows)}  window={first}..{last} ms")

    return written


def fill_missing_days(out_dir: pathlib.Path, written: list[pathlib.Path]) -> list[pathlib.Path]:
    """Create empty files for any gap day between the first and last written day.

    `get_raw_transactions` fails with `DayFileNotFound` if any day the query
    window touches has no file, and rbuilder's wrapper would try to download
    it. A devnet that ran across midnight, or a query window that straddles
    one, therefore needs an empty file rather than no file.
    """
    if not written:
        return []
    transactions_dir = out_dir / "transactions"
    days = sorted(dt.date.fromisoformat(p.stem) for p in written)
    filled: list[pathlib.Path] = []
    day = days[0]
    # One day either side too: the reader looks back 3 minutes and forward 5
    # seconds from each block timestamp, so a block near midnight touches the
    # neighbouring day.
    start, end = days[0] - dt.timedelta(days=1), days[-1] + dt.timedelta(days=1)
    day = start
    empty = pa.Table.from_pydict(
        {name: pa.array([], type=SCHEMA.field(name).type) for name in SCHEMA.names},
        schema=SCHEMA,
    )
    while day <= end:
        path = transactions_dir / f"{day.isoformat()}.parquet"
        if not path.exists():
            pq.write_table(empty, path, compression="gzip")
            filled.append(path)
            log(f"wrote {path}  rows=0  (padding, prevents DayFileNotFound/download)")
        day += dt.timedelta(days=1)
    return filled


def verify(out_dir: pathlib.Path) -> None:
    """Re-read every file and assert the two load-bearing columns are right."""
    for path in sorted((out_dir / "transactions").glob("*.parquet")):
        table = pq.read_table(path)
        ts_type = table.schema.field("timestamp").type
        raw_type = table.schema.field("rawTx").type
        if ts_type != pa.timestamp("ms"):
            raise SystemExit(f"{path}: timestamp is {ts_type}, must be timestamp[ms]")
        if raw_type != pa.binary():
            raise SystemExit(f"{path}: rawTx is {raw_type}, must be binary")
        # physical i64 must still be the millisecond value
        for value, raw in zip(table.column("timestamp").to_pylist(),
                              table.column("rawTx").to_pylist()):
            if value is None or raw is None:
                raise SystemExit(f"{path}: null in a load-bearing column")
        log(f"verified {path.name}: {table.num_rows} rows, "
            f"timestamp={ts_type}, rawTx={raw_type}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--workload-dir", default="/experiments/workload", type=pathlib.Path,
                        help="directory holding the workload generator's *.jsonl records")
    parser.add_argument("--out-dir", default="/shared/rbuilder/mempool-data", type=pathlib.Path,
                        help="backtest_fetch_mempool_data_dir from the rbuilder config")
    parser.add_argument("--from-block", type=int, default=None,
                        help="only include orders that targeted this block or later")
    parser.add_argument("--to-block", type=int, default=None,
                        help="only include orders that targeted this block or earlier")
    parser.add_argument("--include-bundles", action="store_true",
                        help="also emit each bundle's transactions as mempool transactions "
                             "(they were not public and bundle semantics are flattened)")
    args = parser.parse_args()

    rows = load_records(args.workload_dir, args.include_bundles,
                        args.from_block, args.to_block)
    if not rows:
        raise SystemExit("no transactions matched; nothing written")

    written = write_day_files(rows, args.out_dir)
    fill_missing_days(args.out_dir, written)
    verify(args.out_dir)

    log(f"done. Point backtest_fetch_mempool_data_dir at {args.out_dir}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
