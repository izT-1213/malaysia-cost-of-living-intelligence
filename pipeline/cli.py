"""Command-line entry points for the PriceCatcher pipeline."""

from __future__ import annotations

import argparse
import itertools
import json
from datetime import date, timedelta
from pathlib import Path

import polars as pl

from pipeline.config import Settings
from pipeline.ingestion.pricecatcher import (
    download_latest_available_snapshot,
    download_lookup_snapshot,
    download_monthly_snapshot,
)
from pipeline.insights import (
    REFERENCE_BASKET_RULES,
    build_daily_insight_payload,
    build_monthly_insight_payload,
    generate_insight_bundle,
    normalize_basket_unit,
)
from pipeline.storage.supabase import (
    cleanup_daily_tables_before,
    delete_monthly_summaries_before,
    delete_latest_premise_before,
    delete_observations_before,
    delete_premise_summaries_before,
    get_client,
    load_ai_insight,
    load_recent_ai_insights,
    load_daily_basket_summary,
    load_item_area_summary,
    load_item_premise_summary,
    load_latest_premise,
    load_lookup,
    load_observations,
    load_source_snapshot,
)
from pipeline.summaries.pricecatcher import summarize_item_area, summarize_item_premise, summarize_latest_premise
from pipeline.summaries.windows import (
    combined_source_hash,
    previous_month,
    recent_window,
)
from pipeline.transforms.enrich import enrich_observations
from pipeline.transforms.pricecatcher import normalize_columns

PREMISE_DETAIL_WINDOW_DAYS = 7
LATEST_PREMISE_MAX_AGE_DAYS = 45
MONTHLY_SUMMARY_RETENTION_MONTHS = 6


