"""
Filtering engine for marketplace ads (Step 1 Deterministic Filter).
Applies deterministic, zero-cost keyword and regex rules to discard defectives,
parts-only sales, accessories, damaged screens, and degraded battery health.
"""

import logging
import re
from typing import Optional, Set, Tuple

from blocket_sniper.config import DEFAULT_CONFIG, FilterConfig
from blocket_sniper.models import Listing

logger = logging.getLogger("BlocketSniper.Filters")


class DeterministicFilter:
    """
    Deterministic rule engine (Step 1 Filter). Discards defectives, parts-only sales,
    screen damage, and degraded batteries before AI analysis.
    """

    CRITICAL_EXCLUSIONS: Set[str] = DEFAULT_CONFIG.filter.critical_exclusions

    # Matches battery health reports strictly below 80% (e.g. 'batteri 78%', 'batterihälsa: 75%')
    BATTERY_SUB_80_REGEX = re.compile(
        DEFAULT_CONFIG.filter.battery_sub_80_pattern,
        re.IGNORECASE,
    )

    def __init__(self, config: Optional[FilterConfig] = None) -> None:
        cfg = config or DEFAULT_CONFIG.filter
        self.min_price = cfg.min_price
        self.exclusions = cfg.critical_exclusions
        self.battery_regex = re.compile(cfg.battery_sub_80_pattern, re.IGNORECASE)

    @classmethod
    def passes_summary_check(
        cls,
        heading: str,
        price: Optional[int],
        min_price: int = 1500,
    ) -> bool:
        """
        Fast title and price check.
        Rejects accessories, boxes, parts, and items below minimum price threshold.
        """
        passed, _ = cls.evaluate_summary(heading, price, min_price)
        return passed

    @classmethod
    def evaluate_summary(
        cls,
        heading: str,
        price: Optional[int],
        min_price: int = 1500,
    ) -> Tuple[bool, str]:
        """Evaluate title and price, returning pass/fail and rejection reason."""
        if not heading:
            return False, "Missing heading"

        clean_heading = heading.lower()

        # Reject accessories, boxes, and junk pricing
        if price is not None and price < min_price:
            return False, f"Price {price} SEK below minimum {min_price} SEK"

        for term in cls.CRITICAL_EXCLUSIONS:
            if term in clean_heading:
                return False, f"Exclusion keyword '{term}' found in heading"

        return True, "Passed summary check"

    @classmethod
    def passes_detail_check(cls, description: str) -> bool:
        """
        Deep description check.
        Rejects descriptions mentioning flaws, lockouts, or sub-80% battery health.
        """
        passed, _ = cls.evaluate_detail(description)
        return passed

    @classmethod
    def evaluate_detail(cls, description: str) -> Tuple[bool, str]:
        """Evaluate description, returning pass/fail and rejection reason."""
        if not description:
            return False, "Empty description"

        clean_desc = description.lower()

        for term in cls.CRITICAL_EXCLUSIONS:
            if term in clean_desc:
                return False, f"Exclusion keyword '{term}' found in description"

        match = cls.BATTERY_SUB_80_REGEX.search(clean_desc)
        if match:
            return False, f"Degraded battery health detected ({match.group(0)})"

        return True, "Passed detail check"

    def check_summary(self, listing: Listing) -> bool:
        """Evaluate Listing title and price using instance config."""
        if not listing.heading:
            return False

        clean_heading = listing.heading.lower()
        if listing.price is not None and listing.price < self.min_price:
            return False

        return not any(term in clean_heading for term in self.exclusions)

    def check_detail(self, listing: Listing) -> bool:
        """Evaluate Listing description using instance config."""
        if not listing.description:
            return False

        clean_desc = listing.description.lower()
        if any(term in clean_desc for term in self.exclusions):
            return False

        if self.battery_regex.search(clean_desc):
            return False

        return True
