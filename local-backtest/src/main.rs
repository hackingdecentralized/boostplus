//! # local-backtest
//!
//! Bridges the local devnet into rbuilder's existing backtest machinery.
//!
//! ## Why this exists
//!
//! rbuilder's stock `backtest-fetch` command cannot be used here. Its data
//! sources (`crates/rbuilder/src/backtest/fetch/`) are:
//!
//!   * mempool dumpster archives / a public "mempool data dir", and
//!   * the *public* relay data APIs used to discover which builder won a slot
//!     (`/relay/v1/data/bidtraces/...` on boost-relay.flashbots.net et al).
//!
//! Neither exists for a private chain, and this project must never talk to a
//! public endpoint. Rather than reimplement block building or fork rbuilder's
//! algorithms, this binary only writes the *inputs*:
//!
//!   1. read the landed block from the local reth node,
//!   2. read the bid trace from the **local** relay's data API (or synthesise
//!      a placeholder when the relay has no record),
//!   3. read the order flow the workload generator recorded (raw signed
//!      transactions and full bundle bodies); rbuilder's own traces contain
//!      only identifiers, transaction hashes and simulation summaries, so
//!      they cannot drive a replay,
//!   4. write all of it with `HistoricalDataStorage::write_block_data`.
//!
//! After that, `backtest-build-block`, compiled from the pinned Boost+ rbuilder
//! fork without any additional artifact patch, replays the block against the
//! local reth database:
//!
//! ```text
//! backtest-build-block --config /shared/rbuilder/backtest.runtime.toml \
//!     --builders mgp-ordering --builders mp-ordering \
//!     --builders parallel --builders default \
//!     --block-building-time-ms 1000 --show-sim <BLOCK>
//! ```
//!
//! `--block-building-time-ms` is the configurable order cutoff: orders whose
//! recorded arrival timestamp is later than
//! `winning_bid_trace.timestamp_ms - block_building_time_ms` are dropped by
//! `FullSlotBlockData::snapshot_including_landed`.

use std::{
    collections::BTreeMap,
    fs::File,
    io::{BufRead, BufReader},
    path::{Path, PathBuf},
    sync::Arc,
};

use alloy_primitives::{Address, B256, U256};
use alloy_rpc_types::Block;
use alloy_rpc_types_beacon::BlsPublicKey;
use clap::{Parser, Subcommand};
use eyre::{Context, ContextCompat};
use rbuilder::{
    backtest::{
        fetch::{
            data_source::{BlockRef, DataSource},
            mempool::MempoolDumpsterDatasource,
        },
        full_slot_block_data::{FullSlotBlockData, ReplaceableOrderPoolCommandWithTimestamp},
        HistoricalDataStorage,
    },
    // `base_config()` is a method on the LiveBuilderConfig trait, not an
    // inherent method on Config, so the trait has to be in scope.
    live_builder::{
        cli::LiveBuilderConfig, config::Config, order_input::ReplaceableOrderPoolCommand,
    },
    mev_boost::BuilderBlockReceived,
};
use rbuilder_config::load_toml_config;
use rbuilder_primitives::{
    serialize::{RawBundle, RawOrder, RawTx, TxEncoding},
    BundleReplacementData, BundleReplacementKey,
};

// =============================================================================
// CLI
// =============================================================================

#[derive(Parser, Debug)]
#[command(
    name = "local-backtest",
    about = "Turn local devnet blocks + recorded order flow into rbuilder backtest records"
)]
struct Cli {
    #[command(subcommand)]
    cmd: Cmd,
}

#[derive(Subcommand, Debug)]
enum Cmd {
    /// Ingest one local block into the rbuilder backtest sqlite store.
    Ingest(IngestArgs),
    /// List the blocks currently present in the backtest sqlite store.
    List(StoreArgs),
    /// Remove one block from the backtest sqlite store.
    Remove(RemoveArgs),
    /// Offline equivalent of `backtest-fetch fetch`: same mempool parquet
    /// datasource, but the bid trace comes from the LOCAL relay.
    Fetch(FetchArgs),
}

