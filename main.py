"""
Main CLI entrypoint for Blocket Sniper (Synchronous).
Provides two primary operational functions:
1. Data Gathering: Baseline collection, price-change tracking, sold/delisted ad detection, and TTL pruning.
2. Deal Finding: Continuous data gathering + 2-step filtering (deterministic keywords & Gemini Flash Lite AI) + Discord alerts.
"""

import argparse
import copy
import logging
from pathlib import Path
import random
import statistics
import sys
import time
from typing import Optional

from blocket_sniper.config import DEFAULT_CONFIG, Config, IPHONE_MODEL_MAP
from blocket_sniper.pipeline import SniperPipeline
from blocket_sniper.reports import get_variant_report_path, render_sold_comps_html


def setup_logging(verbose: bool = False) -> None:
    """Configure synchronous console logging format."""
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%H:%M:%S",
    )


def reset_database(db_path: str) -> None:
    """Safely delete the SQLite database and any journal files."""
    db_file = Path(db_path)
    if not db_file.exists():
        print(f"Database '{db_path}' does not exist. Nothing to remove.")
        return

    try:
        associated_files = [
            db_file,
            Path(f"{db_path}-journal"),
            Path(f"{db_path}-wal"),
            Path(f"{db_path}-shm"),
        ]
        for file in associated_files:
            if file.exists():
                file.unlink()
                print(f"Deleted: {file.name}")
        print("Database reset successful. Next run will start with a fresh cache.")
    except PermissionError:
        print("Permission Denied: Ensure no other processes are locking the database.")
        sys.exit(1)


def print_banner(mode: str, model_name: str) -> None:
    """Print visually distinct startup banner."""
    print("=" * 70)
    print("  BLOCKET SNIPER - SYNCHRONOUS MARKETPLACE TRACKER & ARBITRAGE BOT")
    print(f"  Mode:  {mode.upper()}")
    print(f"  Model: {model_name}")
    print("=" * 70)


def run_gather(pipeline: SniperPipeline, fetch_descriptions: bool = True) -> None:
    """Execute Mode 1: Data Gathering & Sold-Only Market Baseline."""
    print("\n[1/4] Enforcing 30-day TTL expiration and fetching active ads from Blocket...")
    results = pipeline.run_gather_cycle(fetch_descriptions=fetch_descriptions)

    print("\n" + "=" * 70)
    print("  DATA GATHERING SUMMARY")
    print("=" * 70)
    print(f"  Total Active Ads Fetched:      {results['fetched_count']}")
    print(f"  New Listings Added to DB:      {results['new_count']}")
    print(f"  Price Adjustments Tracked:     {results['price_changed_count']}")
    print(f"  Items Confirmed Sold:          {results['sold_count']}")
    print(f"  Items Expired (TTL):           {results.get('expired_count', 0)}")

    stats = results.get("market_stats", {})
    if stats:
        print("-" * 70)
        print("  SOLD-ONLY MARKET REFERENCE BASELINE:")
        print(f"  Total Ads Tracked in DB:       {stats.get('total_tracked', 0)}")
        print(f"  Currently Active in Market:    {stats.get('active', 0)}")
        print(f"  Total Confirmed Sold:          {stats.get('sold', 0)}")
        print(f"  Total Expired (TTL):           {stats.get('expired', 0)}")
        if stats.get("median_price"):
            print(f"  Sold Median Price:             {stats['median_price']:,.0f} SEK (n={stats.get('sample_size', 0)})")
            print(f"  Sold Price Range:              {stats.get('min_price', 0):,} - {stats.get('max_price', 0):,} SEK")
        else:
            print("  Sold Median Price:             Pending more sold data (run gather daily to build baseline)")
    print("=" * 70 + "\n")


