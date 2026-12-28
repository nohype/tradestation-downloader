"""Export downloaded parquet data to CSV .txt files."""

import logging
import sys
from pathlib import Path

from . import attributes_ini
from .config import ConfigurationError, load_config
from .csv_format import build_plain_csv_output, build_ts_csv_output
from .metadata import convert_df_timezone
from .models import TsCsvTimeBasis, validate_symbol
from .storage import create_storage, detect_storage_format

logger = logging.getLogger(__name__)


def _normalize_symbol(symbol: str) -> str:
    """Normalize a symbol to its @-prefixed form."""
    return f"@{symbol.lstrip('@')}"


def _setup_export(
    config_path: str,
    symbols: list[str] | None,
    config=None,
    storage=None,
):
    """Load config, create storage, and resolve target symbols.

    Returns (storage, output_dir, targets, data_dir, config) or None on error.
    """
    if config is None:
        try:
            config = load_config(config_path)
        except ConfigurationError as e:
            logger.error(str(e))
            return None

    data_dir = Path(config.data_dir)

    if storage is None:
        try:
            storage_format = detect_storage_format(data_dir)
        except Exception:
            storage_format = config.storage_format

        try:
            storage = create_storage(
                storage_format,
                data_dir,
                compression=config.compression.value,
                datetime_index=config.datetime_index,
                interval=1,
            )
        except Exception as e:
            logger.error("Failed to create storage: %s", e)
            return None

    if symbols is not None:
        for requested in symbols:
            validate_symbol(requested)

    available = storage.list_symbols()
    if not available:
        logger.error("No data found in %s (reads the 1-minute store)", data_dir)
        print(f"No data found in {data_dir} (reads the 1-minute store)", file=sys.stderr)
        return None

    if symbols is None:
        targets = available
    else:
        normalized_available = {_normalize_symbol(s): s for s in available}
        targets = []
        for requested in symbols:
            normalized = _normalize_symbol(requested)
            if normalized not in normalized_available:
                logger.warning("No data found for symbol: %s; skipping", requested)
                continue
            targets.append(normalized_available[normalized])

    if not targets:
        missing = symbols if symbols is not None else []
        msg = f"No requested symbols have stored data in {data_dir}: {missing}"
        logger.error(msg)
        print(msg, file=sys.stderr)
        return None

    # Snapshot-consistency gate (plan Step 8): a store flagged mixed_tail is
    # internally inconsistent — neither a coherent pre- nor post-roll
    # generation — so exporting it propagates the corruption downstream. The
    # gate keys off the persistent sidecar flag, so the exclusion survives
    # across runs until a successful publish clears it. Ordinary failures do
    # NOT block export: a stale-but-coherent store is still valid data.
    from .sidecar import load_sidecar

    exportable = []
    for symbol in targets:
        sidecar = load_sidecar(storage, symbol)
        if sidecar is not None and sidecar.mixed_tail:
            msg = (
                f"export of {symbol} suppressed: store is flagged mixed_tail "
                "(appended bars from a post-roll generation sit on pre-roll "
                "history) — resolve it with `tradestation-download -s "
                f"{symbol} --full` or remove it from config"
            )
            logger.error(msg)
            print(msg, file=sys.stderr)
            continue
        exportable.append(symbol)
    targets = exportable

    if not targets:
        msg = f"No exportable symbols remain after the mixed-tail gate in {data_dir}"
        logger.error(msg)
        print(msg, file=sys.stderr)
        return None

    output_dir = data_dir.parent / "plain_data"
    output_dir.mkdir(parents=True, exist_ok=True)

    return storage, output_dir, targets, data_dir, config