#[derive(Parser, Debug)]
struct StoreArgs {
    /// rbuilder TOML config (only `backtest_fetch_output_file` is used).
    #[clap(long, env = "RBUILDER_BACKTEST_CONFIG")]
    config: PathBuf,
}

#[derive(Parser, Debug)]
struct RemoveArgs {
    #[command(flatten)]
    store: StoreArgs,
    /// Block number to remove.
    #[clap(long)]
    block: u64,
}

#[derive(Parser, Debug)]
struct IngestArgs {
    #[command(flatten)]
    store: StoreArgs,

    /// Block number to ingest.
    #[clap(long)]
    block: u64,

    /// Local execution-layer JSON-RPC endpoint.
    #[clap(long, env = "ETH_RPC_URL", default_value = "http://reth:8545")]
    eth_rpc_url: String,

    /// Local relay data API. Used to recover the real bid trace for the block.
    #[clap(long, env = "RELAY_URL", default_value = "http://relay-api:9062")]
    relay_url: String,

    /// Directory holding the workload generator's *.jsonl order records.
    #[clap(long, env = "WORKLOAD_DIR", default_value = "/experiments/workload")]
    orders_dir: PathBuf,

    /// Only take orders that targeted this block (default) or every recorded
    /// order regardless of its target block.
    #[clap(long)]
    all_orders: bool,

    /// Fallback proposer fee recipient, used only when the local relay has no
    /// record for this block. Marked as synthetic in the output.
    #[clap(
        long,
        env = "VALIDATOR_FEE_RECIPIENT",
        default_value = "0x000000000000000000000000000000000000F33D"
    )]
    fallback_fee_recipient: Address,

    /// Fallback builder BLS pubkey, used only when the relay has no record.
    #[clap(long, env = "RBUILDER_BLS_PUBKEY", default_value = "0xa1885d66bef164889a2e35845c3b626545d7b0e513efe335e97c3a45e534013fa3bc38c3b7e6143695aecc4872ac52c4")]
    fallback_builder_pubkey: BlsPublicKey,

    /// Seconds per slot, used only to derive a synthetic slot number when the
    /// relay has no record.
    #[clap(long, env = "SECONDS_PER_SLOT", default_value_t = 3)]
    seconds_per_slot: u64,

    /// CL genesis timestamp, used only to derive a synthetic slot number.
    #[clap(long, env = "CL_GENESIS_TIMESTAMP", default_value_t = 0)]
    cl_genesis_timestamp: u64,
}

#[derive(Parser, Debug)]
struct FetchArgs {
    #[command(flatten)]
    store: StoreArgs,

    /// Blocks to fetch. With --range, the first and last are treated as an
    /// inclusive range, exactly like `backtest-fetch fetch --range`.
    blocks: Vec<u64>,

    /// Treat `blocks` as an inclusive range.
    #[clap(long)]
    range: bool,

    /// Skip blocks that fail instead of aborting.
    #[clap(long)]
    ignore_errors: bool,

    /// Local execution-layer JSON-RPC endpoint.
    #[clap(long, env = "ETH_RPC_URL", default_value = "http://reth:8545")]
    eth_rpc_url: String,

    /// Local relay data API.
    #[clap(long, env = "RELAY_URL", default_value = "http://relay-api:9062")]
    relay_url: String,

    /// mempool-dumpster-format data dir. Defaults to the config's
    /// `backtest_fetch_mempool_data_dir`.
    #[clap(long)]
    mempool_data_dir: Option<PathBuf>,

    /// Fallback proposer fee recipient when the relay has no record.
    #[clap(
        long,
        env = "VALIDATOR_FEE_RECIPIENT",
        default_value = "0x000000000000000000000000000000000000F33D"
    )]
    fallback_fee_recipient: Address,

    /// Fallback builder BLS pubkey when the relay has no record.
    #[clap(long, env = "RBUILDER_BLS_PUBKEY", default_value = "0xa1885d66bef164889a2e35845c3b626545d7b0e513efe335e97c3a45e534013fa3bc38c3b7e6143695aecc4872ac52c4")]
    fallback_builder_pubkey: BlsPublicKey,

    #[clap(long, env = "SECONDS_PER_SLOT", default_value_t = 3)]
    seconds_per_slot: u64,

    #[clap(long, env = "CL_GENESIS_TIMESTAMP", default_value_t = 0)]
    cl_genesis_timestamp: u64,
}

