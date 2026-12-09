"""
Synchronous pipeline orchestrator for Blocket Sniper.
Coordinates data gathering, 30-day TTL expiration, 2-cycle sold detection,
two-tier deal filtering (Step 1 Deterministic + Step 2 Gemini Flash Lite),
and robust Discord notifications.
"""

import json
import logging
from typing import Any, Dict, List, Optional, Set

from blocket_sniper.ai_evaluator import GeminiEvaluator
from blocket_sniper.client import BlocketIngestor
from blocket_sniper.config import DEFAULT_CONFIG, Config
from blocket_sniper.discord_notifier import DiscordNotifier
from blocket_sniper.filters import DeterministicFilter
from blocket_sniper.models import Listing
from blocket_sniper.reports import sync_sold_reports
from blocket_sniper.storage import StorageManager

logger = logging.getLogger("BlocketSniper.Pipeline")


class SniperPipeline:
    """
    Synchronous end-to-end marketplace pipeline:
    1. Market Data Gathering & Continuous DB Updates (TTL expiration, new ads,
       price changes, 2-cycle sold detection).
    2. Step 1 Deterministic Keyword & Battery Health Filtering.
    3. Step 2 Gemini Flash Lite AI Deal Evaluation using sold-only market median.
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

    @staticmethod
    def _dedupe_listings_by_id(listings: List[Listing]) -> List[Listing]:
        """Preserve order while removing duplicate listings by ad ID."""
        seen: Set[str] = set()
        unique: List[Listing] = []
        for item in listings:
            if item.id not in seen:
                seen.add(item.id)
                unique.append(item)
        return unique

    def run_gather_cycle(self, fetch_descriptions: bool = True) -> Dict[str, Any]:
        """
        Mode 1 (gather): Maintain database and build/update the sold-only price baseline.
        1. Enforce TTL expiration (active >= ttl_days -> expired) before sold detection.
        2. Fetch active listings from Blocket API.
        3. Sync with SQLite: insert new listings, update last_known_price, reset missed_cycles=0.
        4. Increment missed_cycles on missing active ads; mark sold once missed_cycles >= 2.
        5. Return counts, updated sold-only market stats, new_listings, and price_dropped_listings.
        Must NOT run AI evaluation or send Discord alerts.
        """
        logger.info(
            "=== Starting Data Gathering Cycle for %s (Model ID: %s) ===",
            self.config.search.model_name,
            self.config.search.model,
        )

        # Step 1: Enforce TTL expiration BEFORE sold detection
        expired_count = self.storage.expire_old_listings(self.config.storage.ttl_days)

        # Step 2: Fetch active marketplace ads across pages
        raw_docs = self.ingestor.fetch_all_search_pages(
            brand=self.config.search.brand,
            category=self.config.search.category,
            model=self.config.search.model,
            query=self.config.search.query,
            locations=self.config.search.locations,
            max_pages=self.config.search.max_pages,
        )

        if not raw_docs:
            logger.warning("No listings returned from Blocket search endpoint; skipping sold detection.")
            stats = self._get_market_stats()
            self.sync_reports()
            return {
                "fetched_count": 0,
                "new_count": 0,
                "price_changed_count": 0,
                "price_dropped_count": 0,
                "sold_count": 0,
                "expired_count": expired_count,
                "market_stats": stats,
                "listings": [],
                "new_listings": [],
                "price_dropped_listings": [],
            }

        # Step 3: Convert API documents into deduplicated Listing instances
        parsed: List[Listing] = []
        for doc in raw_docs:
            item = Listing.from_api_doc(doc, model_hint=self.config.search.model_name)
            if item:
                parsed.append(item)
        listings = self._dedupe_listings_by_id(parsed)
        listings_by_id = {item.id: item for item in listings}
        current_active_ids: Set[str] = set(listings_by_id.keys())

        logger.info("Found %d active listings in current fetch.", len(listings))

        # Step 4: Synchronize active listings with SQLite database
        sync_results = self.storage.sync_active_listings(listings)
        new_ads = sync_results["new"]
        price_changed_ads = sync_results["price_changed"]
        price_dropped_ads = sync_results["price_dropped"]

        new_listings = [
            listings_by_id[entry["id"]]
            for entry in new_ads
            if entry["id"] in listings_by_id
        ]
        price_dropped_listings = [
            listings_by_id[entry["id"]]
            for entry in price_dropped_ads
            if entry["id"] in listings_by_id
        ]

        logger.info(
            "Database Sync: %d new listings added, %d price changes (%d drops), %d unchanged.",
            len(new_ads),
            len(price_changed_ads),
            len(price_dropped_ads),
            len(sync_results["unchanged"]),
        )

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

        # Optional description fetch for new/price-dropped ads during standalone gather
        if fetch_descriptions:
            candidates = self._dedupe_listings_by_id(new_listings + price_dropped_listings)
            for candidate in candidates:
                passes_summary, _ = self.filter.evaluate_summary_listing(candidate)
                if not passes_summary:
                    candidate.passed_filter = False
                    self.storage.mark_filter_failed(candidate.id)
                    continue

                if not candidate.description and candidate.passed_filter is None:
                    desc = self.ingestor.fetch_ad_description(candidate.id, url=candidate.url)
                    candidate.description = desc
                    passes_det, _ = self.filter.evaluate_detail_listing(candidate)
                    candidate.passed_filter = passes_det
                    self.storage.update_ad_details(candidate.id, desc, passes_det)
                    self.ingestor.sleep_between_requests()

        # Step 5: 2-cycle miss protection for sold detection (guarded against partial scrapes)
        if not getattr(self.ingestor, "last_fetch_complete", True):
            logger.warning("Incomplete search fetch detected; skipping sold detection this cycle.")
            sold_ads = []
        else:
            sold_ads = self.storage.mark_disappeared_as_sold(
                current_active_ids=current_active_ids,
                model_name=self.config.search.model_name,
                miss_threshold=2,
            )

        if sold_ads:
            logger.info("Detected %d ads confirmed sold (>= 2 missed cycles):", len(sold_ads))
            for sold in sold_ads:
                price_str = f"{sold['last_known_price']} SEK" if sold["last_known_price"] else "N/A"
                logger.info(
                    "Item Sold: [%s] '%s' (Final price: %s)",
                    sold["id"],
                    sold["heading"],
                    price_str,
                )

        stats = self._get_market_stats()
        self.sync_reports()

        logger.info(
            "Market Baseline for %s: %d total tracked, %d active, %d sold, %d expired, sold median: %s SEK.",
            self.config.search.model_name,
            stats["total_tracked"],
            stats["active"],
            stats["sold"],
            stats["expired"],
            f"{stats['median_price']:,.0f}" if stats["median_price"] else "N/A",
        )

        return {
            "fetched_count": len(listings),
            "new_count": len(new_ads),
            "price_changed_count": len(price_changed_ads),
            "price_dropped_count": len(price_dropped_listings),
            "sold_count": len(sold_ads),
            "expired_count": expired_count,
            "market_stats": stats,
            "listings": listings,
            "new_listings": new_listings,
            "price_dropped_listings": price_dropped_listings,
        }

    def run_deal_finder_cycle(self) -> List[Listing]:
        """
        Mode 2 (find-deals): Run gather cycle first, then evaluate ONLY newly
        discovered or price-dropped ads. Never re-scrapes, re-runs Gemini, or
        re-alerts unchanged active ads.
        """
        logger.info("=== Starting Deal Finder Cycle ===")

        # Step A: Run gather cycle (skip description pre-fetch; the funnel handles candidates)
        gather_res = self.run_gather_cycle(fetch_descriptions=False)
        candidates = self._dedupe_listings_by_id(
            gather_res.get("new_listings", []) + gather_res.get("price_dropped_listings", [])
        )

        verified_deals: List[Listing] = []

        if not candidates:
            logger.info("No new or price-dropped ads to evaluate this cycle.")
            self.retry_unnotified_deals()
            return verified_deals

        logger.info("Evaluating %d new/price-dropped candidate(s)...", len(candidates))

        for listing in candidates:
            # Skip price drops on listings already flagged as defective by deterministic filters
            if listing.passed_filter is False:
                logger.debug("Skipping [%s] (previously failed deterministic filter).", listing.id)
                continue

            # 1. Step 1 Deterministic Summary Filter (title & min_price)
            passes_summary, reason = self.filter.evaluate_summary_listing(listing)
            if not passes_summary:
                logger.debug("Ad [%s] rejected by summary filter: %s", listing.id, reason)
                listing.passed_filter = False
                self.storage.mark_filter_failed(listing.id)
                continue

            # 2. Fetch description if not already cached in DB, then run Step 1 Detail Filter
            if not listing.description and listing.passed_filter is None:
                listing.description = self.ingestor.fetch_ad_description(
                    listing.id, url=listing.url
                )
                self.ingestor.sleep_between_requests()

            passes_detail, detail_reason = self.filter.evaluate_detail_listing(listing)
            self.storage.update_ad_details(listing.id, listing.description, passes_detail)
            listing.passed_filter = passes_detail

            if not passes_detail:
                logger.debug("Ad [%s] rejected by detail filter: %s", listing.id, detail_reason)
                continue

            # 3. Compare asking price strictly against sold-only median for exact phone_key
            phone_key = listing.phone_key or listing.heading
            historical_median = self._get_sold_median(phone_key)

            if not historical_median or listing.price is None:
                logger.debug(
                    "Insufficient sold-only baseline (<%d samples) for '%s'. Skipping deal evaluation.",
                    self.config.storage.min_sold_samples,
                    phone_key,
                )
                continue

            discount_pct = ((historical_median - listing.price) / historical_median) * 100.0

            if discount_pct < self.config.ai.min_discount_pct:
                logger.debug(
                    "Ad [%s] price %d SEK is not discounted enough vs sold median %d SEK (%.1f%% < %.1f%%)",
                    listing.id,
                    listing.price,
                    int(historical_median),
                    discount_pct,
                    self.config.ai.min_discount_pct,
                )
                continue

            logger.info(
                "Potential Deal Detected: [%s] '%s' asking %d SEK vs sold median %d SEK (%.1f%% discount). Invoking AI...",
                listing.id,
                listing.heading,
                listing.price,
                int(historical_median),
                discount_pct,
            )

            # 4. Step 2 Gemini Flash Lite evaluation
            ai_result = self.ai_evaluator.evaluate_deal(listing, historical_median)
            is_deal = bool(ai_result.get("is_deal", False))
            ai_reason = ai_result.get("reason", "No reason provided.")
            deal_score = ai_result.get("deal_score")

            self.storage.record_ai_result(
                ad_id=listing.id,
                is_deal=is_deal,
                ai_data_json=json.dumps(ai_result),
            )

            # 5. Send Discord webhook alert if verified as a deal
            if is_deal:
                listing.is_deal = True
                listing.ai_reason = ai_reason
                listing.deal_score = deal_score
                verified_deals.append(listing)

                logger.info(
                    "✅ VERIFIED DEAL! [%s] '%s' - %d SEK (Sold Median: %d SEK, -%.1f%%)\nReason: %s",
                    listing.id,
                    listing.heading,
                    listing.price,
                    int(historical_median),
                    discount_pct,
                    ai_reason,
                )

                sold_comps = self._get_sold_comps(phone_key)
                sent = self.discord_notifier.send_deal_notification(
                    listing=listing,
                    historical_median=historical_median,
                    discount_pct=discount_pct,
                    ai_reason=ai_reason,
                    deal_score=deal_score,
                    sold_comps=sold_comps,
                )
                if sent:
                    self.storage.mark_discord_notified(listing.id)
                else:
                    logger.warning("Discord alert failed for [%s]; marked to retry next cycle.", listing.id)

        # Retry any unnotified deals from prior cycles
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
            phone_key = deal.phone_key or deal.heading
            median = self._get_sold_median(phone_key) or (deal.price or 0)
            sold_comps = self._get_sold_comps(phone_key)

            discount_pct = 0.0
            if median > 0 and deal.price is not None:
                discount_pct = ((median - deal.price) / median) * 100.0

            sent = self.discord_notifier.send_deal_notification(
                listing=deal,
                historical_median=median,
                discount_pct=discount_pct,
                ai_reason=deal.ai_reason or "Verified deal (retry).",
                deal_score=deal.deal_score,
                sold_comps=sold_comps,
            )
            if sent:
                self.storage.mark_discord_notified(deal.id)
                logger.info("Retry succeeded for ad [%s].", deal.id)

    def sync_reports(self) -> Dict[str, int]:
        """Synchronize per-model HTML sold-baseline reports on disk."""
        return sync_sold_reports(
            storage=self.storage,
            storage_config=self.config.storage,
            min_price=self.config.filter.min_price,
        )

    def _get_market_stats(self) -> Dict[str, Any]:
        """Retrieve market statistics using the configured rolling sold-price window."""
        return self.storage.get_market_statistics(
            model_or_key=self.config.search.model_name,
            min_price=self.config.filter.min_price,
            min_samples=self.config.storage.min_sold_samples,
            window_days=self.config.storage.median_window_days,
            max_samples=self.config.storage.median_max_samples,
            fallback_days=self.config.storage.median_fallback_days,
        )

    def _get_sold_median(self, phone_key: str) -> Optional[float]:
        """Retrieve rolling sold-only median price for an exact phone_key."""
        return self.storage.get_historical_median_price(
            phone_key=phone_key,
            fallback_model=None,
            min_price=self.config.filter.min_price,
            min_samples=self.config.storage.min_sold_samples,
            window_days=self.config.storage.median_window_days,
            max_samples=self.config.storage.median_max_samples,
            fallback_days=self.config.storage.median_fallback_days,
        )

    def _get_sold_comps(self, phone_key: str) -> List[Dict[str, Any]]:
        """Retrieve the exact rolling sold listings contributing to `phone_key`'s median."""
        return self.storage.get_sold_baseline_listings(
            phone_key=phone_key,
            min_price=self.config.filter.min_price,
            min_samples=self.config.storage.min_sold_samples,
            window_days=self.config.storage.median_window_days,
            max_samples=self.config.storage.median_max_samples,
            fallback_days=self.config.storage.median_fallback_days,
        )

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