def _run_export(
    config_path: str,
    symbols: list[str] | None,
    build_output,
    filename,
    label: str,
    config=None,
    storage=None,
) -> int:
    """Shared export loop. Returns 0 success, 1 error."""
    setup = _setup_export(config_path, symbols, config=config, storage=storage)
    if setup is None:
        return 1
    storage, output_dir, targets, _data_dir, _config = setup

    total_rows = 0
    for symbol in targets:
        df = storage.load(symbol)
        if df is None or df.empty:
            logger.warning("No data for %s; skipping", symbol)
            continue

        out_df, output_columns = build_output(df)

        path = output_dir / filename(symbol)
        with path.open("w", encoding="utf-8", newline="") as f:
            f.write('"' + '","'.join(output_columns) + '"\r\n')
            out_df.to_csv(f, header=False, index=False, lineterminator="\r\n")

        logger.info("Exported %s: %d rows -> %s", symbol, len(out_df), path)
        total_rows += len(out_df)

    print(f"{label} export complete: {len(targets)} symbols, {total_rows} rows -> {output_dir}")
    return 0


def run_export_csv(
    config_path: str,
    symbols: list[str] | None = None,
    config=None,
    storage=None,
) -> int:
    """Export downloaded parquet data to CSV .txt files. Returns 0 success, 1 error."""
    return _run_export(
        config_path,
        symbols,
        build_plain_csv_output,
        lambda symbol: f"{symbol}.txt",
        "CSV",
        config=config,
        storage=storage,
    )


def run_export_ts_csv(
    config_path: str,
    symbols: list[str] | None = None,
    config=None,
    storage=None,
    time_basis: TsCsvTimeBasis | None = None,
) -> int:
    """Export to TradeStation third-party ASCII format (_ts.txt). Returns 0 success, 1 error.

    Bar Date/Time stamps are exchange wall-clock time by default
    (``ts_csv_time_basis: local``, TradeStation ASCII spec); a repeated
    fall-back hour appears twice. With basis ``utc`` they are UTC naive. The
    ``attributes.ini`` SESSION columns are always computed from the
    exchange-local frame in both bases; a row per exported symbol is upserted
    into plain_data/attributes.ini. metadata.json is regenerated automatically
    when it is missing or lacks data needed for the exported symbols.
    """
    setup = _setup_export(config_path, symbols, config=config, storage=storage)
    if setup is None:
        return 1
    storage, output_dir, targets, data_dir, config = setup
    basis = time_basis or config.ts_csv_time_basis

    metadata = attributes_ini.ensure_metadata(config_path, data_dir, targets)
    if metadata is None:
        return 1

    total_rows = 0
    ini_rows: dict[str, dict] = {}
    failed = False
    for symbol in targets:
        df = storage.load(symbol)
        if df is None or df.empty:
            logger.warning("No data for %s; skipping", symbol)
            continue

        entry = attributes_ini.find_metadata_entry(metadata, symbol) or {}
        api = entry.get("api") if isinstance(entry.get("api"), dict) else None
        timezone = attributes_ini.entry_timezone(entry)
        if api is None or timezone is None:
            logger.error(
                "Insufficient metadata for %s; cannot export TradeStation CSV", symbol
            )
            failed = True
            continue

        local_df = convert_df_timezone(df, timezone)
        bars = local_df if basis is TsCsvTimeBasis.LOCAL else df.copy()
        out_df, output_columns = build_ts_csv_output(bars)

        path = output_dir / f"{symbol}_ts.txt"
        with path.open("w", encoding="utf-8", newline="") as f:
            f.write('"' + '","'.join(output_columns) + '"\r\n')
            out_df.to_csv(f, header=False, index=False, lineterminator="\r\n")

        logger.info("Exported %s: %d rows -> %s", symbol, len(out_df), path)
        total_rows += len(out_df)

        row = attributes_ini.build_row(symbol, api, local_df)
        if row is None:
            logger.error("Cannot build attributes.ini row for %s", symbol)
            failed = True
        else:
            ini_rows[row["SYMBOL"]] = row

    if ini_rows:
        attributes_ini.upsert_attributes_ini(output_dir / "attributes.ini", ini_rows)

    if failed:
        print(
            f"TS CSV export failed: {len(ini_rows)}/{len(targets)} symbols complete "
            f"-> {output_dir}",
            file=sys.stderr,
        )
    else:
        print(
            f"TS CSV export complete: {len(targets)} symbols, "
            f"{total_rows} rows -> {output_dir}"
        )
    return 1 if failed else 0