// =============================================================================
// Workload records
// =============================================================================

/// One line of the workload generator's JSON Lines output.
///
/// Unknown fields are ignored, so the generator is free to record extra
/// bookkeeping (scenario name, seed, expected revert, ...) in the same object.
#[derive(Debug, serde::Deserialize)]
#[serde(tag = "kind", rename_all = "snake_case")]
enum WorkloadRecord {
    /// A single signed transaction, exactly as submitted.
    Tx {
        timestamp_ms: u64,
        #[serde(default)]
        target_block: Option<u64>,
        raw_tx: String,
    },
    /// A bundle, recorded as the literal `eth_sendBundle` parameter object.
    Bundle {
        timestamp_ms: u64,
        #[serde(default)]
        target_block: Option<u64>,
        bundle: RawBundle,
    },
    /// A bundle cancellation / replacement withdrawal.
    Cancel {
        timestamp_ms: u64,
        #[serde(default)]
        target_block: Option<u64>,
        uuid: uuid::Uuid,
        #[serde(default)]
        signing_address: Option<Address>,
        replacement_nonce: u64,
    },
}

impl WorkloadRecord {
    fn timestamp_ms(&self) -> u64 {
        match self {
            WorkloadRecord::Tx { timestamp_ms, .. }
            | WorkloadRecord::Bundle { timestamp_ms, .. }
            | WorkloadRecord::Cancel { timestamp_ms, .. } => *timestamp_ms,
        }
    }

    fn target_block(&self) -> Option<u64> {
        match self {
            WorkloadRecord::Tx { target_block, .. }
            | WorkloadRecord::Bundle { target_block, .. }
            | WorkloadRecord::Cancel { target_block, .. } => *target_block,
        }
    }

    fn into_command(self) -> eyre::Result<ReplaceableOrderPoolCommand> {
        Ok(match self {
            WorkloadRecord::Tx { raw_tx, .. } => {
                let bytes = raw_tx
                    .parse()
                    .map_err(|e| eyre::eyre!("invalid raw_tx hex: {e:?}"))?;
                let order = RawOrder::Tx(RawTx { tx: bytes })
                    // WithBlobData matches what rbuilder's own
                    // eth_sendRawTransaction handler uses.
                    .decode(TxEncoding::WithBlobData)
                    .map_err(|e| eyre::eyre!("failed to decode raw tx: {e}"))?;
                ReplaceableOrderPoolCommand::Order(Arc::new(order))
            }
            WorkloadRecord::Bundle { bundle, .. } => {
                let order = RawOrder::Bundle(bundle)
                    .decode(TxEncoding::WithBlobData)
                    .map_err(|e| eyre::eyre!("failed to decode bundle: {e}"))?;
                ReplaceableOrderPoolCommand::Order(Arc::new(order))
            }
            WorkloadRecord::Cancel {
                uuid,
                signing_address,
                replacement_nonce,
                ..
            } => ReplaceableOrderPoolCommand::CancelBundle(BundleReplacementData {
                key: BundleReplacementKey::new(uuid, signing_address),
                sequence_number: replacement_nonce,
            }),
        })
    }
}

// =============================================================================
// main
// =============================================================================

#[tokio::main]
async fn main() -> eyre::Result<()> {
    let cli = Cli::parse();
    match cli.cmd {
        Cmd::Ingest(args) => ingest(args).await,
        Cmd::List(args) => list(args).await,
        Cmd::Remove(args) => remove(args).await,
        Cmd::Fetch(args) => fetch(args).await,
    }
}

fn store_path(config_path: &Path) -> eyre::Result<PathBuf> {
    let config: Config = load_toml_config(config_path.to_path_buf())
        .wrap_err_with(|| format!("failed to load rbuilder config {}", config_path.display()))?;
    Ok(config.base_config().backtest_fetch_output_file.clone())
}

