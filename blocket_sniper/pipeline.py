"""
Synchronous pipeline orchestrator for Blocket Sniper.
Coordinates data gathering, price-change tracking, sold/delisted detection,
two-tier deal filtering (Step 1 Deterministic + Step 2 Gemini Flash Lite),
and robust Discord notifications.
"""

import json
import logging
import time
from typing import Any, Dict, List, Optional, Set

from blocket_sniper.ai_evaluator import GeminiEvaluator
from blocket_sniper.client import BlocketIngestor
from blocket_sniper.config import DEFAULT_CONFIG, Config
from blocket_sniper.discord_notifier import DiscordNotifier
from blocket_sniper.filters import DeterministicFilter
from blocket_sniper.models import Listing
from blocket_sniper.storage import StorageManager

logger = logging.getLogger("BlocketSniper.Pipeline")


class SniperPipeline:
    """
    Synchronous end-to-end marketplace pipeline:
    1. Market Data Gathering & Continuous DB Updates (new ads, price changes, sold status, TTL pruning).
    2. Step 1 Deterministic Keyword & Battery Health Filtering.
    3. Step 2 Gemini Flash Lite AI Deal Evaluation using historical market median.
    4. Discord Webhook alerts with error containment and retry guarantees.
    """

    def __init__(self, config: Optional[Config] = None) -> None:
        self.config = config or DEFAULT_CONFIG
        self.storage = StorageManager(self.config.storage.db_path)
        self.ingestor = BlocketIngestor(
            client_config=self.config.client,
            search_config=self.config.search,
        )
        self.filter = DeterministicFilter(self.config.filter)
        self.ai_evaluator = GeminiEvaluator(self.config.ai)
        self.discord_notifier = DiscordNotifier(self.config.discord)

    def run_gather_cycle(self, fetch_descriptions: bool = False) -> Dict[str, Any]:
        """
        Functionality 1: Gather marketplace baseline data and track lifecycle.
        - Enforces TTL database cleanup.
        - Fetches active listings from Blocket API.
        - Syncs with database (detects new listings and price adjustments).
        - Detects sold/expired listings (listings in DB no longer in API fetch).
        - Updates historical prices.
        """
        logger.info(
            "=== Starting Data Gathering Cycle for %s (Model ID: %s) ===",
            self.config.search.model_name,
            self.config.search.model,
        )

        # Step 1: Enforce TTL data retention window
        deleted_ttl = self.storage.cleanup_ttl(self.config.storage.ttl_days)

        # Step 2: Fetch active marketplace ads across pages
        raw_docs = self.ingestor.fetch_all_search_pages(
            brand=self.config.search.brand,
            category=self.config.search.category,
            model=self.config.search.model,
            query=self.config.search.query,
            max_pages=self.config.search.max_pages,
        )

        if not raw_docs:
            logger.warning("No listings returned from Blocket search endpoint.")
            return {
                "fetched_count": 0,
                "new_count": 0,
                "price_changed_count": 0,
                "sold_count": 0,
                "ttl_pruned": deleted_ttl,
            }

        # Step 3: Convert API documents into typed Listing instances
        listings: List[Listing] = []
        for doc in raw_docs:
            item = Listing.from_api_doc(doc, model_hint=self.config.search.model_name)
            if item:
                listings.append(item)

        current_active_ids: Set[str] = {item.id for item in listings}
        logger.info("Found %d active listings in current fetch.", len(listings))

        # Step 4: Synchronize active listings with SQLite database
        sync_results = self.storage.sync_active_listings(listings)
        new_ads = sync_results["new"]
        price_changed_ads = sync_results["price_changed"]

        logger.info(
            "Database Sync: %d new listings added, %d price changes recorded, %d unchanged.",
            len(new_ads),
            len(price_changed_ads),
            len(sync_results["unchanged"]),
        )

        # Log details of price drops/changes
        for pc in price_changed_ads:
            direction = "DROPPED" if pc["new_price"] < pc["old_price"] else "INCREASED"
            logger.info(
                "Price %s on [%s] '%s': %s -> %s SEK",
                direction,
                pc["id"],
                pc["heading"],
                pc["old_price"],
                pc["new_price"],
            )

        # Step 5: Detect sold or expired listings
        # Compare today's fetched active IDs against database active listings
        sold_ads = self.storage.mark_disappeared_as_sold(
            current_active_ids=current_active_ids,
            model_name=self.config.search.model_name,
        )

        if sold_ads:
            logger.info("Detected %d ads that sold or were delisted:", len(sold_ads))
            for sold in sold_ads:
                price_str = f"{sold['last_known_price']} SEK" if sold["last_known_price"] else "N/A"
                logger.info(
                    "Item Sold/Expired: [%s] '%s' (Last known price: %s)",
                    sold["id"],
                    sold["heading"],
                    price_str,
                )

        # Step 6: Fetch descriptions if explicitly requested
        if fetch_descriptions:
            for new_item_info in new_ads:
                ad_id = new_item_info["id"]
                matching_listing = next((l for l in listings if l.id == ad_id), None)
                if matching_listing and not matching_listing.description:
                    desc = self.ingestor.fetch_ad_description(ad_id, url=matching_listing.url)
                    matching_listing.description = desc
                    passes_det = self.filter.check_detail(matching_listing)
                    self.storage.update_ad_details(ad_id, desc, passes_det)
                    time.sleep(self.config.client.delay_between_requests)

        stats = self.storage.get_market_statistics(
            model_or_key=self.config.search.model_name,
            min_price=self.config.filter.min_price,
        )

        logger.info(
            "Market Baseline for %s: %d total recorded, %d active, %d sold/expired, median price: %s SEK.",
            self.config.search.model_name,
            stats["total_tracked"],
            stats["active"],
            stats["sold_or_expired"],
            f"{stats['median_price']:,.0f}" if stats["median_price"] else "N/A",
        )

        return {
            "fetched_count": len(listings),
            "new_count": len(new_ads),
            "price_changed_count": len(price_changed_ads),
            "sold_count": len(sold_ads),
            "ttl_pruned": deleted_ttl,
            "market_stats": stats,
            "listings": listings,
        }

    def run_deal_finder_cycle(self) -> List[Listing]:
        """
        Functionality 2: Continuous Data Gathering + Two-Step Deal Finding.
        1. Keeps gathering market data & updating database.
        2. Step 1: Filters out broken/defective ads and bad battery health (<80%).
        3. Step 2: Uses Gemini Flash Lite AI with historical median to verify real deals.
        4. Sends rich Discord webhook embeds and manages retries if network fails.
        """
        logger.info("=== Starting Deal Finder Cycle ===")

        # Step A: Update database & market reference with latest listings
        gather_res = self.run_gather_cycle()
        active_listings: List[Listing] = gather_res.get("listings", [])

        if not active_listings:
            logger.info("No active listings to evaluate.")
            return []

        # Step B: Identify candidate listings to evaluate
        verified_deals: List[Listing] = []

        for listing in active_listings:
            # 1. Step 1 Deterministic Filtering: Fast summary check (title & min price)
            passes_summary, reason = DeterministicFilter.evaluate_summary(
                listing.heading, listing.price, self.config.filter.min_price
            )
            if not passes_summary:
                continue

            # Ensure ad description is present
            if not listing.description:
                listing.description = self.ingestor.fetch_ad_description(
                    listing.id, url=listing.url
                )
                time.sleep(self.config.client.delay_between_requests)

            # Step 1 Deep Description Filter (defect keywords, locks, battery health < 80%)
            passes_detail, detail_reason = DeterministicFilter.evaluate_detail(
                listing.description
            )
            if not passes_detail:
                logger.debug("Ad [%s] rejected by Step 1: %s", listing.id, detail_reason)
                self.storage.update_ad_details(listing.id, listing.description, False)
                continue

            self.storage.update_ad_details(listing.id, listing.description, True)
            listing.passed_filter = True

            # 2. Step 2: Historical Median Baseline & Gemini Flash Lite AI Evaluation
            phone_key = listing.phone_key or listing.heading
            historical_median = self.storage.get_historical_median_price(
                phone_key=phone_key,
                fallback_model=listing.model_name or self.config.search.model_name,
                min_price=self.config.filter.min_price,
            )

            if not historical_median or listing.price is None:
                logger.debug("No historical median price available yet for '%s'. Skipping deal evaluation.", phone_key)
                continue

            # Compare asking price to historical median
            discount_pct = ((historical_median - listing.price) / historical_median) * 100.0

            if discount_pct < self.config.ai.min_discount_pct:
                logger.debug(
                    "Ad [%s] price %d SEK is not discounted enough vs median %d SEK (%.1f%% < %.1f%%)",
                    listing.id,
                    listing.price,
                    int(historical_median),
                    discount_pct,
                    self.config.ai.min_discount_pct,
                )
                continue

            logger.info(
                "Potential Deal Detected: [%s] '%s' asking %d SEK vs median %d SEK (%.1f%% discount). Invoking AI...",
                listing.id,
                listing.heading,
                listing.price,
                int(historical_median),
                discount_pct,
            )

            # Call Gemini Flash Lite
            ai_result = self.ai_evaluator.evaluate_deal(listing, historical_median)
            is_deal = ai_result.get("is_deal", False)
            ai_reason = ai_result.get("reason", "No reason provided.")
            deal_score = ai_result.get("deal_score")

            self.storage.record_ai_result(
                ad_id=listing.id,
                is_deal=is_deal,
                ai_data_json=json.dumps(ai_result),
            )

            if is_deal:
                listing.is_deal = True
                listing.ai_reason = ai_reason
                listing.deal_score = deal_score
                verified_deals.append(listing)

                logger.info(
                    "✅ VERIFIED DEAL! [%s] '%s' - %d SEK (Median: %d SEK, -%.1f%%)\nReason: %s",
                    listing.id,
                    listing.heading,
                    listing.price,
                    int(historical_median),
                    discount_pct,
                    ai_reason,
                )

                # Send Discord Webhook Alert
                sent = self.discord_notifier.send_deal_notification(
                    listing=listing,
                    historical_median=historical_median,
                    discount_pct=discount_pct,
                    ai_reason=ai_reason,
                    deal_score=deal_score,
                )
                if sent:
                    self.storage.mark_discord_notified(listing.id)
                else:
                    logger.warning("Discord alert failed for [%s]; marked to retry next cycle.", listing.id)

        # Step C: Retry any unnotified deals from prior cycles
        self.retry_unnotified_deals()

        logger.info("Cycle complete. Identified %d verified deals.", len(verified_deals))
        return verified_deals

    def retry_unnotified_deals(self) -> None:
        """
        Retry sending Discord alerts for any verified deals that previously failed.
        Ensures transient network errors never lose a notification.
        """
        unnotified = self.storage.get_unnotified_deals()
        if not unnotified:
            return

        logger.info("Retrying Discord notifications for %d unnotified deal(s)...", len(unnotified))
        for deal in unnotified:
            median = self.storage.get_historical_median_price(
                deal.phone_key or deal.heading,
                fallback_model=deal.model_name,
                min_price=self.config.filter.min_price,
            ) or (deal.price or 0)

            discount_pct = 0.0
            if median > 0 and deal.price is not None:
                discount_pct = ((median - deal.price) / median) * 100.0

            sent = self.discord_notifier.send_deal_notification(
                listing=deal,
                historical_median=median,
                discount_pct=discount_pct,
                ai_reason=deal.ai_reason or "Verified deal (retry).",
                deal_score=deal.deal_score,
            )
            if sent:
                self.storage.mark_discord_notified(deal.id)
                logger.info("Retry succeeded for ad [%s].", deal.id)

    def run_cycle(self) -> List[Listing]:
        """
        Run a single cycle according to the configured mode ('gather' or 'find-deals').
        Maintains backward compatibility with earlier pipeline invocations.
        """
        if self.config.mode == "gather":
            res = self.run_gather_cycle()
            return res.get("listings", [])
        else:
            return self.run_deal_finder_cycle()

    def shutdown(self) -> None:
        """Close network session and database connections."""
        self.ingestor.close()
        self.storage.close()

    def __enter__(self) -> "SniperPipeline":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.shutdown()