def months_before(value: date, months: int) -> date:
    """Return the first day of the calendar month ``months`` before ``value``."""
    month_index = value.year * 12 + value.month - 1 - months
    return date(month_index // 12, month_index % 12 + 1, 1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Malaysia Cost of Living Intelligence pipeline")
    parser.add_argument("--version", action="version", version="0.1.0")
    subparsers = parser.add_subparsers(dest="command")
    subparsers.add_parser("validate", help="Validate a normalized input file (coming soon)")
    subparsers.add_parser("metrics", help="Build deterministic metric tables (coming soon)")
    download_parser = subparsers.add_parser("download", help="Download the current PriceCatcher monthly Parquet")
    download_parser.add_argument("--month", help="Source month in YYYY-MM format; defaults to the current month")
    download_parser.add_argument("--raw-dir", default="data/raw/pricecatcher")
    lookup_parser = subparsers.add_parser("download-lookups", help="Download PriceCatcher item and premise lookups")
    lookup_parser.add_argument("--raw-dir", default="data/raw/pricecatcher")
    daily_parser = subparsers.add_parser(
        "daily", help="Download the current snapshot and load it into Supabase"
    )
    daily_parser.add_argument("--raw-dir", default="data/raw/pricecatcher")
    daily_parser.add_argument("--batch-size", type=int, default=500)
    daily_summary_parser = subparsers.add_parser(
        "daily-summary", help="Summarize the latest 14 days and load them into Supabase"
    )
    daily_summary_parser.add_argument("--raw-dir", default="data/raw/pricecatcher")
    daily_summary_parser.add_argument("--days", type=int, default=14)
    daily_summary_parser.add_argument("--as-of", help="Processing date in YYYY-MM-DD; defaults to today")
    daily_summary_parser.add_argument("--limit", type=int, help="Optional row limit for a small connectivity test")
    daily_summary_parser.add_argument("--batch-size", type=int, default=2000)
    cleanup_parser = subparsers.add_parser(
        "cleanup", help="Remove daily and premise data older than the retention window"
    )
    cleanup_parser.add_argument("--days", type=int, default=14, help="Maximum daily retention in calendar days")
    cleanup_parser.add_argument("--as-of", help="Retention reference date in YYYY-MM-DD; defaults to today")
    backfill_parser = subparsers.add_parser(
        "backfill-month", help="Summarize one complete month and load it into Supabase"
    )
    backfill_parser.add_argument("--month", required=True, help="Source month in YYYY-MM")
    backfill_parser.add_argument("--raw-dir", default="data/raw/pricecatcher")
    backfill_parser.add_argument("--limit", type=int, help="Optional row limit for a small connectivity test")
    backfill_parser.add_argument("--batch-size", type=int, default=500)
    load_parser = subparsers.add_parser("load-local", help="Load local PriceCatcher Parquet files into Supabase")
    load_parser.add_argument("--prices", required=True, help="Path to a PriceCatcher monthly Parquet file")
    load_parser.add_argument("--items", required=True, help="Path to the item lookup Parquet file")
    load_parser.add_argument("--premises", required=True, help="Path to the premise lookup Parquet file")
    load_parser.add_argument("--limit", type=int, help="Optional row limit for a small connectivity test")
    load_parser.add_argument("--batch-size", type=int, default=500)
    summary_parser = subparsers.add_parser(
        "load-summary-local", help="Summarize local PriceCatcher data and load it into Supabase"
    )
    summary_parser.add_argument("--prices", required=True, help="Path to a PriceCatcher monthly Parquet file")
    summary_parser.add_argument("--items", required=True, help="Path to the item lookup Parquet file")
    summary_parser.add_argument("--premises", required=True, help="Path to the premise lookup Parquet file")
    summary_parser.add_argument("--limit", type=int, help="Optional row limit for a small connectivity test")
    summary_parser.add_argument("--batch-size", type=int, default=500)
    args = parser.parse_args()
    if args.command is None:
        parser.print_help()
    elif args.command == "download":
        reference_date = date.today()
        if args.month:
            reference_date = date.fromisoformat(f"{args.month}-01")
        result = download_monthly_snapshot(Path(args.raw_dir), reference_date)
        print(f"Downloaded {result.bytes_downloaded:,} bytes to {result.destination}")
    elif args.command == "download-lookups":
        for lookup_name in ("item", "premise"):
            result = download_lookup_snapshot(lookup_name, Path(args.raw_dir))
            print(f"Downloaded {lookup_name} lookup ({result.bytes_downloaded:,} bytes) to {result.destination}")
    elif args.command == "daily":
        raw_dir = Path(args.raw_dir)
        as_of = date.today()
        price_result = download_monthly_snapshot(raw_dir)
        item_result = download_lookup_snapshot("item", raw_dir)
        premise_result = download_lookup_snapshot("premise", raw_dir)
        client = get_client()
        premise_cutoff = as_of - timedelta(days=PREMISE_DETAIL_WINDOW_DAYS - 1)
        delete_premise_summaries_before(client, premise_cutoff)
        item_count = load_lookup(client, pl.read_parquet(item_result.destination), "item_lookup", args.batch_size)
        premise_count = load_lookup(
            client, pl.read_parquet(premise_result.destination), "premise_lookup", args.batch_size
        )
        prices = pl.read_parquet(price_result.destination)
        observation_count = load_observations(
            client,
            prices,
            date.fromisoformat(f"{price_result.source_month}-01"),
            price_result.sha256,
            args.batch_size,
        )
        print(
            f"Daily load complete: {item_count:,} items, {premise_count:,} premises, "
            f"{observation_count:,} observations"
        )
    elif args.command == "daily-summary":
        raw_dir = Path(args.raw_dir)
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        current_result = download_latest_available_snapshot(raw_dir, as_of)
        previous_result = download_monthly_snapshot(raw_dir, previous_month(as_of))
        item_result = download_lookup_snapshot("item", raw_dir)
        premise_result = download_lookup_snapshot("premise", raw_dir)
        client = get_client()
        delete_monthly_summaries_before(
            client, months_before(as_of, MONTHLY_SUMMARY_RETENTION_MONTHS - 1)
        )
        cleanup_daily_tables_before(client, as_of - timedelta(days=args.days - 1))
        item_count = load_lookup(client, pl.read_parquet(item_result.destination), "item_lookup", args.batch_size)
        premise_count = load_lookup(
            client, pl.read_parquet(premise_result.destination), "premise_lookup", args.batch_size
        )
        current = normalize_columns(pl.read_parquet(current_result.destination))
        previous = normalize_columns(pl.read_parquet(previous_result.destination))
        if args.limit:
            current = current.head(args.limit)
            previous = previous.head(args.limit)
        prices = recent_window(pl.concat([previous, current], how="vertical_relaxed"), as_of, args.days)
        settings = Settings.from_environment()
        if settings.store_raw_observations:
            delete_observations_before(client, as_of - timedelta(days=args.days - 1))
            for source_prices, result in ((previous, previous_result), (current, current_result)):
                source_prices = recent_window(source_prices, as_of, args.days)
                if source_prices.height:
                    load_observations(
                        client,
                        source_prices.rename({"item_id": "item_code", "premise_id": "premise_code"}),
                        date.fromisoformat(f"{result.source_month}-01"),
                        result.sha256,
                        args.batch_size,
                    )
        enriched = enrich_observations(
            prices,
            pl.read_parquet(item_result.destination),
            pl.read_parquet(premise_result.destination),
        )
        full_enriched = enrich_observations(
            pl.concat([previous, current], how="vertical_relaxed"),
            pl.read_parquet(item_result.destination),
            pl.read_parquet(premise_result.destination),
        )
        source_hash = combined_source_hash([current_result.sha256, previous_result.sha256])
        for result, rows_seen in ((previous_result, previous.height), (current_result, current.height)):
            load_source_snapshot(client, {
                "source_name": "pricecatcher",
                "source_month": result.source_month,
                "source_url": result.source_url,
                "sha256": result.sha256,
                "rows_seen": rows_seen,
                "retrieved_at_utc": result.retrieved_at_utc,
            })
        daily = summarize_item_area(enriched, period="daily")
        daily_count = load_item_area_summary(
            client, daily, "daily_item_area_summary", source_hash, args.batch_size
        )
        monthly_current = summarize_item_area(
            enrich_observations(
                current,
                pl.read_parquet(item_result.destination),
                pl.read_parquet(premise_result.destination),
            ),
            period="monthly",
        )
        monthly_count = load_item_area_summary(
            client, monthly_current, "monthly_item_area_summary", current_result.sha256, args.batch_size
        )
        monthly_previous = summarize_item_area(
            enrich_observations(
                previous,
                pl.read_parquet(item_result.destination),
                pl.read_parquet(premise_result.destination),
            ),
            period="monthly",
        )
        premise_daily = summarize_item_premise(
            recent_window(enriched, as_of, days=PREMISE_DETAIL_WINDOW_DAYS)
        )
        premise_summary_count = load_item_premise_summary(client, premise_daily, source_hash, args.batch_size)
        latest_premise = summarize_latest_premise(full_enriched, as_of)
        delete_latest_premise_before(client, as_of - timedelta(days=LATEST_PREMISE_MAX_AGE_DAYS))
        latest_premise_count = load_latest_premise(client, latest_premise, source_hash, args.batch_size)
        item_lookup_frame = pl.read_parquet(item_result.destination)
        component_codes = []
        for _, category, unit, name_rule in REFERENCE_BASKET_RULES:
            component_codes.append({
                int(row["item_code"])
                for row in item_lookup_frame.to_dicts()
                if str(row.get("item_category")) == category
                and normalize_basket_unit(row.get("unit")) == normalize_basket_unit(unit)
                and name_rule(str(row.get("item", "")).upper())
            })
        complete_premise_count = sum(
            all(any(int(row["item_code"]) in codes for row in premise_rows) for codes in component_codes)
            for _, premise_rows in itertools.groupby(
                premise_daily.sort("premise_code").to_dicts(), key=lambda row: row["premise_code"]
            )
        )
        insight_payload = build_daily_insight_payload(
            daily, as_of, item_lookup_frame, complete_premise_count
        )
        canonical_metric_date = date.fromisoformat(insight_payload["latest_metric_date"])
        reference_basket = insight_payload.get("reference_basket")
        if reference_basket is None:
            canonical_basket_count = 0
            print(
                "No complete reference basket is available in the current window; "
                "skipping canonical basket rows."
            )
        else:
            canonical_basket_count = load_daily_basket_summary(
                client,
                canonical_metric_date,
                insight_payload.get("states", []),
                reference_basket["basket_median_reference"],
                source_hash,
                args.batch_size,
                insight_payload["metric_snapshot_id"],
            )
        insight_bundle, insight_provider, insight_model, insight_failure_reason = generate_insight_bundle(insight_payload)
        insight_payload_with_status = {
            **insight_payload,
            "state_insights": insight_bundle["states"],
            "insight_generation": {
                "provider": insight_provider,
                "model": insight_model,
                "status": "generated" if insight_provider == "gemini" else "fallback",
                "failure_reason": insight_failure_reason,
            },
        }
        load_ai_insight(client, as_of, insight_payload_with_status, insight_bundle["general"], insight_provider, insight_model)
        monthly_context = load_recent_ai_insights(client, "monthly_summary", limit=5)
        monthly_payload = build_monthly_insight_payload(
            monthly_current,
            monthly_previous,
            date.fromisoformat(f"{current_result.source_month}-01"),
            monthly_context,
        )
        monthly_bundle, monthly_provider, monthly_model, monthly_failure_reason = generate_insight_bundle(
            monthly_payload, "monthly_summary"
        )
        monthly_payload["insight_generation"] = {
            "provider": monthly_provider,
            "model": monthly_model,
            "status": "generated" if monthly_provider == "gemini" else "fallback",
            "failure_reason": monthly_failure_reason,
        }
        load_ai_insight(
            client, date.fromisoformat(f"{current_result.source_month}-01"), monthly_payload,
            monthly_bundle["general"], monthly_provider, monthly_model, "monthly_summary"
        )
        print(
            f"Daily summary load complete: {item_count:,} items, {premise_count:,} premises, "
            f"{daily_count:,} daily, {monthly_count:,} monthly area summaries and "
            f"{premise_summary_count:,} recent premise summaries and {latest_premise_count:,} latest premise prices; "
            f"{canonical_basket_count:,} canonical basket rows; "
            f"insight provider: {insight_provider}"
        )
    elif args.command == "cleanup":
        if args.days < 1:
            parser.error("cleanup --days must be at least 1")
        as_of = date.fromisoformat(args.as_of) if args.as_of else date.today()
        client = get_client()
        cutoff = as_of - timedelta(days=args.days - 1)
        cleanup_daily_tables_before(client, cutoff)
        print(f"Cleanup complete: retained daily data from {cutoff.isoformat()} through {as_of.isoformat()}")
    elif args.command == "backfill-month":
        raw_dir = Path(args.raw_dir)
        source_month = date.fromisoformat(f"{args.month}-01")
        price_result = download_monthly_snapshot(raw_dir, source_month)
        item_result = download_lookup_snapshot("item", raw_dir)
        premise_result = download_lookup_snapshot("premise", raw_dir)
        prices = normalize_columns(pl.read_parquet(price_result.destination))
        if args.limit:
            prices = prices.head(args.limit)
        enriched = enrich_observations(
            prices,
            pl.read_parquet(item_result.destination),
            pl.read_parquet(premise_result.destination),
        )
        client = get_client()
        delete_monthly_summaries_before(
            client, months_before(date.today(), MONTHLY_SUMMARY_RETENTION_MONTHS - 1)
        )
        load_lookup(client, pl.read_parquet(item_result.destination), "item_lookup", args.batch_size)
        load_lookup(client, pl.read_parquet(premise_result.destination), "premise_lookup", args.batch_size)
        load_source_snapshot(client, {
            "source_name": "pricecatcher",
            "source_month": price_result.source_month,
            "source_url": price_result.source_url,
            "sha256": price_result.sha256,
            "rows_seen": prices.height,
            "retrieved_at_utc": price_result.retrieved_at_utc,
        })
        monthly = summarize_item_area(enriched, period="monthly")
        monthly_count = load_item_area_summary(
            client, monthly, "monthly_item_area_summary", price_result.sha256, args.batch_size
        )
        print(f"Backfill complete for {args.month}: {monthly_count:,} monthly summaries")
    elif args.command == "load-local":
        prices_path = Path(args.prices)
        metadata_path = prices_path.parent / "metadata.json"
        metadata = json.loads(metadata_path.read_text())
        prices = pl.read_parquet(prices_path)
        if args.limit:
            prices = prices.head(args.limit)
        client = get_client()
        item_count = load_lookup(client, pl.read_parquet(args.items), "item_lookup", args.batch_size)
        premise_count = load_lookup(client, pl.read_parquet(args.premises), "premise_lookup", args.batch_size)
        source_month = date.fromisoformat(f"{metadata['source_month']}-01")
        observation_count = load_observations(
            client, prices, source_month, metadata["sha256"], args.batch_size
        )
        print(f"Loaded {item_count} items, {premise_count} premises, {observation_count} observations")
    elif args.command == "load-summary-local":
        prices_path = Path(args.prices)
        metadata = json.loads((prices_path.parent / "metadata.json").read_text())
        prices = pl.read_parquet(prices_path)
        if args.limit:
            prices = prices.head(args.limit)
        enriched = enrich_observations(
            normalize_columns(prices),
            pl.read_parquet(args.items),
            pl.read_parquet(args.premises),
        )
        client = get_client()
        load_source_snapshot(client, {**metadata, "rows_seen": prices.height})
        daily = summarize_item_area(enriched, period="daily")
        monthly = summarize_item_area(enriched, period="monthly")
        daily_count = load_item_area_summary(
            client, daily, "daily_item_area_summary", metadata["sha256"], args.batch_size
        )
        monthly_count = load_item_area_summary(
            client, monthly, "monthly_item_area_summary", metadata["sha256"], args.batch_size
        )
        print(f"Loaded {daily_count:,} daily and {monthly_count:,} monthly summaries")


if __name__ == "__main__":
    main()