async fn list(args: StoreArgs) -> eyre::Result<()> {
    let path = store_path(&args.config)?;
    let mut storage = HistoricalDataStorage::new_from_path(&path).await?;
    let blocks = storage.get_blocks_info().await?;
    if blocks.is_empty() {
        println!("no blocks in {}", path.display());
        return Ok(());
    }
    println!(
        "{:>10}  {:>66}  {:>44}  {:>10}",
        "block", "block_hash", "fee_recipient", "orders"
    );
    for b in blocks {
        println!(
            "{:>10}  {:>66}  {:>44}  {:>10}",
            b.block_number,
            format!("{:?}", b.block_hash),
            format!("{:?}", b.fee_recipient),
            b.order_count
        );
    }
    Ok(())
}

async fn remove(args: RemoveArgs) -> eyre::Result<()> {
    let path = store_path(&args.store.config)?;
    let mut storage = HistoricalDataStorage::new_from_path(&path).await?;
    storage.remove_block(args.block).await?;
    println!("removed block {} from {}", args.block, path.display());
    Ok(())
}

async fn ingest(args: IngestArgs) -> eyre::Result<()> {
    let path = store_path(&args.store.config)?;

    // --- 1. the landed block, straight from the local reth node -------------
    let onchain_block = fetch_block(&args.eth_rpc_url, args.block)
        .await
        .wrap_err("failed to fetch block from the local execution node")?;
    let block_hash = onchain_block.header.hash;
    let block_timestamp = onchain_block.header.timestamp;
    println!(
        "block {}: hash {:?} parent {:?} timestamp {} gas_used {} txs {}",
        args.block,
        block_hash,
        onchain_block.header.parent_hash,
        block_timestamp,
        onchain_block.header.gas_used,
        onchain_block.transactions.len()
    );

    // --- 2. the bid trace, from the LOCAL relay ------------------------------
    let (winning_bid_trace, trace_source) =
        match fetch_local_bid_trace(&args.relay_url, args.block, block_hash).await {
            Ok(Some(trace)) => (trace, "local relay builder_blocks_received"),
            Ok(None) => {
                eprintln!(
                    "WARNING: the local relay has no builder_blocks_received record for block {}; \
                     synthesising a placeholder bid trace",
                    args.block
                );
                (
                    synthetic_bid_trace(&args, &onchain_block),
                    "SYNTHETIC placeholder",
                )
            }
            Err(e) => {
                eprintln!(
                    "WARNING: could not query the local relay ({e}); synthesising a placeholder bid trace"
                );
                (
                    synthetic_bid_trace(&args, &onchain_block),
                    "SYNTHETIC placeholder",
                )
            }
        };
    println!(
        "bid trace source: {trace_source} (slot {}, value {}, builder {:?})",
        winning_bid_trace.slot, winning_bid_trace.value, winning_bid_trace.builder_pubkey
    );

    // --- 3. the recorded order flow -----------------------------------------
    let records = load_workload_records(&args.orders_dir)?;
    let mut kept: Vec<ReplaceableOrderPoolCommandWithTimestamp> = Vec::new();
    let mut skipped_other_block = 0usize;
    let mut failed_decode = 0usize;

    for record in records {
        if !args.all_orders {
            if let Some(target) = record.target_block() {
                if target != args.block {
                    skipped_other_block += 1;
                    continue;
                }
            }
        }
        let timestamp_ms = record.timestamp_ms();
        match record.into_command() {
            Ok(command) => kept.push(ReplaceableOrderPoolCommandWithTimestamp {
                timestamp_ms,
                command,
            }),
            Err(e) => {
                failed_decode += 1;
                eprintln!("  skipping undecodable order record: {e}");
            }
        }
    }

    if kept.is_empty() {
        eyre::bail!(
            "no recorded orders target block {}. Nothing to replay. \
             Check that {} contains workload output covering that block, \
             or pass --all-orders.",
            args.block,
            args.orders_dir.display()
        );
    }
    println!(
        "orders: {} kept, {} for other blocks, {} undecodable",
        kept.len(),
        skipped_other_block,
        failed_decode
    );

    // --- 4. write ------------------------------------------------------------
    // built_block_data is deliberately None: we do not claim to know which
    // orders the live builder actually included. `backtest-build-block` treats
    // None as "we did not win this block" and simply replays every order that
    // arrived before the cutoff.
    let data = FullSlotBlockData::new(
        args.block,
        winning_bid_trace,
        onchain_block,
        kept,
        /* built_block_data */ None,
    );

    let mut storage = HistoricalDataStorage::new_from_path(&path).await?;
    storage.write_block_data(data).await?;
    println!("wrote block {} into {}", args.block, path.display());
    println!();
    println!("Replay it with:");
    println!(
        "  backtest-build-block --config {} \\",
        args.store.config.display()
    );
    println!("      --builders mgp-ordering --builders mp-ordering \\");
    println!("      --builders parallel --builders default \\");
    println!(
        "      --block-building-time-ms 1000 --show-sim --show-orders {}",
        args.block
    );
    Ok(())
}

