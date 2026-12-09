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
    TITLE_ONLY_EXCLUSIONS: Set[str] = DEFAULT_CONFIG.filter.title_only_exclusions

    _NEGATION_REGEX = re.compile(
        r"\b(?:inga|inget|ingen|utan|ej|inte|aldrig|noll|"
        r"fri(?:a|tt)?\s+från|utloggad\s+(?:från|ur)|avaktiverat|borttaget)\b"
    )
    _HEADING_INCLUDE_REGEX = re.compile(r"\b(?:med|inkl\.?|inklusive)\b")
    _HEADING_ONLY_REGEX = re.compile(r"\b(?:endast|bara|tom|tomt)\b")

    # Matches battery health reports strictly below 80% (e.g. 'batteri 78%', 'batterihälsa: 75%')
    BATTERY_SUB_80_REGEX = re.compile(
        DEFAULT_CONFIG.filter.battery_sub_80_pattern,
        re.IGNORECASE,
    )

    def __init__(self, config: Optional[FilterConfig] = None) -> None:
        cfg = config or DEFAULT_CONFIG.filter
        self.min_price = cfg.min_price
        self.exclusions = cfg.critical_exclusions
        self.title_exclusions = cfg.title_only_exclusions
        self.battery_regex = re.compile(cfg.battery_sub_80_pattern, re.IGNORECASE)

    @classmethod
    def _contains_unnegated_term(cls, clean_text: str, term: str) -> bool:
        """Match `term` on word boundaries unless negated in the local clause."""
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")
        for match in pattern.finditer(clean_text):
            window = clean_text[max(0, match.start() - 48) : match.start()]
            local_clause = re.split(r"[.!?\n;,]|\b(?:men|dock)\b", window)[-1]
            if cls._NEGATION_REGEX.search(local_clause):
                continue
            return True
        return False

    @classmethod
    def _is_standalone_title_exclusion(cls, clean_heading: str, term: str) -> bool:
        """
        Match accessory/box keywords in headings unless clearly listed as
        included extras (e.g. 'iPhone 15 med skal och kartong').
        """
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)")
        for match in pattern.finditer(clean_heading):
            window = clean_heading[max(0, match.start() - 48) : match.start()]
            local_clause = re.split(r"[.!?\n;,|+/\-]", window)[-1]
            if not cls._HEADING_ONLY_REGEX.search(local_clause) and cls._HEADING_INCLUDE_REGEX.search(local_clause):
                continue
            return True
        return False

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
        exclusions: Optional[Set[str]] = None,
        title_exclusions: Optional[Set[str]] = None,
    ) -> Tuple[bool, str]:
        """Evaluate title and price, returning pass/fail and rejection reason."""
        if not heading:
            return False, "Missing heading"

        clean_heading = heading.lower()

        # Reject accessories, boxes, and junk pricing
        if price is not None and price < min_price:
            return False, f"Price {price} SEK below minimum {min_price} SEK"

        active_exclusions = exclusions if exclusions is not None else cls.CRITICAL_EXCLUSIONS
        for term in active_exclusions:
            if cls._contains_unnegated_term(clean_heading, term):
                return False, f"Exclusion keyword '{term}' found in heading"

        active_title_exclusions = (
            title_exclusions if title_exclusions is not None else cls.TITLE_ONLY_EXCLUSIONS
        )
        for term in active_title_exclusions:
            if cls._is_standalone_title_exclusion(clean_heading, term):
                return False, f"Accessory/box keyword '{term}' found in heading"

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
    def evaluate_detail(
        cls,
        description: str,
        exclusions: Optional[Set[str]] = None,
        battery_regex: Optional[re.Pattern] = None,
    ) -> Tuple[bool, str]:
        """Evaluate description, returning pass/fail and rejection reason."""
        if not description:
            return False, "Empty description"

        clean_desc = description.lower()

        active_exclusions = exclusions if exclusions is not None else cls.CRITICAL_EXCLUSIONS
        for term in active_exclusions:
            if cls._contains_unnegated_term(clean_desc, term):
                return False, f"Exclusion keyword '{term}' found in description"

        active_regex = battery_regex if battery_regex is not None else cls.BATTERY_SUB_80_REGEX
        match = active_regex.search(clean_desc)
        if match:
            return False, f"Degraded battery health detected ({match.group(0)})"

        return True, "Passed detail check"

    def evaluate_summary_listing(self, listing: Listing) -> Tuple[bool, str]:
        """Evaluate Listing title and price using instance config, returning (passed, reason)."""
        return self.evaluate_summary(
            listing.heading,
            listing.price,
            min_price=self.min_price,
            exclusions=self.exclusions,
            title_exclusions=self.title_exclusions,
        )

    def evaluate_detail_listing(self, listing: Listing) -> Tuple[bool, str]:
        """Evaluate Listing description using instance config, returning (passed, reason)."""
        return self.evaluate_detail(
            listing.description,
            exclusions=self.exclusions,
            battery_regex=self.battery_regex,
        )

    def check_summary(self, listing: Listing) -> bool:
        """Evaluate Listing title and price using instance config."""
        passed, _ = self.evaluate_summary_listing(listing)
        return passed

    def check_detail(self, listing: Listing) -> bool:
        """Evaluate Listing description using instance config."""
        passed, _ = self.evaluate_detail_listing(listing)
        return passed
