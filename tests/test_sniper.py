"""
Unit tests for Blocket Sniper modules using standard library unittest and unittest.mock.
Verifies synchronous client, models, deterministic filters, storage price tracking,
sold/expired detection, TTL pruning, Gemini AI evaluation, and Discord notifications.
"""

import json
import os
import shutil
import sqlite3
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import requests

from blocket_sniper.ai_evaluator import GeminiEvaluator
from blocket_sniper.client import BlocketIngestor
from blocket_sniper.config import AIConfig, Config, DiscordConfig, FilterConfig, StorageConfig
from blocket_sniper.discord_notifier import DiscordNotifier
from blocket_sniper.filters import DeterministicFilter
from blocket_sniper.models import Listing
from blocket_sniper.pipeline import SniperPipeline
from blocket_sniper.storage import StorageManager
import main as cli_main


class TestListingModel(unittest.TestCase):
    def test_from_api_doc_valid(self):
        doc = {
            "id": "123456",
            "heading": "iPhone 15 Pro 256GB Fin skick",
            "price": {"amount": 7500},
            "location": "Stockholm",
            "memory_size": "256 GB",
        }
        listing = Listing.from_api_doc(doc)
        self.assertIsNotNone(listing)
        self.assertEqual(listing.id, "123456")
        self.assertEqual(listing.price, 7500)
        self.assertEqual(listing.location, "Stockholm")
        self.assertEqual(listing.model_name, "iPhone 15 Pro")
        self.assertEqual(listing.memory, "256GB")
        self.assertEqual(listing.phone_key, "iPhone 15 Pro 256GB")
        self.assertEqual(listing.url, "https://www.blocket.se/recommerce/forsale/item/123456")

    def test_extract_model_and_memory(self):
        # Test iPhone 13 128GB from heading
        m, s, key = Listing.extract_model_and_memory("iPhone 13 128 GB Blå")
        self.assertEqual(m, "iPhone 13")
        self.assertEqual(s, "128GB")
        self.assertEqual(key, "iPhone 13 128GB")

        # Test iPhone 14 Pro Max 512GB
        m, s, key = Listing.extract_model_and_memory("iPhone 14 Pro Max - 512GB - Svart")
        self.assertEqual(m, "iPhone 14 Pro Max")
        self.assertEqual(s, "512GB")
        self.assertEqual(key, "iPhone 14 Pro Max 512GB")

        # Test iPhone 17 variants (regular, Air, Pro, Pro Max)
        m, s, key = Listing.extract_model_and_memory("Apple iPhone 17 256 GB vit")
        self.assertEqual((m, s, key), ("iPhone 17", "256GB", "iPhone 17 256GB"))

        m, s, key = Listing.extract_model_and_memory("iPhone 17 Air 256GB")
        self.assertEqual((m, s, key), ("iPhone 17 Air", "256GB", "iPhone 17 Air 256GB"))

        m, s, key = Listing.extract_model_and_memory("IPhone Air", memory_doc="256 GB", model_hint="iPhone 17")
        self.assertEqual((m, s, key), ("iPhone 17 Air", "256GB", "iPhone 17 Air 256GB"))

        # Ensure unrelated words like AirPods don't trigger Air variant
        m, s, key = Listing.extract_model_and_memory("iPhone 17 256GB med AirPods")
        self.assertEqual((m, s, key), ("iPhone 17", "256GB", "iPhone 17 256GB"))

        m, s, key = Listing.extract_model_and_memory("iPhone 17 Pro| 256GB | Klass A")
        self.assertEqual((m, s, key), ("iPhone 17 Pro", "256GB", "iPhone 17 Pro 256GB"))

        m, s, key = Listing.extract_model_and_memory("Apple iPhone 17 Pro Max 1 TB")
        self.assertEqual((m, s, key), ("iPhone 17 Pro Max", "1TB", "iPhone 17 Pro Max 1TB"))

        m, s, key = Listing.extract_model_and_memory("Säljer Iphone 17PRO MAX", memory_doc="256 GB")
        self.assertEqual((m, s, key), ("iPhone 17 Pro Max", "256GB", "iPhone 17 Pro Max 256GB"))

        # Explicit heading storage overrides mismatched Blocket memory_doc metadata
        m, s, key = Listing.extract_model_and_memory("Apple iPhone 16 Pro 256 GB", memory_doc="128 GB")
        self.assertEqual((m, s, key), ("iPhone 16 Pro", "256GB", "iPhone 16 Pro 256GB"))

        # Non-capacity Blocket labels like 'Övriga internaminneskapaciteter' are ignored
        m, s, key = Listing.extract_model_and_memory(
            "Apple iPhone 12 Pro Max mobiltelefon svart",
            memory_doc="Övriga internaminneskapaciteter",
        )
        self.assertEqual((m, s, key), ("iPhone 12 Pro Max", "", "iPhone 12 Pro Max"))

    def test_set_iphone_17_model_config(self):
        cfg = Config()
        cfg.set_iphone_model("iPhone 17")
        self.assertEqual(cfg.search.model, "3066")
        self.assertEqual(cfg.search.model_name, "iPhone 17")

        cfg_short = Config()
        cfg_short.set_iphone_model("17")
        self.assertEqual(cfg_short.search.model, "3066")
        self.assertEqual(cfg_short.search.model_name, "iPhone 17")

    def test_from_api_doc_numeric_price(self):
        doc = {"id": "999", "heading": "iPhone 14 128gb", "price": 4000}
        listing = Listing.from_api_doc(doc)
        self.assertIsNotNone(listing)
        self.assertEqual(listing.price, 4000)
        self.assertEqual(listing.phone_key, "iPhone 14 128GB")

    def test_from_api_doc_missing_id(self):
        doc = {"heading": "No ID"}
        self.assertIsNone(Listing.from_api_doc(doc))

    def test_dict_compatibility(self):
        doc = {"id": "100", "heading": "iPhone 13", "price": 5000}
        listing = Listing.from_api_doc(doc)
        self.assertIsNotNone(listing)
        self.assertEqual(listing["id"], "100")
        self.assertEqual(listing["heading"], "iPhone 13")
        self.assertEqual(listing["price"], 5000)
        self.assertTrue("heading" in listing)