// =============================================================================
// fetch: offline stand-in for `backtest-fetch fetch`
// =============================================================================

/// Why this exists rather than just running `backtest-fetch`:
///
/// `run_backtest_fetch` (backtest/fetch/backtest_fetch.rs) builds its
/// `HistoricalDataFetcher` with `PayloadDeliveredFetcher::default()`, whose
/// relay list is the hardcoded public `RELAYS` constant, and leaves
/// `require_delivered_payload_from_relays` at `true`. Neither is reachable
/// from the CLI or the config file, so the stock binary always calls out to
/// boost-relay.flashbots.net and friends and then fails, because they have
/// never heard of this chain's blocks.
///
/// This subcommand reproduces the same pipeline with two substitutions:
///   * the bid trace comes from the LOCAL relay's data API,
///   * the mempool orders come from `MempoolDumpsterDatasource` reading parquet
///     files produced by `workload/mempool_parquet.py`.
///
/// The mempool half is therefore rbuilder's own code path, unmodified.
async fn fetch(args: FetchArgs) -> eyre::Result<()> {
    let config: Config = load_toml_config(args.store.config.clone())
        .wrap_err("failed to load rbuilder config")?;
    let store = config.base_config().backtest_fetch_output_file.clone();
    let mempool_dir = match &args.mempool_data_dir {
        Some(dir) => dir.clone(),
        None => config.base_config().backtest_fetch_mempool_data_dir()?,
    };

    let blocks: Vec<u64> = if args.range {
        let from = args.blocks.first().copied().unwrap_or(0);
        let to = args.blocks.last().copied().unwrap_or(0);
        (from..=to).collect()
    } else {
        args.blocks.clone()
    };
    if blocks.is_empty() {
        eyre::bail!("no blocks given");
    }

    println!(
        "fetching {} block(s) using mempool data in {}",
        blocks.len(),
        mempool_dir.display()
    );

    let datasource = MempoolDumpsterDatasource::new(&mempool_dir)?;
    let mut storage = HistoricalDataStorage::new_from_path(&store).await?;
    let mut written = 0usize;

    for block_number in blocks {
        match fetch_one(
            &args,
            &datasource,
            &mempool_dir,
            block_number,
            &mut storage,
        )
        .await
        {
            Ok(orders) => {
                written += 1;
                println!("  block {block_number}: {orders} order(s) stored");
            }
            Err(err) => {
                eprintln!("  block {block_number}: FAILED: {err}");
                if !args.ignore_errors {
                    return Err(err);
                }
            }
        }
    }

    println!("wrote {written} block(s) into {}", store.display());
    Ok(())
}

