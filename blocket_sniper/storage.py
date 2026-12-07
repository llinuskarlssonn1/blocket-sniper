"""
Storage, price tracking, deduplication, and market analytics backed by SQLite.
Tracks active listings, detects price adjustments, records sold/expired items,
enforces TTL data retention, and computes historical market statistics.
"""

from datetime import datetime
import logging
import sqlite3
import statistics
from typing import Any, Dict, Iterable, List, Optional, Set, Tuple, Union

from blocket_sniper.models import Listing

logger = logging.getLogger("BlocketSniper.Storage")


class StorageManager:
    """
    SQLite-backed persistence layer for marketplace tracking and deal analysis.
    """

    def __init__(self, db_path: str = "sniper_cache.db") -> None:
        self.db_path = db_path
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self._init_db()

    def _init_db(self) -> None:
        """Create database tables and indices if they do not exist."""
        with self.conn:
            # Main listings table tracking state, prices, and evaluation results
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS listings (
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

            # Price change history log
            self.conn.execute(
                """
                CREATE TABLE IF NOT EXISTS price_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ad_id TEXT NOT NULL,
                    old_price INTEGER,
                    new_price INTEGER,
                    recorded_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (ad_id) REFERENCES listings(ad_id) ON DELETE CASCADE
                )
                """
            )

            # Indices for fast lookups
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_status ON listings(status)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_phone_key ON listings(phone_key)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_model ON listings(model)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_last_seen ON listings(last_seen)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_notified ON listings(notified_discord)"
            )

    def sync_active_listings(
        self,
        active_listings: List[Listing],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Synchronize a batch of currently active listings fetched from Blocket:
        - If new: insert into DB with status='active' and initial price.
        - If existing: update last_seen and check for price changes.
        Returns a dict summarizing: 'new', 'price_changed', 'unchanged'.
        """
        results: Dict[str, List[Dict[str, Any]]] = {
            "new": [],
            "price_changed": [],
            "unchanged": [],
        }

        with self.conn:
            for item in active_listings:
                cursor = self.conn.execute(
                    """
                    SELECT ad_id, current_price, last_known_price, status, description, passed_filter
                    FROM listings WHERE ad_id = ?
                    """,
                    (item.id,),
                )
                row = cursor.fetchone()

                if row is None:
                    # Brand new listing
                    self.conn.execute(
                        """
                        INSERT INTO listings (
                            ad_id, heading, location, model, memory, phone_key,
                            initial_price, current_price, last_known_price,
                            status, first_seen, last_seen, url, description,
                            passed_filter
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, ?, ?)
                        """,
                        (
                            item.id,
                            item.heading,
                            item.location,
                            item.model_name,
                            item.memory,
                            item.phone_key,
                            item.price,
                            item.price,
                            item.price,
                            item.url,
                            item.description,
                            1 if item.passed_filter else 0,
                        ),
                    )
                    # Initial entry in price history
                    if item.price is not None:
                        self.conn.execute(
                            """
                            INSERT INTO price_history (ad_id, old_price, new_price)
                            VALUES (?, NULL, ?)
                            """,
                            (item.id, item.price),
                        )
                    results["new"].append({
                        "id": item.id,
                        "heading": item.heading,
                        "price": item.price,
                        "phone_key": item.phone_key,
                    })

                else:
                    # Attach cached description if not already loaded on item
                    if row["description"] and not item.description:
                        item.description = row["description"]
                        item.passed_filter = bool(row["passed_filter"])

                    old_price = row["current_price"]
                    new_price = item.price

                    if new_price is not None and old_price is not None and new_price != old_price:
                        # Price changed!
                        self.conn.execute(
                            """
                            UPDATE listings
                            SET current_price = ?,
                                last_known_price = ?,
                                status = 'active',
                                last_seen = CURRENT_TIMESTAMP
                            WHERE ad_id = ?
                            """,
                            (new_price, new_price, item.id),
                        )
                        self.conn.execute(
                            """
                            INSERT INTO price_history (ad_id, old_price, new_price)
                            VALUES (?, ?, ?)
                            """,
                            (item.id, old_price, new_price),
                        )
                        results["price_changed"].append({
                            "id": item.id,
                            "heading": item.heading,
                            "old_price": old_price,
                            "new_price": new_price,
                            "phone_key": item.phone_key,
                        })
                    else:
                        # Price unchanged, update last_seen timestamp and re-activate if previously marked sold
                        self.conn.execute(
                            """
                            UPDATE listings
                            SET last_seen = CURRENT_TIMESTAMP,
                                status = 'active'
                            WHERE ad_id = ?
                            """,
                            (item.id,),
                        )
                        results["unchanged"].append({
                            "id": item.id,
                            "heading": item.heading,
                            "price": old_price,
                        })

        return results

    def mark_disappeared_as_sold(
        self,
        current_active_ids: Set[str],
        model_name: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        """
        Identify ads in the database previously marked 'active' that no longer appear
        in today's active API fetch. Marks them as 'sold_or_expired' and records the time.
        """
        sold_or_expired: List[Dict[str, Any]] = []

        query = "SELECT ad_id, heading, last_known_price, phone_key FROM listings WHERE status = 'active'"
        params: List[Any] = []

        if model_name:
            query += " AND (model = ? OR phone_key LIKE ?)"
            params.extend([model_name, f"%{model_name}%"])

        cursor = self.conn.execute(query, params)
        active_in_db = cursor.fetchall()

        disappeared = [row for row in active_in_db if row["ad_id"] not in current_active_ids]

        if disappeared:
            with self.conn:
                for row in disappeared:
                    self.conn.execute(
                        """
                        UPDATE listings
                        SET status = 'sold_or_expired',
                            sold_or_expired_at = CURRENT_TIMESTAMP
                        WHERE ad_id = ?
                        """,
                        (row["ad_id"],),
                    )
                    sold_or_expired.append({
                        "id": row["ad_id"],
                        "heading": row["heading"],
                        "last_known_price": row["last_known_price"],
                        "phone_key": row["phone_key"],
                    })

        return sold_or_expired

    def cleanup_ttl(self, ttl_days: int) -> int:
        """
        Delete listings older than ttl_days based on last_seen date.
        Prevents database from growing unbounded.
        Returns the number of deleted records.
        """
        with self.conn:
            # Delete old records
            cursor = self.conn.execute(
                """
                DELETE FROM listings
                WHERE last_seen < datetime('now', '-' || ? || ' days')
                """,
                (ttl_days,),
            )
            deleted_count = cursor.rowcount

            # Clean orphaned price history
            self.conn.execute(
                """
                DELETE FROM price_history
                WHERE ad_id NOT IN (SELECT ad_id FROM listings)
                """
            )

        if deleted_count > 0:
            logger.info("TTL Cleanup: Purged %d listings older than %d days.", deleted_count, ttl_days)
        return deleted_count

    def get_historical_median_price(
        self,
        phone_key: str,
        fallback_model: Optional[str] = None,
        min_price: int = 1500,
    ) -> Optional[float]:
        """
        Calculate historical median price for a specific phone key (e.g. 'iPhone 13 128GB').
        If sample size is under 3, falls back to the broader model (e.g. 'iPhone 13').
        """
        # 1. Try exact phone_key match
        cursor = self.conn.execute(
            """
            SELECT last_known_price FROM listings
            WHERE phone_key = ? AND last_known_price >= ?
            """,
            (phone_key, min_price),
        )
        prices = [row[0] for row in cursor.fetchall() if row[0] is not None]

        if len(prices) >= 3:
            return float(statistics.median(prices))

        # 2. Try fallback to model if phone_key had fewer than 3 samples
        if fallback_model:
            cursor = self.conn.execute(
                """
                SELECT last_known_price FROM listings
                WHERE (model = ? OR phone_key LIKE ?) AND last_known_price >= ?
                """,
                (fallback_model, f"%{fallback_model}%", min_price),
            )
            fallback_prices = [row[0] for row in cursor.fetchall() if row[0] is not None]
            if fallback_prices:
                return float(statistics.median(fallback_prices))

        # Return whatever we have if available, else None
        return float(statistics.median(prices)) if prices else None

    def get_market_statistics(
        self,
        model_or_key: Optional[str] = None,
        min_price: int = 1500,
    ) -> Dict[str, Any]:
        """
        Retrieve market summary statistics: total seen, active count, sold count,
        min price, median price, max price, and price drop count.
        """
        where_clauses = ["last_known_price >= ?"]
        params: List[Any] = [min_price]

        if model_or_key:
            where_clauses.append("(phone_key LIKE ? OR model LIKE ?)")
            params.extend([f"%{model_or_key}%", f"%{model_or_key}%"])

        where_sql = " AND ".join(where_clauses)

        cursor = self.conn.execute(
            f"""
            SELECT
                COUNT(*) as total_ads,
                SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) as active_count,
                SUM(CASE WHEN status = 'sold_or_expired' THEN 1 ELSE 0 END) as sold_count
            FROM listings
            WHERE {where_sql}
            """,
            params,
        )
        counts = cursor.fetchone()

        cursor = self.conn.execute(
            f"SELECT last_known_price FROM listings WHERE {where_sql} AND last_known_price IS NOT NULL",
            params,
        )
        prices = [row[0] for row in cursor.fetchall()]

        cursor = self.conn.execute(
            """
            SELECT COUNT(*) FROM price_history
            WHERE old_price > new_price
            """
        )
        price_drops = cursor.fetchone()[0]

        return {
            "total_tracked": counts["total_ads"] or 0,
            "active": counts["active_count"] or 0,
            "sold_or_expired": counts["sold_count"] or 0,
            "price_drops_recorded": price_drops or 0,
            "median_price": float(statistics.median(prices)) if prices else None,
            "min_price": min(prices) if prices else None,
            "max_price": max(prices) if prices else None,
            "sample_size": len(prices),
        }

    def update_ad_details(self, ad_id: str, description: str, passed_filter: bool) -> None:
        """Update full description and filter outcome for an ad."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE listings
                SET description = ?, passed_filter = ?
                WHERE ad_id = ?
                """,
                (description, 1 if passed_filter else 0, ad_id),
            )

    def record_ai_result(
        self,
        ad_id: str,
        is_deal: bool,
        ai_data_json: str,
    ) -> None:
        """Store Step 2 AI deal evaluation result."""
        with self.conn:
            self.conn.execute(
                """
                UPDATE listings
                SET is_deal = ?, ai_evaluation = ?
                WHERE ad_id = ?
                """,
                (1 if is_deal else 0, ai_data_json, ad_id),
            )

    def get_unnotified_deals(self) -> List[Listing]:
        """
        Fetch all verified deals that have not yet been successfully delivered to Discord.
        Enables robust retries on the next cycle if Discord API previously failed.
        """
        cursor = self.conn.execute(
            """
            SELECT ad_id, heading, current_price, location, url, description,
                   memory, model, phone_key, is_deal, ai_evaluation
            FROM listings
            WHERE is_deal = 1 AND notified_discord = 0
            """
        )
        deals: List[Listing] = []
        for row in cursor.fetchall():
            listing = Listing(
                id=row["ad_id"],
                heading=row["heading"],
                price=row["current_price"],
                location=row["location"],
                url=row["url"],
                description=row["description"] or "",
                memory=row["memory"],
                model_name=row["model"],
                phone_key=row["phone_key"],
                passed_filter=True,
                is_deal=True,
            )
            deals.append(listing)
        return deals

    def mark_discord_notified(self, ad_id: str) -> None:
        """Mark that a deal has been successfully notified via Discord webhook."""
        with self.conn:
            self.conn.execute(
                "UPDATE listings SET notified_discord = 1 WHERE ad_id = ?",
                (ad_id,),
            )

    # ---------------- Backward Compatibility Methods ----------------
    def filter_unseen_ids(self, candidate_ids: Iterable[str]) -> Set[str]:
        """Return subset of IDs that do not exist in the database."""
        candidates = list(candidate_ids)
        if not candidates:
            return set()

        seen_ids: Set[str] = set()
        chunk_size = 500

        with self.conn:
            for i in range(0, len(candidates), chunk_size):
                chunk = candidates[i : i + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                query = f"SELECT ad_id FROM listings WHERE ad_id IN ({placeholders})"
                cursor = self.conn.execute(query, chunk)
                seen_ids.update(row[0] for row in cursor.fetchall())

        return set(candidates) - seen_ids

    def record_ads(self, ads: Iterable[Union[Listing, Dict[str, Any]]]) -> None:
        """Persist advertisements (legacy compatibility)."""
        listing_objs: List[Listing] = []
        for ad in ads:
            if isinstance(ad, Listing):
                listing_objs.append(ad)
            elif isinstance(ad, dict) and ad.get("id"):
                listing_objs.append(
                    Listing(
                        id=str(ad["id"]),
                        heading=ad.get("heading", ""),
                        price=ad.get("price"),
                        url=ad.get("url", ""),
                        description=ad.get("description", ""),
                        passed_filter=bool(ad.get("passed_filter", False)),
                    )
                )
        if listing_objs:
            self.sync_active_listings(listing_objs)

    def close(self) -> None:
        """Close SQLite database connection."""
        self.conn.close()

    def __enter__(self) -> "StorageManager":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