def run_deal_finder(pipeline: SniperPipeline, poll_interval: Optional[int] = None, run_once: bool = True) -> None:
    """Execute Mode 2: Two-Step Deal Finding with Gemini AI + Discord Alerts."""
    effective_interval = poll_interval if poll_interval is not None else 300

    while True:
        print("\n[1/3] Updating market database and evaluating new/price-dropped deals...")
        deals = pipeline.run_deal_finder_cycle()

        print("\n" + "=" * 70)
        if deals:
            print(f"  🎯 FOUND {len(deals)} VERIFIED DEALS:")
            print("=" * 70)
            for item in deals:
                price_str = f"{item.price:,} SEK".replace(",", " ") if item.price is not None else "Price not set"
                print(f"\n  • [{item.id}] {item.heading}")
                print(f"    Asking Price:  {price_str}")
                print(f"    Device Key:    {item.phone_key or 'Standard'}")
                print(f"    Blocket URL:   {item.url}")
                if item.phone_key:
                    print(f"    Compare Comps: python main.py sold --model \"{item.phone_key}\"")
                if item.ai_reason:
                    print(f"    AI Evaluation: {item.ai_reason}")
        else:
            print("  No new verified deals matching criteria in this cycle.")
            print("=" * 70)

        if run_once:
            break

        sleep_seconds = max(1.0, effective_interval * random.uniform(0.85, 1.15))
        print(f"\nWaiting ~{sleep_seconds:.0f}s (base {effective_interval}s ±15% jitter) before next polling cycle (Ctrl+C to stop)...")
        try:
            time.sleep(sleep_seconds)
        except KeyboardInterrupt:
            print("\nPolling stopped by user.")
            break


def print_stats(pipeline: SniperPipeline, model_name: str) -> None:
    """Display detailed sold-only market statistics for the target model."""
    stats = pipeline.storage.get_market_statistics(
        model_or_key=model_name,
        min_price=pipeline.config.filter.min_price,
        min_samples=pipeline.config.storage.min_sold_samples,
        window_days=pipeline.config.storage.median_window_days,
        max_samples=pipeline.config.storage.median_max_samples,
        fallback_days=pipeline.config.storage.median_fallback_days,
    )
    print("\n" + "=" * 70)
    print(f"  MARKET ANALYTICS FOR: {model_name}")
    print("=" * 70)
    print(f"  Total Ads Tracked:         {stats.get('total_tracked', 0)}")
    print(f"  Currently Active Listings: {stats.get('active', 0)}")
    print(f"  Confirmed Sold Listings:   {stats.get('sold', 0)}")
    print(f"  Expired Listings (TTL):    {stats.get('expired', 0)}")
    print(f"  Price Drops Recorded:      {stats.get('price_drops_recorded', 0)}")
    if stats.get("median_price"):
        print(f"  Sold Median Price:         {stats['median_price']:,.0f} SEK (n={stats.get('sample_size', 0)})")
        print(f"  Sold Lowest Price:         {stats.get('min_price', 0):,} SEK")
        print(f"  Sold Highest Price:        {stats.get('max_price', 0):,} SEK")
    else:
        print("  Sold Median Price:         Insufficient sold data")
    print("=" * 70 + "\n")