async fn fetch_one(
    args: &FetchArgs,
    datasource: &MempoolDumpsterDatasource,
    mempool_dir: &Path,
    block_number: u64,
    storage: &mut HistoricalDataStorage,
) -> eyre::Result<usize> {
    let onchain_block = fetch_block(&args.eth_rpc_url, block_number).await?;
    let block_timestamp = onchain_block.header.timestamp;

    // HARD GUARD. `MempoolDumpsterDatasource::get_data` calls
    // `check_and_download_transaction_files`, which downloads any missing day
    // file from the public mempool dumpster. This devnet must never do that,
    // so refuse before the datasource gets a chance.
    assert_day_files_present(mempool_dir, block_timestamp)?;

    let block_ref = BlockRef::new(
        block_number,
        block_timestamp,
        Some(onchain_block.header.hash),
    );
    let data = datasource.get_full_slot_data(block_ref).await?;

    let (winning_bid_trace, source) =
        match fetch_local_bid_trace(&args.relay_url, block_number, onchain_block.header.hash).await
        {
            Ok(Some(trace)) => (trace, "local relay"),
            _ => (
                synthetic_bid_trace_from(
                    &onchain_block,
                    args.fallback_builder_pubkey,
                    args.fallback_fee_recipient,
                    args.cl_genesis_timestamp,
                    args.seconds_per_slot,
                ),
                "SYNTHETIC placeholder",
            ),
        };

    let order_count = data.orders.len();
    println!("    bid trace: {source}, mempool orders: {order_count}");

    storage
        .write_block_data(FullSlotBlockData::new(
            block_number,
            winning_bid_trace,
            onchain_block,
            data.orders,
            data.built_block_data,
        ))
        .await?;
    Ok(order_count)
}

/// Replicates the window `MempoolDumpsterDatasource::get_data` queries
/// (block_timestamp - 3 minutes .. block_timestamp + 5 seconds) and checks that
/// every day it touches already has a parquet file.
fn assert_day_files_present(mempool_dir: &Path, block_timestamp: u64) -> eyre::Result<()> {
    const DAY: u64 = 86_400;
    let from = block_timestamp.saturating_sub(180);
    let to = block_timestamp + 5;

    let mut day_start = from - (from % DAY);
    while day_start <= to {
        let day = format_utc_day(day_start);
        let path = mempool_dir.join("transactions").join(format!("{day}.parquet"));
        if !path.exists() {
            eyre::bail!(
                "missing {}\n       \
                 rbuilder would download this day from the public mempool dumpster.\n       \
                 Generate it locally instead:\n       \
                   make mempool-data",
                path.display()
            );
        }
        day_start += DAY;
    }
    Ok(())
}

/// Days since the Unix epoch -> YYYY-MM-DD, via the civil-from-days algorithm
/// (Howard Hinnant's `chrono` paper). Avoids pulling in a date crate for one
/// format call.
fn format_utc_day(unix_seconds: u64) -> String {
    let days = (unix_seconds / 86_400) as i64;
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = yoe as i64 + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let y = if m <= 2 { y + 1 } else { y };
    format!("{y:04}-{m:02}-{d:02}")
}

// =============================================================================
// helpers
// =============================================================================

async fn fetch_block(rpc_url: &str, number: u64) -> eyre::Result<Block> {
    let client = reqwest::Client::new();
    let body = serde_json::json!({
        "jsonrpc": "2.0",
        "id": 1,
        "method": "eth_getBlockByNumber",
        // `true` -> full transaction objects, required by the backtest.
        "params": [format!("0x{number:x}"), true],
    });
    let response: serde_json::Value = client
        .post(rpc_url)
        .json(&body)
        .send()
        .await?
        .json()
        .await?;
    if let Some(error) = response.get("error") {
        eyre::bail!("eth_getBlockByNumber failed: {error}");
    }
    let result = response
        .get("result")
        .wrap_err("eth_getBlockByNumber returned no result")?;
    if result.is_null() {
        eyre::bail!("block {number} not found on the local execution node");
    }
    Ok(serde_json::from_value(result.clone())?)
}

