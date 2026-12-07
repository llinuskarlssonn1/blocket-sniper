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
import sys
import time
from typing import Optional

from blocket_sniper.config import DEFAULT_CONFIG, Config, IPHONE_MODEL_MAP
from blocket_sniper.pipeline import SniperPipeline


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


def run_gather(pipeline: SniperPipeline, fetch_descriptions: bool = False) -> None:
    """Execute Functionality 1: Data Gathering & Market Baseline."""
    print("\n[1/4] Running TTL cleanup and fetching active ads from Blocket...")
    results = pipeline.run_gather_cycle(fetch_descriptions=fetch_descriptions)

    print("\n" + "=" * 70)
    print("  DATA GATHERING SUMMARY")
    print("=" * 70)
    print(f"  Total Active Ads Fetched:      {results['fetched_count']}")
    print(f"  New Listings Added to DB:      {results['new_count']}")
    print(f"  Price Adjustments Tracked:     {results['price_changed_count']}")
    print(f"  Items Marked as Sold/Expired:  {results['sold_count']}")
    if results.get("ttl_pruned", 0) > 0:
        print(f"  Old Listings Pruned (TTL):     {results['ttl_pruned']}")

    stats = results.get("market_stats", {})
    if stats:
        print("-" * 70)
        print("  MARKET REFERENCE BASELINE:")
        print(f"  Total Ads Tracked in DB:       {stats.get('total_tracked', 0)}")
        print(f"  Currently Active in Market:    {stats.get('active', 0)}")
        print(f"  Total Sold / Ended:            {stats.get('sold_or_expired', 0)}")
        if stats.get("median_price"):
            print(f"  Historical Median Price:       {stats['median_price']:,.0f} SEK")
            print(f"  Price Range:                   {stats.get('min_price', 0):,} - {stats.get('max_price', 0):,} SEK")
        else:
            print("  Historical Median Price:       Pending more data (run gather daily to build baseline)")
    print("=" * 70 + "\n")


def run_deal_finder(pipeline: SniperPipeline, poll_interval: Optional[int] = None, run_once: bool = True) -> None:
    """Execute Functionality 2: Two-Step Deal Finding with Gemini AI + Discord Alerts."""
    while True:
        print("\n[1/3] Updating market database and evaluating deals...")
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
                if item.ai_reason:
                    print(f"    AI Evaluation: {item.ai_reason}")
        else:
            print("  No new verified deals matching criteria in this cycle.")
            print("=" * 70)

        if run_once or not poll_interval:
            break

        print(f"\nWaiting {poll_interval}s before next polling cycle (Ctrl+C to stop)...")
        try:
            time.sleep(poll_interval)
        except KeyboardInterrupt:
            print("\nPolling stopped by user.")
            break


def print_stats(pipeline: SniperPipeline, model_name: str) -> None:
    """Display detailed statistics for the target model."""
    stats = pipeline.storage.get_market_statistics(
        model_or_key=model_name,
        min_price=pipeline.config.filter.min_price,
    )
    print("\n" + "=" * 70)
    print(f"  MARKET ANALYTICS FOR: {model_name}")
    print("=" * 70)
    print(f"  Total Ads Tracked:         {stats.get('total_tracked', 0)}")
    print(f"  Currently Active Listings: {stats.get('active', 0)}")
    print(f"  Sold / Delisted Listings:  {stats.get('sold_or_expired', 0)}")
    print(f"  Price Drops Recorded:      {stats.get('price_drops_recorded', 0)}")
    if stats.get("median_price"):
        print(f"  Historical Median Price:   {stats['median_price']:,.0f} SEK")
        print(f"  Historical Lowest Price:   {stats.get('min_price', 0):,} SEK")
        print(f"  Historical Highest Price:  {stats.get('max_price', 0):,} SEK")
    else:
        print("  Median Price:              Insufficient data")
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

  # 5. Prune database of ads older than 30 days
  python main.py cleanup --ttl-days 30
        """,
    )

    parser.add_argument(
        "subcommand",
        nargs="?",
        choices=["gather", "find-deals", "stats", "cleanup"],
        help="Command to run: 'gather' (baseline data), 'find-deals' (deal sniper), 'stats', or 'cleanup'.",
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
        help="TTL window in days for retaining ads before pruning (default: 60).",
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
        help="Seconds to wait between polling cycles in continuous mode (e.g. 300 for 5 min).",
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
        help="Run indefinitely in a loop with --poll-interval.",
    )

    parser.add_argument(
        "--fetch-descriptions",
        action="store_true",
        help="Fetch full ad descriptions during gather cycle (default: only fetch during deal-finder).",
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
            print(f"Cleanup complete. Pruned {deleted} expired records.")
            return

        if active_mode == "stats":
            print_stats(pipeline, config.search.model_name)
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