class TestDeterministicFilter(unittest.TestCase):
    def test_passes_summary_valid(self):
        self.assertTrue(
            DeterministicFilter.passes_summary_check(
                "iPhone 15 Pro 128GB Fin skick", price=5000, min_price=1500
            )
        )

    def test_fails_summary_low_price(self):
        self.assertFalse(
            DeterministicFilter.passes_summary_check(
                "iPhone 15 Pro Skal", price=200, min_price=1500
            )
        )

    def test_fails_summary_exclusions(self):
        exclusions = {"trasig", "defekt", "låst", "icloud", "kartong", "reservdelar"}
        filter_instance = DeterministicFilter(FilterConfig(critical_exclusions=exclusions))
        for bad_word in exclusions:
            heading = f"iPhone 15 Pro ({bad_word})"
            listing = Listing(id="1", heading=heading, price=3000)
            self.assertFalse(
                filter_instance.check_summary(listing),
                f"Expected '{bad_word}' to fail summary check",
            )

    def test_passes_detail_valid(self):
        description = "Säljer min iPhone i nyskick. Batterihälsa 92%. Sparsamt använd."
        self.assertTrue(DeterministicFilter.passes_detail_check(description))

    def test_fails_detail_bad_battery(self):
        descriptions = [
            "Batteri 75%",
            "Batterihälsa: 78 %",
            "Battery 65%",
            "batteri 79%",
        ]
        for desc in descriptions:
            self.assertFalse(
                DeterministicFilter.passes_detail_check(desc),
                f"Expected sub-80 battery in '{desc}' to fail",
            )

    def test_passes_detail_good_battery(self):
        descriptions = [
            "Batteri 85%",
            "Batterihälsa 80%",
            "Batterihälsa 100%",
            "Battery: 95%",
        ]
        for desc in descriptions:
            self.assertTrue(
                DeterministicFilter.passes_detail_check(desc),
                f"Expected good battery in '{desc}' to pass",
            )

    def test_fails_detail_exclusions(self):
        filter_instance = DeterministicFilter(
            FilterConfig(critical_exclusions={"trasig", "icloud", "spricka"})
        )
        l1 = Listing(id="1", heading="Phone", description="Telefonen är trasig i glaset.")
        l2 = Listing(id="2", heading="Phone", description="iCloud låst telefon")
        l3 = Listing(id="3", heading="Phone", description="Liten spricka på baksidan")
        self.assertFalse(filter_instance.check_detail(l1))
        self.assertFalse(filter_instance.check_detail(l2))
        self.assertFalse(filter_instance.check_detail(l3))

    def test_negation_word_boundary_and_title_only_exclusions(self):
        filter_instance = DeterministicFilter()

        # Accessories/boxes in descriptions should NOT reject valid phones, nor should negations or 'olåst'
        valid_descriptions = [
            "Svart Apple iPhone 15 128 GB med 88% batterihälsa. Har haft skärmskydd och fodral på sedan ny.",
            "Kartong och laddare följer med. Utloggad från iCloud och olåst.",
            "Väldigt fräsch, inga skador eller repor, batterihälsa 92%. Ingår kartong och skal.",
            "Som ny utan repor eller skav. Fodral medföljer.",
        ]
        for desc in valid_descriptions:
            self.assertTrue(
                filter_instance.check_detail(Listing(id="1", heading="iPhone 15 128GB", price=4000, description=desc)),
                f"Expected clean description to pass: {desc}",
            )

        # Included accessories in heading pass; standalone accessory/box headings fail
        self.assertTrue(
            filter_instance.check_summary(Listing(id="2", heading="iPhone 15 128GB med skal och kartong", price=4000))
        )
        self.assertFalse(
            filter_instance.check_summary(Listing(id="3", heading="iPhone 15 Pro Skal", price=2000))
        )
        self.assertFalse(
            filter_instance.check_summary(Listing(id="4", heading="Endast kartong iPhone 15", price=2000))
        )

        # Un-negated defects in second clause after a negated first clause still fail
        self.assertFalse(
            filter_instance.check_detail(
                Listing(id="5", heading="iPhone 15", price=3000, description="Inga repor, men liten spricka på skärmen.")
            )
        )
        self.assertFalse(
            filter_instance.check_detail(
                Listing(id="6", heading="iPhone 15", price=3000, description="Telefonen är operatörslåst till Telia.")
            )
        )