def print_sold_comps(
    pipeline: SniperPipeline,
    model_input: Optional[str],
    write_html: bool = False,
) -> None:
    """Display the exact sold listings that count toward a phone_key's rolling median."""
    min_price = pipeline.config.filter.min_price
    min_samples = pipeline.config.storage.min_sold_samples
    window_days = pipeline.config.storage.median_window_days
    max_samples = pipeline.config.storage.median_max_samples
    fallback_days = pipeline.config.storage.median_fallback_days

    resolved_key = (
        pipeline.storage.resolve_sold_phone_key(model_input)
        if model_input
        else None
    )

    if resolved_key:
        comps = pipeline.storage.get_sold_baseline_listings(
            phone_key=resolved_key,
            min_price=min_price,
            min_samples=min_samples,
            window_days=window_days,
            max_samples=max_samples,
            fallback_days=fallback_days,
        )
        prices = [c["price"] for c in comps]
        median_price = float(statistics.median(prices)) if prices else None

        print("\n" + "=" * 70)
        print(f"  SOLD BASELINE COMPS FOR: {resolved_key}")
        print("=" * 70)
        if comps:
            status_note = "READY" if len(comps) >= min_samples else f"NEEDS {min_samples - len(comps)} MORE FOR DEAL-FINDER"
            print(f"  Counted Sold Listings: {len(comps)} ({status_note})")
            print(f"  Rolling Median Price:  {median_price:,.0f} SEK (range {min(prices):,} - {max(prices):,} SEK)".replace(",", " "))
            print("-" * 70)
            for idx, comp in enumerate(comps, start=1):
                price_str = f"{comp['price']:,} SEK".replace(",", " ")
                drop_note = ""
                if comp.get("initial_price") and comp["initial_price"] > comp["price"]:
                    drop_note = f" (dropped from {comp['initial_price']:,} SEK)".replace(",", " ")
                print(f"\n  [{idx}] [{comp['id']}] {comp['heading']}")
                print(f"      Sold Price:  {price_str}{drop_note}")
                print(f"      Sold At:     {comp.get('sold_at') or 'Unknown'} | Location: {comp.get('location') or 'Unknown'}")
                print(f"      URL:         {comp.get('url')}")
                desc = (comp.get("description") or "").strip()
                if desc:
                    indented = "\n                   ".join(desc.splitlines())
                    print(f"      Description: {indented}")
                else:
                    print("      Description: (not fetched)")
                photos = comp.get("image_urls") or []
                if photos:
                    print(f"      Photos ({len(photos)}):")
                    for photo_url in photos:
                        print(f"        - {photo_url}")
                else:
                    print("      Photos:      (none stored)")

            if write_html:
                reports_root = Path(pipeline.config.storage.reports_dir or "reports")
                out_path = render_sold_comps_html(
                    resolved_key,
                    comps,
                    median_price if len(comps) >= min_samples else None,
                    get_variant_report_path(reports_root, resolved_key),
                    min_samples=min_samples,
                )
                print(f"\n  HTML comparison saved: {out_path.resolve().as_uri()}")
        else:
            print("  No valid sold listings in the rolling median window.")
        print("=" * 70 + "\n")
        return

    # Broad family (e.g. "iPhone 16") or no --model -> print per-variant breakdown
    variants = pipeline.storage.get_sold_variants_summary(
        model_filter=model_input,
        min_price=min_price,
        min_samples=min_samples,
        window_days=window_days,
        max_samples=max_samples,
        fallback_days=fallback_days,
    )
    title = f"SOLD VARIANTS MATCHING: {model_input}" if model_input else "ALL SOLD VARIANTS IN ROLLING BASELINE"
    print("\n" + "=" * 70)
    print(f"  {title}")
    print("=" * 70)
    if not variants:
        print("  No sold listings found matching that filter.")
    else:
        for v in variants:
            status = "READY" if v["ready"] else f"{v['count']}/{min_samples}"
            med = f"{v['median_price']:,.0f} SEK".replace(",", " ")
            rng = f"{v['min_price']:,}-{v['max_price']:,}".replace(",", " ")
            print(f"  {v['phone_key']:<26} n={v['count']:<3} [{status:<5}]  median: {med:<10} ({rng})")
        print("\n  Inspect descriptions & photos for one exact variant with:")
        print(f"    python main.py sold --model \"{variants[0]['phone_key']}\"")
        print(f"    python main.py sold --model \"{variants[0]['phone_key']}\" --html")
    print("=" * 70 + "\n")


