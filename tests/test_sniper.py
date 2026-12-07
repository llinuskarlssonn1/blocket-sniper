"""
Unit tests for Blocket Sniper modules using standard library unittest and unittest.mock.
Verifies synchronous client, models, deterministic filters, storage price tracking,
sold/expired detection, TTL pruning, Gemini AI evaluation, and Discord notifications.
"""

import json
import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
import requests

from blocket_sniper.ai_evaluator import GeminiEvaluator
from blocket_sniper.client import BlocketIngestor
from blocket_sniper.config import AIConfig, Config, DiscordConfig, FilterConfig
from blocket_sniper.discord_notifier import DiscordNotifier
from blocket_sniper.filters import DeterministicFilter
from blocket_sniper.models import Listing
from blocket_sniper.storage import StorageManager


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

    def test_mark_disappeared_as_sold(self):
        ad1 = Listing(id="101", heading="Phone 1", price=3000, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        ad2 = Listing(id="102", heading="Phone 2", price=4000, model_name="iPhone 13", phone_key="iPhone 13 128GB")
        self.storage.sync_active_listings([ad1, ad2])

        # Next cycle: only ad2 is active -> ad1 has disappeared and should be marked sold/expired
        sold = self.storage.mark_disappeared_as_sold(current_active_ids={"102"}, model_name="iPhone 13")
        self.assertEqual(len(sold), 1)
        self.assertEqual(sold[0]["id"], "101")
        self.assertEqual(sold[0]["last_known_price"], 3000)

        # Verify DB status
        cursor = self.storage.conn.execute("SELECT status FROM listings WHERE ad_id = '101'")
        self.assertEqual(cursor.fetchone()["status"], "sold_or_expired")

    def test_historical_median_and_statistics(self):
        # Insert 3 sample listings for iPhone 13 128GB
        ads = [
            Listing(id="1", heading="iPhone 13 128GB", price=4000, model_name="iPhone 13", phone_key="iPhone 13 128GB"),
            Listing(id="2", heading="iPhone 13 128GB", price=4500, model_name="iPhone 13", phone_key="iPhone 13 128GB"),
            Listing(id="3", heading="iPhone 13 128GB", price=5000, model_name="iPhone 13", phone_key="iPhone 13 128GB"),
        ]
        self.storage.sync_active_listings(ads)

        median = self.storage.get_historical_median_price("iPhone 13 128GB")
        self.assertEqual(median, 4500.0)

        stats = self.storage.get_market_statistics("iPhone 13")
        self.assertEqual(stats["total_tracked"], 3)
        self.assertEqual(stats["active"], 3)
        self.assertEqual(stats["median_price"], 4500.0)
        self.assertEqual(stats["min_price"], 4000)
        self.assertEqual(stats["max_price"], 5000)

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
            self.assertIn("3 200 SEK", embed["description"])
            self.assertIn("4 500 SEK", embed["description"])
            self.assertIn("28.9%", embed["description"])
            self.assertEqual(embed["url"], listing.url)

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
        config = AIConfig(api_key="test-api-key", model="gemini-2.0-flash-lite", min_discount_pct=15.0)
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


if __name__ == "__main__":
    unittest.main()