class TestStorageManager(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, "test_cache.db")
        self.storage = StorageManager(self.db_path)

    def tearDown(self):
        self.storage.close()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_sync_new_and_price_changes(self):
        ad1 = Listing(
            id="101",
            heading="iPhone 13 128GB",
            price=4500,
            model_name="iPhone 13",
            memory="128GB",
            phone_key="iPhone 13 128GB",
        )
        # Initial sync -> should be new
        sync1 = self.storage.sync_active_listings([ad1])
        self.assertEqual(len(sync1["new"]), 1)
        self.assertEqual(sync1["new"][0]["id"], "101")
        self.assertEqual(len(sync1["price_changed"]), 0)

        # Sync again with lower price (price drop)
        ad1_dropped = Listing(
            id="101",
            heading="iPhone 13 128GB",
            price=3800,
            model_name="iPhone 13",
            memory="128GB",
            phone_key="iPhone 13 128GB",
        )
        sync2 = self.storage.sync_active_listings([ad1_dropped])
        self.assertEqual(len(sync2["new"]), 0)
        self.assertEqual(len(sync2["price_changed"]), 1)
        self.assertEqual(sync2["price_changed"][0]["old_price"], 4500)
        self.assertEqual(sync2["price_changed"][0]["new_price"], 3800)

    def test_mark_disappeared_as_sold_requires_two_misses_and_resets(self):
        ad1 = Listing(id="101", heading="iPhone 13 128GB", price=4500, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        ad2 = Listing(id="102", heading="iPhone 13 128GB", price=4000, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings([ad1, ad2])

        # Miss 1: ad1 missing -> missed_cycles=1, still active
        sold1 = self.storage.mark_disappeared_as_sold(current_active_ids={"102"}, model_name="iPhone 13")
        self.assertEqual(sold1, [])
        row = self.storage.conn.execute("SELECT status, missed_cycles FROM listings WHERE ad_id = '101'").fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["missed_cycles"], 1)

        # Reappearing resets missed_cycles to 0
        self.storage.sync_active_listings([ad1, ad2])
        row = self.storage.conn.execute("SELECT status, missed_cycles FROM listings WHERE ad_id = '101'").fetchone()
        self.assertEqual(row["status"], "active")
        self.assertEqual(row["missed_cycles"], 0)

        # Price drops on ad1 before selling -> last_known_price updated
        ad1_dropped = Listing(id="101", heading="iPhone 13 128GB", price=3900, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings([ad1_dropped, ad2])

        # Two consecutive misses confirm sold at final last_known_price (3900)
        self.assertEqual(self.storage.mark_disappeared_as_sold(current_active_ids={"102"}, model_name="iPhone 13"), [])
        sold2 = self.storage.mark_disappeared_as_sold(current_active_ids={"102"}, model_name="iPhone 13")
        self.assertEqual(len(sold2), 1)
        self.assertEqual(sold2[0]["id"], "101")
        self.assertEqual(sold2[0]["last_known_price"], 3900)

        row = self.storage.conn.execute("SELECT status, last_known_price FROM listings WHERE ad_id = '101'").fetchone()
        self.assertEqual(row["status"], "sold")
        self.assertEqual(row["last_known_price"], 3900)

    def test_sanity_guard_blocks_mass_sold_on_empty_or_partial_fetch(self):
        ads = [
            Listing(id=str(i), heading="iPhone 13 128GB", price=4200, model_name="iPhone 13", phone_key="iPhone 13 128GB")
            for i in range(1, 12)
        ]
        self.storage.sync_active_listings(ads)

        # Empty fetch
        self.assertEqual(self.storage.mark_disappeared_as_sold(set(), model_name="iPhone 13"), [])
        # Sudden drop to 2 out of 11 (<30%)
        self.assertEqual(self.storage.mark_disappeared_as_sold({"1", "2"}, model_name="iPhone 13"), [])
        misses = self.storage.conn.execute("SELECT SUM(missed_cycles) FROM listings").fetchone()[0]
        self.assertEqual(misses, 0)

    def test_ttl_expiration_before_sold_and_expired_excluded_from_median(self):
        # 5 sold ads for baseline
        sold_ads = [
            Listing(id=f"s{i}", heading="iPhone 13 128GB", price=p, model_name="iPhone 13", phone_key="iPhone 13 128GB")
            for i, p in enumerate([4000, 4200, 4400, 4600, 4800])
        ]
        # 1 active ad with very low price, 1 stale 30-day ad with huge price
        active_ad = Listing(id="a1", heading="iPhone 13 128GB", price=2000, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        stale_ad = Listing(id="e1", heading="iPhone 13 128GB", price=9900, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings(sold_ads + [active_ad, stale_ad])

        # Mark s0..s4 as sold (2 misses)
        keep = {"a1", "e1"}
        self.storage.mark_disappeared_as_sold(keep, model_name="iPhone 13")
        self.storage.mark_disappeared_as_sold(keep, model_name="iPhone 13")

        # Backdate stale_ad first_seen by 30 days and expire it
        with self.storage.conn:
            self.storage.conn.execute(
                "UPDATE listings SET first_seen = datetime('now', '-30 days') WHERE ad_id = 'e1'"
            )
        expired_count = self.storage.expire_old_listings(ttl_days=30)
        self.assertEqual(expired_count, 1)

        # Reappearing expired ad with same price stays expired
        self.storage.sync_active_listings([active_ad, stale_ad])
        status = self.storage.conn.execute("SELECT status FROM listings WHERE ad_id = 'e1'").fetchone()["status"]
        self.assertEqual(status, "expired")

        # Median must reflect ONLY sold ads (4400.0), ignoring active (2000) and expired (9900)
        median = self.storage.get_historical_median_price("iPhone 13 128GB", min_samples=5)
        self.assertEqual(median, 4400.0)

        # If expired ad drops price, it reactivates to active
        stale_dropped = Listing(id="e1", heading="iPhone 13 128GB", price=4300, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        sync_res = self.storage.sync_active_listings([active_ad, stale_dropped])
        self.assertEqual(len(sync_res["price_dropped"]), 1)
        status_after = self.storage.conn.execute("SELECT status FROM listings WHERE ad_id = 'e1'").fetchone()["status"]
        self.assertEqual(status_after, "active")

    def test_sold_only_median_quality_guards_and_fallback(self):
        # 3 clean sold iPhone 13 128GB + 2 defective/cheap sold ads + 2 clean sold iPhone 13 256GB
        ads = [
            Listing(id="c1", heading="iPhone 13 128GB", price=4000, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=True),
            Listing(id="c2", heading="iPhone 13 128GB", price=4200, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=True),
            Listing(id="c3", heading="iPhone 13 128GB", price=4400, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=True),
            # Excluded: explicitly failed filter
            Listing(id="bad1", heading="iPhone 13 128GB", price=2000, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=False),
            # Excluded: below min_price
            Listing(id="bad2", heading="iPhone 13 128GB", price=900, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=None),
            # Excluded: defective title
            Listing(id="bad3", heading="iPhone 13 128GB trasig skärm", price=2100, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=None),
            # Clean 256GB ads to give broader model 5 clean samples total
            Listing(id="m1", heading="iPhone 13 256GB", price=4800, model_name="iPhone 13", phone_key="iPhone 13 256GB", passed_filter=True),
            Listing(id="m2", heading="iPhone 13 256GB", price=5000, model_name="iPhone 13", phone_key="iPhone 13 256GB", passed_filter=True),
            Listing(id="keep", heading="iPhone 13 128GB", price=4500, model_name="iPhone 13", phone_key="iPhone 13 128GB"),
        ]
        self.storage.sync_active_listings(ads)
        self.storage.mark_disappeared_as_sold({"keep"}, model_name="iPhone 13")
        self.storage.mark_disappeared_as_sold({"keep"}, model_name="iPhone 13")

        # Only 3 clean sold samples for 128GB (< 5) and no fallback -> None
        self.assertIsNone(
            self.storage.get_historical_median_price("iPhone 13 128GB", fallback_model=None, min_price=1500, min_samples=5)
        )

        # With fallback_model='iPhone 13', 5 clean sold samples [4000, 4200, 4400, 4800, 5000] -> median 4400.0
        median = self.storage.get_historical_median_price(
            "iPhone 13 128GB", fallback_model="iPhone 13", min_price=1500, min_samples=5
        )
        self.assertEqual(median, 4400.0)

    def test_price_drop_updates_last_known_price_and_enters_sold_median(self):
        # 4 steady sold ads + 1 ad that drops price from 5200 -> 4100 before selling
        steady = [
            Listing(id=f"s{i}", heading="iPhone 13 128GB", price=p, model_name="iPhone 13", phone_key="iPhone 13 128GB")
            for i, p in enumerate([4000, 4200, 4400, 4600])
        ]
        dropper = Listing(id="d1", heading="iPhone 13 128GB", price=5200, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        keeper = Listing(id="keep", heading="iPhone 13 128GB", price=4500, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings(steady + [dropper, keeper])

        dropper_lower = Listing(id="d1", heading="iPhone 13 128GB", price=4100, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings(steady + [dropper_lower, keeper])

        self.storage.mark_disappeared_as_sold({"keep"}, model_name="iPhone 13")
        self.storage.mark_disappeared_as_sold({"keep"}, model_name="iPhone 13")

        # Sold prices: [4000, 4100, 4200, 4400, 4600] -> median 4200.0 (not 4400.0 if 5200 were used)
        self.assertEqual(self.storage.get_historical_median_price("iPhone 13 128GB", min_samples=5), 4200.0)

    def test_rolling_median_window_cap_and_fallback(self):
        # Insert 3 older sales (80 days ago), 5 recent sales (5 days ago),
        # 1 newer defective sale (should be skipped without stealing a sample slot),
        # and 2 very stale sales (150 days ago, outside fallback_days=120).
        old_ads = [
            Listing(id=f"old{i}", heading="iPhone 15 128GB", price=6000 + i * 100, model_name="iPhone 15", phone_key="iPhone 15 128GB")
            for i in range(3)
        ]
        stale_ads = [
            Listing(id=f"stale{i}", heading="iPhone 15 128GB", price=8000, model_name="iPhone 15", phone_key="iPhone 15 128GB")
            for i in range(2)
        ]
        recent_ads = [
            Listing(id=f"rec{i}", heading="iPhone 15 128GB", price=p, model_name="iPhone 15", phone_key="iPhone 15 128GB")
            for i, p in enumerate([4400, 4500, 4600, 4700, 4800])
        ]
        recent_junk = Listing(
            id="junk_recent",
            heading="iPhone 15 128GB kartong",
            price=2000,
            model_name="iPhone 15",
            phone_key="iPhone 15 128GB",
        )
        keeper = Listing(id="keep15", heading="iPhone 15 128GB", price=4900, model_name="iPhone 15", phone_key="iPhone 15 128GB")

        all_ads = stale_ads + old_ads + recent_ads + [recent_junk, keeper]
        self.storage.sync_active_listings(all_ads)
        self.storage.mark_disappeared_as_sold({"keep15"}, model_name="iPhone 15", min_fetch_ratio=0.0)
        self.storage.mark_disappeared_as_sold({"keep15"}, model_name="iPhone 15", min_fetch_ratio=0.0)

        with self.storage.conn:
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-150 days') WHERE ad_id LIKE 'stale%'"
            )
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-70 days') WHERE ad_id LIKE 'old%'"
            )
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-5 days') WHERE ad_id LIKE 'rec%'"
            )
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-1 days') WHERE ad_id = 'junk_recent'"
            )

        # Primary window (60d) has 5 clean recent sales -> ignores 80d and 150d sales -> median 4600.0
        median_recent = self.storage.get_historical_median_price(
            "iPhone 15 128GB", min_samples=5, window_days=60, max_samples=5, fallback_days=120
        )
        self.assertEqual(median_recent, 4600.0)

        # Stats uses the exact same rolling window and sample cap
        stats = self.storage.get_market_statistics(
            "iPhone 15 128GB", min_samples=5, window_days=60, max_samples=5, fallback_days=120
        )
        self.assertEqual(stats["median_price"], 4600.0)
        self.assertEqual(stats["sample_size"], 5)

        # If max_samples=3, only the 3 newest clean sales ([4600, 4700, 4800]) are used (median 4700.0)
        median_capped = self.storage.get_historical_median_price(
            "iPhone 15 128GB", min_samples=3, window_days=60, max_samples=3, fallback_days=120
        )
        self.assertEqual(median_capped, 4700.0)

        # If 3 recent ads are pushed back to 85d, only 2 clean sales remain in 60d -> extends to 120d
        # taking the 5 newest clean sales within 120d: [4700, 4800, 6200, 6100, 6000] -> median 6000.0
        # (85d and 150d older sales are excluded)
        with self.storage.conn:
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-85 days') WHERE ad_id IN ('rec0', 'rec1', 'rec2')"
            )
        median_fallback = self.storage.get_historical_median_price(
            "iPhone 15 128GB", min_samples=5, window_days=60, max_samples=25, fallback_days=120
        )
        self.assertEqual(median_fallback, 6000.0)

        # If no sales exist within fallback_days=120, return None rather than using 150d stale prices
        with self.storage.conn:
            self.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-150 days') WHERE ad_id LIKE 'rec%' OR ad_id LIKE 'old%'"
            )
        self.assertIsNone(
            self.storage.get_historical_median_price(
                "iPhone 15 128GB", min_samples=5, window_days=60, max_samples=25, fallback_days=120
            )
        )

    def test_wal_mode_and_legacy_schema_migration(self):
        legacy_db = os.path.join(self.test_dir, "legacy.db")
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE listings (
                ad_id TEXT PRIMARY KEY,
                heading TEXT NOT NULL,
                location TEXT,
                model TEXT,
                memory TEXT,
                phone_key TEXT,
                initial_price INTEGER,
                current_price INTEGER,
                last_known_price INTEGER,
                status TEXT DEFAULT 'active',
                first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                sold_or_expired_at TIMESTAMP,
                url TEXT,
                description TEXT,
                passed_filter INTEGER DEFAULT 0,
                is_deal INTEGER DEFAULT NULL,
                ai_evaluation TEXT,
                notified_discord INTEGER DEFAULT 0
            )
            """
        )
        conn.commit()
        conn.close()

        migrated = StorageManager(legacy_db)
        try:
            cols = {r["name"] for r in migrated.conn.execute("PRAGMA table_info(listings)").fetchall()}
            self.assertIn("missed_cycles", cols)
            self.assertIn("image_urls", cols)
            journal_mode = migrated.conn.execute("PRAGMA journal_mode").fetchone()[0]
            self.assertEqual(journal_mode.lower(), "wal")
        finally:
            migrated.close()

    def test_cleanup_ttl(self):
        ad1 = Listing(id="101", heading="Phone 1", price=3000)
        self.storage.sync_active_listings([ad1])

        # Manually backdate ad1's last_seen by 90 days
        with self.storage.conn:
            self.storage.conn.execute(
                "UPDATE listings SET last_seen = datetime('now', '-90 days') WHERE ad_id = '101'"
            )

        # Cleanup with ttl_days = 60 -> ad1 should be pruned
        deleted = self.storage.cleanup_ttl(ttl_days=60)
        self.assertEqual(deleted, 1)

        # Check DB is now empty
        cursor = self.storage.conn.execute("SELECT COUNT(*) FROM listings")
        self.assertEqual(cursor.fetchone()[0], 0)

    def test_unnotified_deals_and_mark_notified(self):
        ad1 = Listing(id="101", heading="iPhone 13", price=3000, phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings([ad1])
        self.storage.record_ai_result("101", is_deal=True, ai_data_json='{"is_deal": true}')

        # Should be unnotified
        unnotified = self.storage.get_unnotified_deals()
        self.assertEqual(len(unnotified), 1)
        self.assertEqual(unnotified[0].id, "101")

        # Mark notified
        self.storage.mark_discord_notified("101")
        unnotified_after = self.storage.get_unnotified_deals()
        self.assertEqual(len(unnotified_after), 0)


class TestDiscordNotifier(unittest.TestCase):
    def test_send_deal_notification_success(self):
        config = DiscordConfig(webhook_url="https://discord.com/api/webhooks/dummy/123", timeout=5.0)
        notifier = DiscordNotifier(config)

        listing = Listing(
            id="123",
            heading="iPhone 13 128GB",
            price=3200,
            location="Stockholm",
            url="https://www.blocket.se/item/123",
            phone_key="iPhone 13 128GB",
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 204

        with patch("requests.post", return_value=mock_resp) as mock_post:
            sent = notifier.send_deal_notification(
                listing=listing,
                historical_median=4500.0,
                discount_pct=28.9,
                ai_reason="Motivated seller, clean phone.",
                deal_score=9,
            )
            self.assertTrue(sent)
            mock_post.assert_called_once()
            # Verify strict 5.0s timeout
            self.assertEqual(mock_post.call_args[1]["timeout"], 5.0)
            payload = mock_post.call_args[1]["json"]
            self.assertIn("embeds", payload)
            embed = payload["embeds"][0]
            fields_by_name = {f["name"]: f["value"] for f in embed["fields"]}
            self.assertEqual(fields_by_name["Asking Price"], "3 200 SEK")
            self.assertEqual(fields_by_name["Sold Median"], "4 500 SEK")
            self.assertIn("28.9%", fields_by_name["Discount"])
            self.assertNotIn("Asking Price:", embed["description"])
            self.assertEqual(embed["url"], listing.url)

    def test_send_deal_notification_includes_comps_description_and_image(self):
        config = DiscordConfig(webhook_url="https://discord.com/api/webhooks/dummy/123", timeout=5.0)
        notifier = DiscordNotifier(config)

        listing = Listing(
            id="999",
            heading="iPhone 16 Pro 128GB",
            price=6400,
            location="Göteborg",
            url="https://www.blocket.se/recommerce/forsale/item/999",
            description="Fint skick, batterihälsa 94%, kvitto och kartong finns.",
            image_urls=["https://images.blocketcdn.se/item/999/photo1.jpg"],
            phone_key="iPhone 16 Pro 128GB",
        )
        comps = [
            {
                "id": "801",
                "heading": "iPhone 16 Pro 128GB nyskick",
                "price": 8200,
                "location": "Göteborg",
                "sold_at": "2026-12-08 18:00:00",
                "url": "https://www.blocket.se/recommerce/forsale/item/801",
            },
            {
                "id": "802",
                "heading": "Apple iPhone 16 Pro 128GB",
                "price": 8600,
                "location": "Halmstad",
                "sold_at": "2026-12-07 12:00:00",
                "url": "https://www.blocket.se/recommerce/forsale/item/802",
            },
        ]

        mock_resp = MagicMock()
        mock_resp.status_code = 204

        with patch("requests.post", return_value=mock_resp) as mock_post:
            sent = notifier.send_deal_notification(
                listing=listing,
                historical_median=8400.0,
                discount_pct=23.8,
                ai_reason="Genuine discount with 94% battery and receipt.",
                deal_score=9,
                sold_comps=comps,
            )
            self.assertTrue(sent)
            embed = mock_post.call_args[1]["json"]["embeds"][0]
            self.assertIn("batterihälsa 94%", embed["description"])
            self.assertEqual(embed["image"]["url"], "https://images.blocketcdn.se/item/999/photo1.jpg")
            fields_by_name = {f["name"]: f["value"] for f in embed["fields"]}
            self.assertEqual(fields_by_name["Sold Median"], "8 400 SEK (n=2)")
            self.assertIn("Sold Price Range", fields_by_name)
            comps_field = next(f for f in embed["fields"] if f["name"].startswith("Recent Sold Comps"))
            self.assertIn("8 200 SEK", comps_field["value"])
            self.assertIn("8 600 SEK", comps_field["value"])

    def test_send_deal_notification_timeout_handled_gracefully(self):
        config = DiscordConfig(webhook_url="https://discord.com/api/webhooks/dummy/123", timeout=5.0)
        notifier = DiscordNotifier(config)

        listing = Listing(id="123", heading="iPhone 13", price=3200, url="https://blocket.se/123")

        # Simulate timeout exception
        with patch("requests.post", side_effect=requests.exceptions.Timeout("Read timed out")):
            sent = notifier.send_deal_notification(
                listing=listing,
                historical_median=4500.0,
                discount_pct=28.9,
                ai_reason="Deal",
            )
            # Must return False and NOT raise an uncaught exception
            self.assertFalse(sent)

    def test_send_deal_notification_network_error_handled_gracefully(self):
        config = DiscordConfig(webhook_url="https://discord.com/api/webhooks/dummy/123", timeout=5.0)
        notifier = DiscordNotifier(config)

        listing = Listing(id="123", heading="iPhone 13", price=3200, url="https://blocket.se/123")

        with patch("requests.post", side_effect=requests.exceptions.ConnectionError("Connection refused")):
            sent = notifier.send_deal_notification(
                listing=listing,
                historical_median=4500.0,
                discount_pct=28.9,
                ai_reason="Deal",
            )
            self.assertFalse(sent)


class TestGeminiEvaluator(unittest.TestCase):
    def test_evaluate_deal_heuristic_when_no_api_key(self):
        # Without API key, evaluates using discount percentage
        config = AIConfig(api_key="", min_discount_pct=15.0)
        evaluator = GeminiEvaluator(config)

        listing = Listing(
            id="1",
            heading="iPhone 13 128GB",
            price=3200,
            description="Fin telefon utan repor, batteri 95%",
            phone_key="iPhone 13 128GB",
        )

        # 3200 vs 4500 = ~28.9% discount >= 15%
        res = evaluator.evaluate_deal(listing, historical_median_price=4500.0)
        self.assertTrue(res["is_deal"])
        self.assertAlmostEqual(res["discount_pct"], 28.9, places=1)

    def test_evaluate_deal_below_discount_threshold(self):
        config = AIConfig(api_key="mock-key", min_discount_pct=15.0)
        evaluator = GeminiEvaluator(config)

        listing = Listing(id="1", heading="iPhone 13", price=4400)
        # 4400 vs 4500 = ~2.2% discount < 15% -> rejected immediately without calling API
        res = evaluator.evaluate_deal(listing, historical_median_price=4500.0)
        self.assertFalse(res["is_deal"])

    def test_evaluate_deal_with_gemini_api_response(self):
        config = AIConfig(api_key="test-api-key", model="gemini-3.5-flash-lite", min_discount_pct=15.0)
        evaluator = GeminiEvaluator(config)

        listing = Listing(
            id="1",
            heading="iPhone 13 128GB",
            price=3200,
            description="Nyskick, sparsamt använd.",
            phone_key="iPhone 13 128GB",
        )

        mock_payload = {
            "candidates": [
                {
                    "content": {
                        "parts": [
                            {
                                "text": json.dumps({
                                    "is_deal": True,
                                    "deal_score": 9,
                                    "reason": "Authentic iPhone in pristine condition at 28.9% discount.",
                                    "condition_summary": "Pristine",
                                })
                            }
                        ]
                    }
                }
            ]
        }

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = mock_payload

        with patch("requests.post", return_value=mock_resp) as mock_post:
            res = evaluator.evaluate_deal(listing, historical_median_price=4500.0)
            self.assertTrue(res["is_deal"])
            self.assertEqual(res["deal_score"], 9)
            self.assertIn("Authentic", res["reason"])
            mock_post.assert_called_once()


class TestDescriptionParser(unittest.TestCase):
    def test_extract_escaped_description(self):
        html_payload = r'<html><body><script>{\"description\":\"Fin telefon med \u00e5\u00e4\u00f6!\"}</script></body></html>'
        extracted = BlocketIngestor._extract_description_from_html(html_payload)
        self.assertIn("Fin telefon med åäö!", extracted)

    def test_extract_unescaped_description(self):
        html_payload = '<html><body>{"description":"Fin telefon i bra skick"}</body></html>'
        extracted = BlocketIngestor._extract_description_from_html(html_payload)
        self.assertEqual(extracted, "Fin telefon i bra skick")


class TestPipelineModes(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, "pipeline_test.db")
        self.config = Config(
            storage=StorageConfig(
                db_path=self.db_path,
                ttl_days=30,
                min_sold_samples=5,
                reports_dir=os.path.join(self.test_dir, "reports"),
            ),
            ai=AIConfig(api_key="", min_discount_pct=15.0),
            discord=DiscordConfig(webhook_url="https://discord.com/api/webhooks/dummy/123"),
        )
        self.config.set_iphone_model("iPhone 13")
        self.pipeline = SniperPipeline(self.config)
        self.pipeline.config.client.delay_between_requests = 0

        # Seed 5 sold listings so sold median = 4500 SEK
        sold_ads = [
            Listing(id=f"seed{i}", heading="iPhone 13 128GB", price=p, model_name="iPhone 13", phone_key="iPhone 13 128GB", passed_filter=True)
            for i, p in enumerate([4300, 4400, 4500, 4600, 4700])
        ]
        keeper = Listing(id="keeper", heading="iPhone 13 128GB", price=4600, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.pipeline.storage.sync_active_listings(sold_ads + [keeper])
        self.pipeline.storage.mark_disappeared_as_sold({"keeper"}, model_name="iPhone 13")
        self.pipeline.storage.mark_disappeared_as_sold({"keeper"}, model_name="iPhone 13")

    def tearDown(self):
        self.pipeline.shutdown()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_deal_finder_evaluates_only_new_and_price_dropped_ads(self):
        # Cycle 1: 1 bargain (3200 SEK) + 1 normal price (4500 SEK) + keeper
        docs_cycle_1 = [
            {"id": "keeper", "heading": "iPhone 13 128GB", "price": 4600},
            {"id": "deal1", "heading": "iPhone 13 128GB", "price": 3200},
            {"id": "normal1", "heading": "iPhone 13 128GB", "price": 4500},
        ]

        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(return_value=docs_cycle_1)
        self.pipeline.ingestor.last_fetch_complete = True
        self.pipeline.ingestor.fetch_ad_description = MagicMock(return_value="Nyskick, batteri 94%.")
        self.pipeline.ai_evaluator.evaluate_deal = MagicMock(
            return_value={"is_deal": True, "deal_score": 9, "reason": "Clean phone, great price."}
        )
        self.pipeline.discord_notifier.send_deal_notification = MagicMock(return_value=True)

        deals_1 = self.pipeline.run_deal_finder_cycle()
        self.assertEqual([d.id for d in deals_1], ["deal1"])
        # Description fetched ONLY for the 2 new ads (keeper was already in DB)
        self.assertEqual(self.pipeline.ingestor.fetch_ad_description.call_count, 2)
        self.assertEqual(self.pipeline.ai_evaluator.evaluate_deal.call_count, 1)
        self.assertEqual(self.pipeline.discord_notifier.send_deal_notification.call_count, 1)

        # Cycle 2: exact same unchanged active ads -> 0 description fetches, 0 AI calls, 0 Discord alerts
        self.pipeline.ingestor.fetch_ad_description.reset_mock()
        self.pipeline.ai_evaluator.evaluate_deal.reset_mock()
        self.pipeline.discord_notifier.send_deal_notification.reset_mock()

        deals_2 = self.pipeline.run_deal_finder_cycle()
        self.assertEqual(deals_2, [])
        self.pipeline.ingestor.fetch_ad_description.assert_not_called()
        self.pipeline.ai_evaluator.evaluate_deal.assert_not_called()
        self.pipeline.discord_notifier.send_deal_notification.assert_not_called()

        # Cycle 3: normal1 drops price from 4500 -> 3300 -> evaluated without re-scraping cached description
        docs_cycle_3 = [
            {"id": "keeper", "heading": "iPhone 13 128GB", "price": 4600},
            {"id": "deal1", "heading": "iPhone 13 128GB", "price": 3200},
            {"id": "normal1", "heading": "iPhone 13 128GB", "price": 3300},
        ]
        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(return_value=docs_cycle_3)

        deals_3 = self.pipeline.run_deal_finder_cycle()
        self.assertEqual([d.id for d in deals_3], ["normal1"])
        # Description already cached in DB from cycle 1 -> no re-scrape
        self.pipeline.ingestor.fetch_ad_description.assert_not_called()
        self.assertEqual(self.pipeline.ai_evaluator.evaluate_deal.call_count, 1)
        self.assertEqual(self.pipeline.discord_notifier.send_deal_notification.call_count, 1)

        # Cycle 4: new defective ad rejected by detail filter, then drops price -> skipped without AI or re-scrape
        self.pipeline.ingestor.fetch_ad_description.reset_mock()
        self.pipeline.ai_evaluator.evaluate_deal.reset_mock()
        self.pipeline.discord_notifier.send_deal_notification.reset_mock()

        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(
            return_value=[
                {"id": "keeper", "heading": "iPhone 13 128GB", "price": 4600},
                {"id": "bad1", "heading": "iPhone 13 128GB", "price": 3000},
            ]
        )
        self.pipeline.ingestor.fetch_ad_description = MagicMock(return_value="Spricka i skärmen, batteri 75%")
        self.assertEqual(self.pipeline.run_deal_finder_cycle(), [])
        self.assertEqual(self.pipeline.ingestor.fetch_ad_description.call_count, 1)
        self.pipeline.ai_evaluator.evaluate_deal.assert_not_called()

        self.pipeline.ingestor.fetch_ad_description.reset_mock()
        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(
            return_value=[
                {"id": "keeper", "heading": "iPhone 13 128GB", "price": 4600},
                {"id": "bad1", "heading": "iPhone 13 128GB", "price": 2500},
            ]
        )
        self.assertEqual(self.pipeline.run_deal_finder_cycle(), [])
        self.pipeline.ingestor.fetch_ad_description.assert_not_called()
        self.pipeline.ai_evaluator.evaluate_deal.assert_not_called()

    def test_gather_cycle_never_calls_ai_or_discord(self):
        docs = [{"id": "keeper", "heading": "iPhone 13 128GB", "price": 3000}]
        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(return_value=docs)
        self.pipeline.ingestor.last_fetch_complete = True
        self.pipeline.ingestor.fetch_ad_description = MagicMock(return_value="Bra skick, batteri 90%")
        self.pipeline.ai_evaluator.evaluate_deal = MagicMock()
        self.pipeline.discord_notifier.send_deal_notification = MagicMock()

        res = self.pipeline.run_gather_cycle(fetch_descriptions=True)
        self.assertEqual(res["fetched_count"], 1)
        self.pipeline.ai_evaluator.evaluate_deal.assert_not_called()
        self.pipeline.discord_notifier.send_deal_notification.assert_not_called()

    def test_deal_finder_strictly_requires_min_sold_samples_for_exact_phone_key(self):
        # setUp seeded 5 sold ads for 'iPhone 13 128GB', but 0 sold ads for 'iPhone 13 256GB'
        # and 0 sold ads for 'iPhone 13 Pro 128GB'. Deal finder must NOT fall back to 'iPhone 13'.
        docs = [
            {"id": "keeper", "heading": "iPhone 13 128GB", "price": 4600},
            {"id": "cheap_256", "heading": "iPhone 13 256GB", "price": 2500},
            {"id": "cheap_pro", "heading": "iPhone 13 Pro 128GB", "price": 2500},
        ]
        self.pipeline.ingestor.fetch_all_search_pages = MagicMock(return_value=docs)
        self.pipeline.ingestor.last_fetch_complete = True
        self.pipeline.ingestor.fetch_ad_description = MagicMock(return_value="Nyskick, batteri 95%")
        self.pipeline.ai_evaluator.evaluate_deal = MagicMock()
        self.pipeline.discord_notifier.send_deal_notification = MagicMock()

        deals = self.pipeline.run_deal_finder_cycle()
        self.assertEqual(deals, [])
        # Descriptions are still fetched & cached so future sold baseline stays clean
        self.assertEqual(self.pipeline.ingestor.fetch_ad_description.call_count, 2)
        self.pipeline.ai_evaluator.evaluate_deal.assert_not_called()
        self.pipeline.discord_notifier.send_deal_notification.assert_not_called()


class TestCLIRunLoop(unittest.TestCase):
    def test_no_once_defaults_poll_interval_to_300_with_jitter(self):
        mock_pipeline = MagicMock()
        mock_pipeline.run_deal_finder_cycle.return_value = []

        # Stop loop on first sleep via KeyboardInterrupt
        with patch("main.random.uniform", return_value=1.0), patch(
            "main.time.sleep", side_effect=KeyboardInterrupt
        ) as mock_sleep:
            cli_main.run_deal_finder(mock_pipeline, poll_interval=None, run_once=False)
            mock_sleep.assert_called_once_with(300.0)


class TestLocationFilter(unittest.TestCase):
    def test_default_locations_sent_to_search_api(self):
        cfg = Config()
        self.assertEqual(cfg.search.locations, ["1.300014.311480", "0.300013"])

        ingestor = BlocketIngestor(search_config=cfg.search)
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "docs": [],
            "metadata": {"paging": {"last": 1}, "result_size": {"match_count": 0}},
        }

        with patch.object(ingestor.session, "get", return_value=mock_resp) as mock_get:
            ingestor.fetch_search_page(page=1)
            mock_get.assert_called_once()
            sent_params = mock_get.call_args[1]["params"]
            self.assertEqual(sent_params["location"], ["1.300014.311480", "0.300013"])

        ingestor.close()

    def test_randomized_delay_between_requests(self):
        cfg = Config()
        self.assertEqual(cfg.client.delay_between_requests, 1.0)
        self.assertEqual(cfg.client.delay_between_requests_max, 2.0)

        ingestor = BlocketIngestor(client_config=cfg.client, search_config=cfg.search)
        with patch("blocket_sniper.client.random.uniform", return_value=1.42) as mock_rand, patch(
            "blocket_sniper.client.time.sleep"
        ) as mock_sleep:
            slept = ingestor.sleep_between_requests()
            mock_rand.assert_called_once_with(1.0, 2.0)
            mock_sleep.assert_called_once_with(1.42)
            self.assertEqual(slept, 1.42)

        # Disabled when delay_between_requests <= 0
        cfg.client.delay_between_requests = 0
        with patch("blocket_sniper.client.time.sleep") as mock_sleep:
            self.assertEqual(ingestor.sleep_between_requests(), 0.0)
            mock_sleep.assert_not_called()

        ingestor.close()


class TestSoldCompsInspection(unittest.TestCase):
    def setUp(self):
        self.test_dir = tempfile.mkdtemp()
        self.db_path = os.path.join(self.test_dir, "sold_comps.db")
        self.reports_dir = os.path.join(self.test_dir, "reports")
        self.config = Config(
            storage=StorageConfig(
                db_path=self.db_path,
                ttl_days=30,
                min_sold_samples=2,
                reports_dir=self.reports_dir,
            )
        )
        self.pipeline = SniperPipeline(self.config)

    def tearDown(self):
        self.pipeline.shutdown()
        shutil.rmtree(self.test_dir, ignore_errors=True)

    def test_from_api_doc_extracts_image_urls_and_storage_returns_exact_comps(self):
        doc1 = {
            "id": "501",
            "heading": "iPhone 16 Pro 128GB",
            "price": {"amount": 8500},
            "location": "Göteborg",
            "memory_size": "128 GB",
            "image_urls": [
                "https://images.blocketcdn.se/item/501/a.jpg",
                "https://images.blocketcdn.se/item/501/b.jpg",
            ],
        }
        doc2 = {
            "id": "502",
            "heading": "iPhone 16 Pro 128GB",
            "price": {"amount": 8900},
            "location": "Halmstad",
            "image": {"url": "https://images.blocketcdn.se/item/502/main.jpg"},
        }
        doc_other = {
            "id": "503",
            "heading": "iPhone 16 Pro 256GB",
            "price": {"amount": 9900},
            "location": "Göteborg",
        }
        doc_junk = {
            "id": "504",
            "heading": "iPhone 16 Pro 128GB trasig",
            "price": {"amount": 3500},
            "location": "Göteborg",
        }
        keeper = Listing(id="keep16", heading="iPhone 16 Pro 128GB", price=9100, model_name="iPhone 16 Pro", phone_key="iPhone 16 Pro 128GB")

        parsed = [
            Listing.from_api_doc(doc1),
            Listing.from_api_doc(doc2),
            Listing.from_api_doc(doc_other),
            Listing.from_api_doc(doc_junk),
            keeper,
        ]
        self.pipeline.storage.sync_active_listings(parsed)
        self.pipeline.storage.update_ad_details("501", "Nyskick, 98% batteri, kvitto.", True)
        self.pipeline.storage.update_ad_details("502", "Fint skick, kartong medföljer.", True)
        self.pipeline.storage.mark_disappeared_as_sold({"keep16"}, min_fetch_ratio=0.0)
        self.pipeline.storage.mark_disappeared_as_sold({"keep16"}, min_fetch_ratio=0.0)

        comps = self.pipeline.storage.get_sold_baseline_listings("iPhone 16 Pro 128GB", min_samples=2)
        self.assertEqual(len(comps), 2)
        self.assertEqual({c["id"] for c in comps}, {"501", "502"})
        by_id = {c["id"]: c for c in comps}
        self.assertEqual(by_id["501"]["description"], "Nyskick, 98% batteri, kvitto.")
        self.assertEqual(
            by_id["501"]["image_urls"],
            ["https://images.blocketcdn.se/item/501/a.jpg", "https://images.blocketcdn.se/item/501/b.jpg"],
        )
        self.assertEqual(by_id["502"]["image_urls"], ["https://images.blocketcdn.se/item/502/main.jpg"])

        # Summary across iPhone 16 separates 128GB and 256GB variants
        variants = self.pipeline.storage.get_sold_variants_summary("iPhone 16", min_samples=2)
        self.assertEqual([v["phone_key"] for v in variants], ["iPhone 16 Pro 128GB", "iPhone 16 Pro 256GB"])
        self.assertTrue(variants[0]["ready"])
        self.assertFalse(variants[1]["ready"])

        # CLI HTML export renders descriptions and photos safely
        out_html = os.path.join(self.test_dir, "comps.html")
        cli_main.render_sold_comps_html(
            "iPhone 16 Pro 128GB",
            comps,
            8700.0,
            cli_main.Path(out_html),
        )
        with open(out_html, "r", encoding="utf-8") as fh:
            html_text = fh.read()
        self.assertIn("Nyskick, 98% batteri, kvitto.", html_text)
        self.assertIn("https://images.blocketcdn.se/item/501/a.jpg", html_text)
        self.assertIn("8 700 SEK", html_text)

    def test_refilter_listings_recovers_false_negatives_and_fixes_keys(self):
        ad_ok = Listing(
            id="601",
            heading="Apple iPhone 15 128 GB",
            price=3700,
            model_name="iPhone 15",
            memory="128GB",
            phone_key="iPhone 15 128GB",
            description="88% batterihälsa. Haft skärmskydd och fodral sedan ny. Inga repor.",
            passed_filter=False,
        )
        ad_bad = Listing(
            id="602",
            heading="Apple iPhone 13 Pro Max 256 GB",
            price=4000,
            model_name="iPhone 13 Pro Max",
            memory="256GB",
            phone_key="iPhone 13 Pro Max 256GB",
            description="Batteri är 76%",
            passed_filter=False,
        )
        ad_mismatch = Listing(
            id="603",
            heading="Apple iPhone 16 Pro 256 GB",
            price=6700,
            model_name="iPhone 16 Pro",
            memory="128GB",
            phone_key="iPhone 16 Pro 128GB",
            description="Som ny utan repor.",
            passed_filter=False,
        )
        self.pipeline.storage.sync_active_listings([ad_ok, ad_bad, ad_mismatch])
        stats = self.pipeline.storage.refilter_listings(self.pipeline.filter)
        self.assertEqual(stats["newly_passed"], 2)
        self.assertEqual(stats["keys_updated"], 1)

        row_601 = self.pipeline.storage.conn.execute("SELECT passed_filter FROM listings WHERE ad_id='601'").fetchone()
        row_602 = self.pipeline.storage.conn.execute("SELECT passed_filter FROM listings WHERE ad_id='602'").fetchone()
        row_603 = self.pipeline.storage.conn.execute("SELECT passed_filter, memory, phone_key FROM listings WHERE ad_id='603'").fetchone()
        self.assertEqual(row_601["passed_filter"], 1)
        self.assertEqual(row_602["passed_filter"], 0)
        self.assertEqual(row_603["passed_filter"], 1)
        self.assertEqual(row_603["memory"], "256GB")
        self.assertEqual(row_603["phone_key"], "iPhone 16 Pro 256GB")

    def test_auto_sync_reports_adds_updates_and_removes_stale_ads(self):
        # Seed 2 models (iPhone 16 Pro 256GB and iPhone 13 128GB)
        s16 = Listing(
            id="701",
            heading="iPhone 16 Pro 256GB",
            price=7200,
            model_name="iPhone 16 Pro",
            phone_key="iPhone 16 Pro 256GB",
            description="Fint skick",
            image_urls=["https://images.blocketcdn.se/701.jpg"],
            passed_filter=True,
        )
        s13 = Listing(
            id="702",
            heading="iPhone 13 128GB",
            price=3200,
            model_name="iPhone 13",
            phone_key="iPhone 13 128GB",
            description="Bra skick",
            passed_filter=True,
        )
        keeper = Listing(
            id="keep7",
            heading="iPhone 16 Pro 256GB",
            price=7500,
            model_name="iPhone 16 Pro",
            phone_key="iPhone 16 Pro 256GB",
        )
        self.pipeline.storage.sync_active_listings([s16, s13, keeper])
        self.pipeline.storage.mark_disappeared_as_sold({"keep7"}, min_fetch_ratio=0.0)
        self.pipeline.storage.mark_disappeared_as_sold({"keep7"}, min_fetch_ratio=0.0)

        # Create a stale stray HTML file to verify automatic cleanup
        stale_file = os.path.join(self.reports_dir, "iPhone 12", "stale.html")
        os.makedirs(os.path.dirname(stale_file), exist_ok=True)
        with open(stale_file, "w", encoding="utf-8") as fh:
            fh.write("stale")

        res1 = self.pipeline.sync_reports()
        self.assertEqual(res1["variants"], 2)
        self.assertEqual(res1["removed"], 1)
        self.assertFalse(os.path.exists(stale_file))
        self.assertFalse(os.path.exists(os.path.join(self.reports_dir, "iPhone 12")))

        p16 = os.path.join(self.reports_dir, "iPhone 16", "iPhone 16 Pro", "iPhone 16 Pro 256GB.html")
        p13 = os.path.join(self.reports_dir, "iPhone 13", "iPhone 13", "iPhone 13 128GB.html")
        p_index = os.path.join(self.reports_dir, "index.html")
        self.assertTrue(os.path.exists(p16))
        self.assertTrue(os.path.exists(p13))
        self.assertTrue(os.path.exists(p_index))
        with open(p16, "r", encoding="utf-8") as fh:
            text16 = fh.read()
        self.assertIn("[701]", text16)
        self.assertIn("https://images.blocketcdn.se/701.jpg", text16)
        self.assertIn("../../index.html", text16)
        with open(p_index, "r", encoding="utf-8") as fh:
            index_text = fh.read()
        self.assertIn("iPhone 16 Pro 256GB", index_text)
        self.assertIn("iPhone 13 128GB", index_text)
        self.assertIn("[701]", index_text)

        # No-op sync should not rewrite unchanged files
        res_noop = self.pipeline.sync_reports()
        self.assertEqual(res_noop["written"], 0)
        self.assertEqual(res_noop["removed"], 0)

        # When 702 ages past fallback_days (120d), it is removed and empty iPhone 13 folders are pruned
        with self.pipeline.storage.conn:
            self.pipeline.storage.conn.execute(
                "UPDATE listings SET sold_or_expired_at = datetime('now', '-150 days') WHERE ad_id = '702'"
            )
        res2 = self.pipeline.sync_reports()
        self.assertEqual(res2["variants"], 1)
        self.assertEqual(res2["removed"], 1)
        self.assertFalse(os.path.exists(p13))
        self.assertFalse(os.path.exists(os.path.join(self.reports_dir, "iPhone 13")))
        self.assertTrue(os.path.exists(p16))
        with open(p_index, "r", encoding="utf-8") as fh:
            index_after = fh.read()
        self.assertNotIn("[702]", index_after)


if __name__ == "__main__":
    unittest.main()
