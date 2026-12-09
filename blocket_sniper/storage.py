"""
Storage, price tracking, deduplication, and market analytics backed by SQLite.
Tracks active listings, enforces TTL expiration, detects sold items with 2-cycle
miss protection, and computes sold-only historical market statistics.
"""

import json
import logging
import sqlite3
import statistics
from typing import Any, Dict, Iterable, List, Optional, Sequence, Set, Tuple, Union

from blocket_sniper.filters import DeterministicFilter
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
        """Configure SQLite PRAGMAs (WAL mode) and create/migrate tables and indices."""
        # Enable WAL mode and relaxed sync to minimize SD-card write wear on Raspberry Pi
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

        with self.conn:
            # Main listings table tracking state, prices, missed cycles, and evaluation results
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
                    missed_cycles INTEGER NOT NULL DEFAULT 0,
                    first_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    last_seen TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    sold_or_expired_at TIMESTAMP,
                    url TEXT,
                    description TEXT,
                    image_urls TEXT,
                    passed_filter INTEGER DEFAULT NULL,
                    is_deal INTEGER DEFAULT NULL,
                    ai_evaluation TEXT,
                    notified_discord INTEGER DEFAULT 0
                )
                """
            )

            # Safe schema migration for existing DBs created before missed_cycles existed
            existing_cols = {
                row["name"]
                for row in self.conn.execute("PRAGMA table_info(listings)").fetchall()
            }
            if "missed_cycles" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE listings ADD COLUMN missed_cycles INTEGER NOT NULL DEFAULT 0"
                )
                logger.info("Migrated listings table: added missed_cycles column.")
            if "image_urls" not in existing_cols:
                self.conn.execute(
                    "ALTER TABLE listings ADD COLUMN image_urls TEXT"
                )
                logger.info("Migrated listings table: added image_urls column.")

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
                "CREATE INDEX IF NOT EXISTS idx_listings_first_seen ON listings(first_seen)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_notified ON listings(notified_discord)"
            )
            self.conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_listings_sold_at ON listings(sold_or_expired_at)"
            )

    def expire_old_listings(self, ttl_days: int = 30) -> int:
        """
        Transition active listings that have reached >= ttl_days without selling
        to status='expired' (preserving the row so re-appearing ads aren't treated as new).
        Must run before sold detection in every cycle.
        """
        with self.conn:
            cursor = self.conn.execute(
                """
                UPDATE listings
                SET status = 'expired',
                    sold_or_expired_at = CURRENT_TIMESTAMP,
                    missed_cycles = 0
                WHERE status = 'active'
                  AND first_seen <= datetime('now', '-' || ? || ' days')
                """,
                (ttl_days,),
            )
            expired_count = cursor.rowcount

        if expired_count > 0:
            logger.info(
                "TTL Expiration: Marked %d active listing(s) >= %d days old as expired.",
                expired_count,
                ttl_days,
            )
        return expired_count

    def sync_active_listings(
        self,
        active_listings: List[Listing],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """
        Synchronize a batch of currently active listings fetched from Blocket:
        - New: insert into DB with status='active', missed_cycles=0, and initial price.
        - Price changed: update current_price and last_known_price, record price_history.
          If a previously expired ad changes price, reactivate it with a fresh TTL window.
          If price dropped (new_price < old_price), reset notification state for re-evaluation.
        - Unchanged: update last_seen and reset missed_cycles=0.
          Expired ads with unchanged price remain 'expired' so stale ads stay out of sold stats.
        """
        results: Dict[str, List[Dict[str, Any]]] = {
            "new": [],
            "price_changed": [],
            "price_dropped": [],
            "unchanged": [],
        }

        with self.conn:
            for item in active_listings:
                cursor = self.conn.execute(
                    """
                    SELECT ad_id, current_price, last_known_price, status,
                           description, image_urls, passed_filter, is_deal, notified_discord
                    FROM listings WHERE ad_id = ?
                    """,
                    (item.id,),
                )
                row = cursor.fetchone()

                if row is None:
                    passed_val = (
                        None
                        if item.passed_filter is None
                        else (1 if item.passed_filter else 0)
                    )
                    image_urls_json = json.dumps(item.image_urls) if item.image_urls else None
                    self.conn.execute(
                        """
                        INSERT INTO listings (
                            ad_id, heading, location, model, memory, phone_key,
                            initial_price, current_price, last_known_price,
                            status, missed_cycles, first_seen, last_seen, url,
                            description, image_urls, passed_filter
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', 0, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP, ?, ?, ?, ?)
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
                            image_urls_json,
                            passed_val,
                        ),
                    )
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
                    # Hydrate cached DB details onto the in-memory Listing
                    if row["description"] and not item.description:
                        item.description = row["description"]
                    if not item.image_urls and row["image_urls"]:
                        item.image_urls = self._parse_image_urls(row["image_urls"])
                    elif item.image_urls and not row["image_urls"]:
                        self.conn.execute(
                            "UPDATE listings SET image_urls = ? WHERE ad_id = ?",
                            (json.dumps(item.image_urls), item.id),
                        )
                    if row["passed_filter"] is not None:
                        item.passed_filter = bool(row["passed_filter"])
                    if row["is_deal"] is not None:
                        item.is_deal = bool(row["is_deal"])
                    item.notified_discord = bool(row["notified_discord"])

                    old_price = row["current_price"]
                    new_price = item.price
                    was_expired = row["status"] == "expired"

                    if new_price is not None and old_price is not None and new_price != old_price:
                        is_drop = new_price < old_price
                        # Reactivate on price change (even if previously expired, give a fresh TTL window)
                        if was_expired:
                            self.conn.execute(
                                """
                                UPDATE listings
                                SET current_price = ?,
                                    last_known_price = ?,
                                    status = 'active',
                                    missed_cycles = 0,
                                    first_seen = CURRENT_TIMESTAMP,
                                    last_seen = CURRENT_TIMESTAMP,
                                    sold_or_expired_at = NULL,
                                    is_deal = CASE WHEN ? THEN NULL ELSE is_deal END,
                                    notified_discord = CASE WHEN ? THEN 0 ELSE notified_discord END
                                WHERE ad_id = ?
                                """,
                                (new_price, new_price, 1 if is_drop else 0, 1 if is_drop else 0, item.id),
                            )
                        else:
                            self.conn.execute(
                                """
                                UPDATE listings
                                SET current_price = ?,
                                    last_known_price = ?,
                                    status = 'active',
                                    missed_cycles = 0,
                                    last_seen = CURRENT_TIMESTAMP,
                                    sold_or_expired_at = NULL,
                                    is_deal = CASE WHEN ? THEN NULL ELSE is_deal END,
                                    notified_discord = CASE WHEN ? THEN 0 ELSE notified_discord END
                                WHERE ad_id = ?
                                """,
                                (new_price, new_price, 1 if is_drop else 0, 1 if is_drop else 0, item.id),
                            )

                        if is_drop:
                            item.is_deal = None
                            item.notified_discord = False

                        self.conn.execute(
                            """
                            INSERT INTO price_history (ad_id, old_price, new_price)
                            VALUES (?, ?, ?)
                            """,
                            (item.id, old_price, new_price),
                        )

                        change_info = {
                            "id": item.id,
                            "heading": item.heading,
                            "old_price": old_price,
                            "new_price": new_price,
                            "phone_key": item.phone_key,
                        }
                        results["price_changed"].append(change_info)
                        if is_drop:
                            results["price_dropped"].append(change_info)

                    elif new_price is not None and old_price is None:
                        # Backfill missing price without inventing a price drop
                        new_status = "expired" if was_expired else "active"
                        self.conn.execute(
                            """
                            UPDATE listings
                            SET current_price = ?,
                                last_known_price = ?,
                                status = ?,
                                missed_cycles = 0,
                                last_seen = CURRENT_TIMESTAMP
                            WHERE ad_id = ?
                            """,
                            (new_price, new_price, new_status, item.id),
                        )
                        item.status = new_status
                        results["unchanged"].append({
                            "id": item.id,
                            "heading": item.heading,
                            "price": new_price,
                        })

                    else:
                        # Price unchanged: keep expired ads expired; otherwise active and reset missed_cycles
                        if was_expired:
                            self.conn.execute(
                                """
                                UPDATE listings
                                SET last_seen = CURRENT_TIMESTAMP,
                                    missed_cycles = 0
                                WHERE ad_id = ?
                                """,
                                (item.id,),
                            )
                            item.status = "expired"
                        else:
                            self.conn.execute(
                                """
                                UPDATE listings
                                SET last_seen = CURRENT_TIMESTAMP,
                                    status = 'active',
                                    sold_or_expired_at = NULL,
                                    missed_cycles = 0
                                WHERE ad_id = ?
                                """,
                                (item.id,),
                            )
                            item.status = "active"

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
        miss_threshold: int = 2,
        min_fetch_ratio: float = 0.3,
    ) -> List[Dict[str, Any]]:
        """
        Increment missed_cycles for active DB listings missing from the current fetch.
        Only transitions an ad to status='sold' (using last_known_price) once
        missed_cycles >= miss_threshold (default 2).
        Includes a sanity guard against empty or suspiciously incomplete scrapes.
        """
        if not current_active_ids:
            logger.warning("Sanity guard: current_active_ids is empty; skipping sold detection.")
            return []

        query = (
            "SELECT ad_id, heading, last_known_price, phone_key, missed_cycles "
            "FROM listings WHERE status = 'active'"
        )
        params: List[Any] = []

        if model_name:
            query += " AND (model = ? OR phone_key LIKE ?)"
            params.extend([model_name, f"%{model_name}%"])

        active_in_db = self.conn.execute(query, params).fetchall()
        if not active_in_db:
            return []

        # Sanity guard: if a healthy DB suddenly sees <30% of its active ads, assume broken/truncated scrape
        if len(active_in_db) >= 10 and len(current_active_ids) < len(active_in_db) * min_fetch_ratio:
            logger.warning(
                "Sanity guard: fetched %d active IDs vs %d active in DB (< %.0f%%); skipping sold detection.",
                len(current_active_ids),
                len(active_in_db),
                min_fetch_ratio * 100,
            )
            return []

        disappeared = [row for row in active_in_db if row["ad_id"] not in current_active_ids]
        sold_listings: List[Dict[str, Any]] = []

        if disappeared:
            with self.conn:
                for row in disappeared:
                    new_misses = (row["missed_cycles"] or 0) + 1
                    if new_misses >= miss_threshold:
                        self.conn.execute(
                            """
                            UPDATE listings
                            SET status = 'sold',
                                sold_or_expired_at = CURRENT_TIMESTAMP,
                                missed_cycles = ?
                            WHERE ad_id = ?
                            """,
                            (new_misses, row["ad_id"]),
                        )
                        sold_listings.append({
                            "id": row["ad_id"],
                            "heading": row["heading"],
                            "last_known_price": row["last_known_price"],
                            "phone_key": row["phone_key"],
                            "missed_cycles": new_misses,
                        })
                    else:
                        self.conn.execute(
                            "UPDATE listings SET missed_cycles = ? WHERE ad_id = ?",
                            (new_misses, row["ad_id"]),
                        )

        return sold_listings

    def cleanup_ttl(self, ttl_days: int) -> int:
        """
        Hard-delete listings whose last_seen is older than ttl_days.
        Used by the explicit `cleanup` CLI command to reclaim disk space.
        """
        with self.conn:
            cursor = self.conn.execute(
                """
                DELETE FROM listings
                WHERE last_seen < datetime('now', '-' || ? || ' days')
                """,
                (ttl_days,),
            )
            deleted_count = cursor.rowcount

            self.conn.execute(
                """
                DELETE FROM price_history
                WHERE ad_id NOT IN (SELECT ad_id FROM listings)
                """
            )

        if deleted_count > 0:
            logger.info("TTL Cleanup: Purged %d listings older than %d days.", deleted_count, ttl_days)
        return deleted_count

    @staticmethod
    def _parse_image_urls(raw_json: Optional[str]) -> List[str]:
        """Safely decode JSON-encoded image URLs stored in SQLite."""
        if not raw_json:
            return []
        try:
            parsed = json.loads(raw_json)
            if isinstance(parsed, list):
                return [str(u) for u in parsed if u]
        except Exception:
            pass
        return []

    @staticmethod
    def _filter_valid_sold_rows(
        rows: Iterable[sqlite3.Row],
        min_price: int,
        max_samples: Optional[int] = None,
    ) -> List[sqlite3.Row]:
        """Keep sold rows that meet min_price and deterministic title/summary quality checks."""
        valid: List[sqlite3.Row] = []
        for row in rows:
            price = row["last_known_price"]
            heading = row["heading"]
            if price is None or price < min_price:
                continue
            if not DeterministicFilter.passes_summary_check(heading, price, min_price=min_price):
                continue
            valid.append(row)
            if max_samples is not None and len(valid) >= max_samples:
                break
        return valid

    @classmethod
    def _filter_valid_sold_prices(
        cls,
        rows: Iterable[sqlite3.Row],
        min_price: int,
        max_samples: Optional[int] = None,
    ) -> List[int]:
        """Keep sold prices that meet min_price and deterministic title/summary quality checks."""
        return [
            int(row["last_known_price"])
            for row in cls._filter_valid_sold_rows(rows, min_price, max_samples=max_samples)
        ]

    def _fetch_sold_rows(
        self,
        where_sql: str,
        params: Sequence[Any],
        min_price: int,
        days_window: Optional[int],
        max_samples: Optional[int],
    ) -> List[sqlite3.Row]:
        """Fetch valid sold rows newest-first, optionally restricted by age and count."""
        sql = (
            "SELECT ad_id, heading, location, model, memory, phone_key, "
            "initial_price, last_known_price, url, description, image_urls, "
            "first_seen, last_seen, sold_or_expired_at "
            "FROM listings "
            f"WHERE {where_sql} "
            "AND status = 'sold' "
            "AND last_known_price >= ? "
            "AND (passed_filter IS NULL OR passed_filter = 1)"
        )
        query_params: List[Any] = [*params, min_price]

        if days_window is not None:
            sql += " AND COALESCE(sold_or_expired_at, last_seen) >= datetime('now', '-' || ? || ' days')"
            query_params.append(days_window)

        sql += " ORDER BY COALESCE(sold_or_expired_at, last_seen) DESC, rowid DESC"
        rows = self.conn.execute(sql, query_params).fetchall()
        return self._filter_valid_sold_rows(rows, min_price, max_samples=max_samples)

    def _get_rolling_sold_rows(
        self,
        where_sql: str,
        params: Sequence[Any],
        min_price: int,
        min_samples: int,
        window_days: Optional[int],
        max_samples: Optional[int],
        fallback_days: Optional[int],
    ) -> List[sqlite3.Row]:
        """
        Return valid sold rows from the primary rolling window, extending to
        fallback_days (capped at min_samples) only when the primary window lacks data.
        """
        rows = self._fetch_sold_rows(
            where_sql=where_sql,
            params=params,
            min_price=min_price,
            days_window=window_days,
            max_samples=max_samples,
        )
        if len(rows) >= min_samples or window_days is None:
            return rows

        if fallback_days is not None and fallback_days > window_days:
            fallback_cap = min_samples if max_samples is None else min(min_samples, max_samples)
            return self._fetch_sold_rows(
                where_sql=where_sql,
                params=params,
                min_price=min_price,
                days_window=fallback_days,
                max_samples=fallback_cap,
            )

        return rows

    def _get_rolling_sold_prices(
        self,
        where_sql: str,
        params: Sequence[Any],
        min_price: int,
        min_samples: int,
        window_days: Optional[int],
        max_samples: Optional[int],
        fallback_days: Optional[int],
    ) -> List[int]:
        """Return valid sold prices from the rolling window."""
        rows = self._get_rolling_sold_rows(
            where_sql=where_sql,
            params=params,
            min_price=min_price,
            min_samples=min_samples,
            window_days=window_days,
            max_samples=max_samples,
            fallback_days=fallback_days,
        )
        return [int(row["last_known_price"]) for row in rows]

    def resolve_sold_phone_key(self, model_input: str) -> Optional[str]:
        """Return the canonical phone_key if it matches a sold listing case-insensitively."""
        row = self.conn.execute(
            """
            SELECT phone_key FROM listings
            WHERE status = 'sold' AND LOWER(phone_key) = LOWER(?)
            LIMIT 1
            """,
            (model_input.strip(),),
        ).fetchone()
        return row["phone_key"] if row else None

    def get_sold_baseline_listings(
        self,
        phone_key: str,
        min_price: int = 1500,
        min_samples: int = 5,
        window_days: Optional[int] = 60,
        max_samples: Optional[int] = 25,
        fallback_days: Optional[int] = 120,
    ) -> List[Dict[str, Any]]:
        """
        Return the exact sold listings that count toward `get_historical_median_price`
        for `phone_key`, ordered newest first, including descriptions and image URLs.
        """
        rows = self._get_rolling_sold_rows(
            where_sql="phone_key = ?",
            params=(phone_key,),
            min_price=min_price,
            min_samples=min_samples,
            window_days=window_days,
            max_samples=max_samples,
            fallback_days=fallback_days,
        )
        return [
            {
                "id": row["ad_id"],
                "heading": row["heading"],
                "phone_key": row["phone_key"],
                "price": int(row["last_known_price"]),
                "initial_price": row["initial_price"],
                "location": row["location"],
                "url": row["url"],
                "description": row["description"] or "",
                "image_urls": self._parse_image_urls(row["image_urls"]),
                "first_seen": row["first_seen"],
                "last_seen": row["last_seen"],
                "sold_at": row["sold_or_expired_at"] or row["last_seen"],
            }
            for row in rows
        ]

    def get_sold_variants_summary(
        self,
        model_filter: Optional[str] = None,
        min_price: int = 1500,
        min_samples: int = 5,
        window_days: Optional[int] = 60,
        max_samples: Optional[int] = 25,
        fallback_days: Optional[int] = 120,
    ) -> List[Dict[str, Any]]:
        """
        Summarize every `phone_key` with sold data using the rolling median baseline.
        """
        query = (
            "SELECT DISTINCT phone_key FROM listings "
            "WHERE status = 'sold' AND phone_key IS NOT NULL AND phone_key != ''"
        )
        params: List[Any] = []
        if model_filter:
            query += " AND (phone_key LIKE ? OR model LIKE ?)"
            params.extend([f"%{model_filter}%", f"%{model_filter}%"])

        key_rows = self.conn.execute(query, params).fetchall()
        summaries: List[Dict[str, Any]] = []
        for kr in key_rows:
            pk = kr["phone_key"]
            items = self.get_sold_baseline_listings(
                phone_key=pk,
                min_price=min_price,
                min_samples=min_samples,
                window_days=window_days,
                max_samples=max_samples,
                fallback_days=fallback_days,
            )
            if not items:
                continue
            prices = [item["price"] for item in items]
            summaries.append({
                "phone_key": pk,
                "count": len(items),
                "ready": len(items) >= min_samples,
                "median_price": float(statistics.median(prices)),
                "min_price": min(prices),
                "max_price": max(prices),
            })

        summaries.sort(key=lambda s: (-s["count"], s["phone_key"]))
        return summaries

    def get_active_variant_counts(self, min_price: int = 1500) -> Dict[str, int]:
        """Return count of active non-rejected listings per `phone_key`."""
        rows = self.conn.execute(
            """
            SELECT phone_key, COUNT(*) AS cnt
            FROM listings
            WHERE status = 'active'
              AND phone_key IS NOT NULL
              AND phone_key != ''
              AND (last_known_price IS NULL OR last_known_price >= ?)
              AND (passed_filter IS NULL OR passed_filter = 1)
            GROUP BY phone_key
            """,
            (min_price,),
        ).fetchall()
        return {row["phone_key"]: int(row["cnt"]) for row in rows}

    def get_historical_median_price(
        self,
        phone_key: str,
        fallback_model: Optional[str] = None,
        min_price: int = 1500,
        min_samples: int = 5,
        window_days: Optional[int] = 60,
        max_samples: Optional[int] = 25,
        fallback_days: Optional[int] = 120,
    ) -> Optional[float]:
        """
        Calculate historical median price strictly from recent sold listings (status = 'sold').
        Excludes defective/junk ads (below min_price, failed deterministic filter, or
        failing summary checks). Uses a rolling window (`window_days`, capped at `max_samples`
        newest sales), extending to `fallback_days` only if fewer than `min_samples` exist.
        """
        # 1. Try exact phone_key match (sold only, not failed filter)
        prices = self._get_rolling_sold_prices(
            where_sql="phone_key = ?",
            params=(phone_key,),
            min_price=min_price,
            min_samples=min_samples,
            window_days=window_days,
            max_samples=max_samples,
            fallback_days=fallback_days,
        )

        if len(prices) >= min_samples:
            return float(statistics.median(prices))

        # 2. Fallback to broader model_name sold median if phone_key lacked enough samples
        if fallback_model:
            fallback_prices = self._get_rolling_sold_prices(
                where_sql="(model = ? OR phone_key LIKE ?)",
                params=(fallback_model, f"%{fallback_model}%"),
                min_price=min_price,
                min_samples=min_samples,
                window_days=window_days,
                max_samples=max_samples,
                fallback_days=fallback_days,
            )
            if len(fallback_prices) >= min_samples:
                return float(statistics.median(fallback_prices))

        return None

    def get_market_statistics(
        self,
        model_or_key: Optional[str] = None,
        min_price: int = 1500,
        min_samples: int = 5,
        window_days: Optional[int] = 60,
        max_samples: Optional[int] = 25,
        fallback_days: Optional[int] = 120,
    ) -> Dict[str, Any]:
        """
        Retrieve market summary statistics: counts by lifecycle state and
        sold-only rolling median/min/max prices (excluding defective/expired/active ads).
        """
        where_clauses = ["1=1"]
        params: List[Any] = []

        if model_or_key:
            where_clauses.append("(phone_key LIKE ? OR model LIKE ?)")
            params.extend([f"%{model_or_key}%", f"%{model_or_key}%"])

        where_sql = " AND ".join(where_clauses)

        counts = self.conn.execute(
            f"""
            SELECT
                COUNT(*) as total_ads,
                SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) as active_count,
                SUM(CASE WHEN status = 'sold' THEN 1 ELSE 0 END) as sold_count,
                SUM(CASE WHEN status = 'expired' THEN 1 ELSE 0 END) as expired_count
            FROM listings
            WHERE {where_sql}
            """,
            params,
        ).fetchone()

        # Price baseline metrics strictly from recent clean sold listings
        prices = self._get_rolling_sold_prices(
            where_sql=where_sql,
            params=params,
            min_price=min_price,
            min_samples=min_samples,
            window_days=window_days,
            max_samples=max_samples,
            fallback_days=fallback_days,
        )

        if model_or_key:
            price_drops = self.conn.execute(
                """
                SELECT COUNT(*) FROM price_history ph
                JOIN listings l ON ph.ad_id = l.ad_id
                WHERE ph.old_price > ph.new_price
                  AND (l.phone_key LIKE ? OR l.model LIKE ?)
                """,
                (f"%{model_or_key}%", f"%{model_or_key}%"),
            ).fetchone()[0]
        else:
            price_drops = self.conn.execute(
                "SELECT COUNT(*) FROM price_history WHERE old_price > new_price"
            ).fetchone()[0]

        sold_count = counts["sold_count"] or 0
        expired_count = counts["expired_count"] or 0

        return {
            "total_tracked": counts["total_ads"] or 0,
            "active": counts["active_count"] or 0,
            "sold": sold_count,
            "expired": expired_count,
            "sold_or_expired": sold_count + expired_count,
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

    def mark_filter_failed(self, ad_id: str) -> None:
        """Mark an ad as failing deterministic filtering without overwriting description."""
        with self.conn:
            self.conn.execute(
                "UPDATE listings SET passed_filter = 0 WHERE ad_id = ?",
                (ad_id,),
            )

    def refilter_listings(
        self,
        filter_engine: DeterministicFilter,
        refresh_phone_keys: bool = True,
    ) -> Dict[str, int]:
        """
        Re-evaluate cached listings using the current deterministic filter rules and
        optionally refresh heading-first model/storage keys.
        """
        rows = self.conn.execute(
            """
            SELECT ad_id, heading, last_known_price, current_price, model,
                   memory, phone_key, description, passed_filter
            FROM listings
            """
        ).fetchall()

        stats = {
            "total_checked": len(rows),
            "newly_passed": 0,
            "newly_failed": 0,
            "keys_updated": 0,
        }

        with self.conn:
            for row in rows:
                price = row["current_price"] if row["current_price"] is not None else row["last_known_price"]
                desc = (row["description"] or "").strip()
                temp_listing = Listing(
                    id=row["ad_id"],
                    heading=row["heading"],
                    price=price,
                    description=desc,
                )
                ok_summary, _ = filter_engine.evaluate_summary_listing(temp_listing)

                if not ok_summary:
                    new_passed: Optional[int] = 0
                elif desc:
                    ok_detail, _ = filter_engine.evaluate_detail_listing(temp_listing)
                    new_passed = 1 if ok_detail else 0
                else:
                    new_passed = None

                old_passed = row["passed_filter"]
                if new_passed != old_passed:
                    if new_passed == 1:
                        stats["newly_passed"] += 1
                    elif new_passed == 0:
                        stats["newly_failed"] += 1

                new_model, new_memory, new_key = row["model"], row["memory"], row["phone_key"]
                if refresh_phone_keys:
                    parsed_model, parsed_mem, parsed_key = Listing.extract_model_and_memory(
                        row["heading"],
                        memory_doc=row["memory"],
                        model_hint=row["model"],
                    )
                    if (parsed_model, parsed_mem, parsed_key) != (row["model"], row["memory"], row["phone_key"]):
                        new_model, new_memory, new_key = parsed_model, parsed_mem, parsed_key
                        stats["keys_updated"] += 1

                if new_passed != old_passed or (new_model, new_memory, new_key) != (row["model"], row["memory"], row["phone_key"]):
                    self.conn.execute(
                        """
                        UPDATE listings
                        SET passed_filter = ?, model = ?, memory = ?, phone_key = ?
                        WHERE ad_id = ?
                        """,
                        (new_passed, new_model, new_memory, new_key, row["ad_id"]),
                    )

        return stats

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
        Fetch all active verified deals that have not yet been successfully delivered to Discord.
        Enables robust retries on the next cycle if Discord API previously failed.
        """
        cursor = self.conn.execute(
            """
            SELECT ad_id, heading, current_price, location, url, description,
                   image_urls, memory, model, phone_key, is_deal, ai_evaluation
            FROM listings
            WHERE is_deal = 1 AND notified_discord = 0 AND status = 'active'
            """
        )
        deals: List[Listing] = []
        for row in cursor.fetchall():
            ai_reason = None
            deal_score = None
            if row["ai_evaluation"]:
                try:
                    ai_data = json.loads(row["ai_evaluation"])
                    ai_reason = ai_data.get("reason")
                    deal_score = ai_data.get("deal_score")
                except (ValueError, TypeError):
                    pass

            listing = Listing(
                id=row["ad_id"],
                heading=row["heading"],
                price=row["current_price"],
                location=row["location"],
                url=row["url"],
                description=row["description"] or "",
                image_urls=self._parse_image_urls(row["image_urls"]),
                memory=row["memory"],
                model_name=row["model"],
                phone_key=row["phone_key"],
                passed_filter=True,
                is_deal=True,
                ai_reason=ai_reason,
                deal_score=deal_score,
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
                        passed_filter=ad.get("passed_filter"),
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