def build_parser() -> argparse.ArgumentParser:
    """Construct CLI argument parser."""
    parser = argparse.ArgumentParser(
        description="Blocket Sniper: Synchronous iPhone marketplace tracker and deal finder.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  # 1. Gather baseline data for iPhone 13 (run once a day)
  python main.py gather --model "iPhone 13"

  # 2. Find deals on iPhone 15 with 15% discount threshold
  python main.py find-deals --model "iPhone 15" --min-discount 15

  # 3. Continuous deal-finder polling every 5 minutes
  python main.py find-deals --model "iPhone 15" --poll-interval 300 --no-once

  # 4. View current market statistics from the database
  python main.py stats --model "iPhone 13"

  # 5. Inspect sold listings (descriptions & photos) counting toward a variant's median
  python main.py sold --model "iPhone 16 Pro 128GB"
  python main.py sold --model "iPhone 16 Pro 128GB" --html

  # 6. Re-evaluate stored listings against updated filter rules
  python main.py refilter

  # 7. Prune database of ads older than 30 days
  python main.py cleanup --ttl-days 30
        """,
    )

    parser.add_argument(
        "subcommand",
        nargs="?",
        choices=["gather", "find-deals", "stats", "sold", "refilter", "cleanup"],
        help="Command to run: 'gather', 'find-deals', 'stats', 'sold', 'refilter', or 'cleanup'.",
    )

    parser.add_argument(
        "--mode",
        choices=["gather", "find-deals"],
        help="Explicitly set operational mode (alternative to positional command).",
    )

    parser.add_argument(
        "--model", "-m",
        type=str,
        default=None,
        help="Target iPhone model to track (e.g. 'iPhone 13', 'iPhone 14', 'iPhone 15', or short '13').",
    )

    parser.add_argument(
        "--pages", "-p",
        type=int,
        default=None,
        help="Number of search result pages to fetch (default: 5).",
    )

    parser.add_argument(
        "--ttl-days",
        type=int,
        default=None,
        help="TTL window in days before active ads expire (default: 30).",
    )

    parser.add_argument(
        "--min-discount",
        type=float,
        default=None,
        help="Minimum discount percentage vs median price to qualify as a deal (default: 15.0%%).",
    )

    parser.add_argument(
        "--poll-interval",
        type=int,
        default=None,
        help="Seconds to wait between polling cycles in continuous mode (default: 300 when --no-once is set).",
    )

    parser.add_argument(
        "--once",
        action="store_true",
        default=True,
        help="Run a single cycle and exit (default).",
    )

    parser.add_argument(
        "--no-once",
        dest="once",
        action="store_false",
        help="Run indefinitely in a loop with --poll-interval (defaults to 300s).",
    )

    parser.add_argument(
        "--fetch-descriptions",
        dest="fetch_descriptions",
        action="store_true",
        default=True,
        help="Fetch full ad descriptions for new ads during gather cycle (default: enabled).",
    )

    parser.add_argument(
        "--no-fetch-descriptions",
        dest="fetch_descriptions",
        action="store_false",
        help="Skip fetching ad descriptions during gather cycle.",
    )

    parser.add_argument(
        "--html",
        action="store_true",
        help="Export sold baseline comps (descriptions & photos) to an HTML file in reports/.",
    )

    parser.add_argument(
        "--reset-db",
        action="store_true",
        help="Delete the local SQLite database and exit.",
    )

    parser.add_argument(
        "--verbose", "-v",
        action="store_true",
        help="Enable detailed debug logging.",
    )

    return parser


def main() -> None:
    """Synchronous application entrypoint."""
    parser = build_parser()
    args = parser.parse_args()

    # Handle database reset before anything else
    if args.reset_db:
        confirm = input("WARNING: This will delete all cached listings and price history. Continue? [y/N]: ")
        if confirm.strip().lower() == "y":
            reset_database(DEFAULT_CONFIG.storage.db_path)
        else:
            print("Database reset aborted.")
        sys.exit(0)

    setup_logging(args.verbose)

    # Clone default configuration to apply runtime overrides
    config = copy.deepcopy(DEFAULT_CONFIG)

    # 1. Configure target model if specified
    if args.model:
        config.set_iphone_model(args.model)

    # 2. Configure page limit
    if args.pages is not None:
        config.search.max_pages = args.pages

    # 3. Configure TTL window
    if args.ttl_days is not None:
        config.storage.ttl_days = args.ttl_days

    # 4. Configure discount threshold
    if args.min_discount is not None:
        config.ai.min_discount_pct = args.min_discount

    # 5. Determine mode: positional subcommand takes priority, then --mode, then config.mode
    active_mode = args.subcommand or args.mode or config.mode
    config.mode = active_mode

    # Initialize the synchronous pipeline
    with SniperPipeline(config) as pipeline:
        if active_mode == "cleanup":
            print(f"Enforcing TTL cleanup for ads older than {config.storage.ttl_days} days...")
            deleted = pipeline.storage.cleanup_ttl(config.storage.ttl_days)
            pipeline.sync_reports()
            print(f"Cleanup complete. Pruned {deleted} expired records.")
            return

        if active_mode == "stats":
            print_stats(pipeline, config.search.model_name)
            return

        if active_mode == "sold":
            print_sold_comps(
                pipeline,
                config.search.model_name if args.model else None,
                write_html=args.html,
            )
            return

        if active_mode == "refilter":
            res = pipeline.storage.refilter_listings(pipeline.filter)
            rep = pipeline.sync_reports()
            print(
                f"Refilter complete: checked {res['total_checked']} ads "
                f"(+{res['newly_passed']} passed, {res['newly_failed']} failed, "
                f"{res['keys_updated']} keys updated). "
                f"Synced {rep['variants']} report(s)."
            )
            return

        print_banner(active_mode, config.search.model_name)

        if active_mode == "gather":
            run_gather(pipeline, fetch_descriptions=args.fetch_descriptions)
        elif active_mode == "find-deals":
            run_deal_finder(pipeline, poll_interval=args.poll_interval, run_once=args.once)
        else:
            print(f"Unknown mode: {active_mode}. Use 'gather' or 'find-deals'.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nProcess stopped by user.")
        sys.exit(0)