/// Query the local relay's data API for the submission that produced this
/// block. This is the same endpoint shape rbuilder's own backtest fetcher
/// expects, just served by our relay instead of a public one.
async fn fetch_local_bid_trace(
    relay_url: &str,
    block_number: u64,
    block_hash: B256,
) -> eyre::Result<Option<BuilderBlockReceived>> {
    let client = reqwest::Client::new();
    let url = format!(
        "{}/relay/v1/data/bidtraces/builder_blocks_received?block_number={}",
        relay_url.trim_end_matches('/'),
        block_number
    );
    let traces: Vec<BuilderBlockReceived> = client.get(&url).send().await?.json().await?;
    Ok(traces.into_iter().find(|t| t.block_hash == block_hash))
}

/// Placeholder used only when the relay has no record for the block, e.g. the
/// block was produced by reth's local payload builder rather than by rbuilder.
///
/// SYNTHETIC FIELDS:
///   slot                  - derived from the block timestamp and CL genesis
///   builder_pubkey        - rbuilder's configured BLS pubkey
///   proposer_pubkey       - all zeroes, unknown without relay data
///   proposer_fee_recipient- the configured validator fee recipient
///   value                 - 0, no bid was recorded
///   timestamp_ms          - block timestamp * 1000 (slot end, not bid time)
fn synthetic_bid_trace(args: &IngestArgs, block: &Block) -> BuilderBlockReceived {
    synthetic_bid_trace_from(
        block,
        args.fallback_builder_pubkey,
        args.fallback_fee_recipient,
        args.cl_genesis_timestamp,
        args.seconds_per_slot,
    )
}

fn synthetic_bid_trace_from(
    block: &Block,
    builder_pubkey: BlsPublicKey,
    fee_recipient: Address,
    cl_genesis_timestamp: u64,
    seconds_per_slot: u64,
) -> BuilderBlockReceived {
    let timestamp = block.header.timestamp;
    let slot = if cl_genesis_timestamp > 0 && seconds_per_slot > 0 {
        timestamp.saturating_sub(cl_genesis_timestamp) / seconds_per_slot
    } else {
        0
    };
    BuilderBlockReceived {
        slot,
        parent_hash: block.header.parent_hash,
        block_hash: block.header.hash,
        builder_pubkey,
        proposer_pubkey: BlsPublicKey::default(),
        proposer_fee_recipient: fee_recipient,
        gas_limit: block.header.gas_limit,
        gas_used: block.header.gas_used,
        value: U256::ZERO,
        num_tx: block.transactions.len() as u64,
        block_number: block.header.number,
        timestamp,
        timestamp_ms: timestamp * 1000,
        optimistic_submission: false,
    }
}

/// Read every `*.jsonl` file in `dir`, newest last, and return the records
/// sorted by arrival timestamp.
fn load_workload_records(dir: &Path) -> eyre::Result<Vec<WorkloadRecord>> {
    if !dir.is_dir() {
        eyre::bail!("workload directory {} does not exist", dir.display());
    }
    let mut files: Vec<PathBuf> = std::fs::read_dir(dir)?
        .filter_map(|e| e.ok())
        .map(|e| e.path())
        .filter(|p| p.extension().map(|e| e == "jsonl").unwrap_or(false))
        .collect();
    files.sort();
    if files.is_empty() {
        eyre::bail!("no *.jsonl files in {}", dir.display());
    }

    // BTreeMap keyed by (timestamp_ms, insertion order) keeps a stable,
    // deterministic ordering even when two records share a millisecond.
    let mut ordered: BTreeMap<(u64, usize), WorkloadRecord> = BTreeMap::new();
    let mut seq = 0usize;
    let mut parse_errors = 0usize;

    for file in &files {
        let reader = BufReader::new(File::open(file)?);
        for line in reader.lines() {
            let line = line?;
            let line = line.trim();
            if line.is_empty() || line.starts_with('#') {
                continue;
            }
            match serde_json::from_str::<WorkloadRecord>(line) {
                Ok(record) => {
                    ordered.insert((record.timestamp_ms(), seq), record);
                    seq += 1;
                }
                Err(_) => {
                    // Non-order bookkeeping lines (run headers etc.) are fine.
                    parse_errors += 1;
                }
            }
        }
    }
    if parse_errors > 0 {
        eprintln!("note: {parse_errors} JSONL lines were not order records (ignored)");
    }
    Ok(ordered.into_values().collect())
}
