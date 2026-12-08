"""
Data models for Blocket Sniper.
Provides strongly typed structures for marketplace listings and metadata extraction.
"""

from dataclasses import dataclass
import re
from typing import Any, Dict, Optional, Tuple


@dataclass
class Listing:
    """Represents a marketplace advertisement on Blocket."""

    id: str
    heading: str
    price: Optional[int] = None
    location: Optional[str] = None
    url: str = ""
    description: str = ""
    memory: Optional[str] = None
    model_name: Optional[str] = None
    phone_key: Optional[str] = None
    passed_filter: Optional[bool] = None
    is_deal: Optional[bool] = None
    ai_reason: Optional[str] = None
    deal_score: Optional[float] = None
    status: str = "active"
    missed_cycles: int = 0
    first_seen: Optional[str] = None
    last_seen: Optional[str] = None
    sold_or_expired_at: Optional[str] = None
    notified_discord: bool = False

    @staticmethod
    def extract_model_and_memory(
        heading: str,
        memory_doc: Optional[str] = None,
        model_hint: Optional[str] = None,
    ) -> Tuple[str, str, str]:
        """
        Extract normalized model (e.g. 'iPhone 13 Pro Max'), storage capacity (e.g. '128GB'),
        and combined phone key (e.g. 'iPhone 13 Pro Max 128GB').
        """
        clean = heading.lower()

        # 1. Determine storage size
        storage = ""
        if memory_doc:
            storage = str(memory_doc).replace(" ", "").upper()
        if not storage:
            storage_match = re.search(r"\b(64|128|256|512)\s*(?:gb|g)\b", clean, re.IGNORECASE)
            if storage_match:
                storage = f"{storage_match.group(1)}GB"
            elif re.search(r"\b1\s*tb\b", clean, re.IGNORECASE):
                storage = "1TB"
            elif re.search(r"\b2\s*tb\b", clean, re.IGNORECASE):
                storage = "2TB"

        # 2. Determine normalized model
        # Check specific variants first (Pro Max, Pro, Plus, Mini, Air)
        model = ""
        for gen in ["17", "16", "15", "14", "13", "12", "11", "x", "xr", "xs", "se"]:
            if f"iphone {gen}" in clean or f"iphone{gen}" in clean or (f" {gen} " in f" {clean} " and "iphone" in clean):
                gen_name = gen.upper() if gen in ["x", "xr", "xs", "se"] else gen
                if "pro max" in clean:
                    model = f"iPhone {gen_name} Pro Max"
                elif "pro" in clean:
                    model = f"iPhone {gen_name} Pro"
                elif "plus" in clean:
                    model = f"iPhone {gen_name} Plus"
                elif "mini" in clean:
                    model = f"iPhone {gen_name} Mini"
                elif re.search(r"(?:\b|\d)air\b", clean):
                    model = f"iPhone {gen_name} Air"
                else:
                    model = f"iPhone {gen_name}"
                break

        # Handle "iPhone Air" listings that omit "17" in the heading
        if not model and re.search(r"\biphone\s*air\b", clean):
            model = "iPhone 17 Air"

        if not model and model_hint:
            model = model_hint
        elif not model:
            model = "iPhone"

        # 3. Create composite phone key e.g. "iPhone 13 128GB"
        if storage:
            phone_key = f"{model} {storage}"
        else:
            phone_key = model

        return model, storage, phone_key

    @classmethod
    def from_api_doc(
        cls,
        doc: Dict[str, Any],
        model_hint: Optional[str] = None,
    ) -> Optional["Listing"]:
        """
        Construct a Listing instance from raw JSON doc returned by the search API.
        Returns None if no valid ID is found.
        """
        raw_id = doc.get("id") or doc.get("ad_id")
        if not raw_id:
            return None

        ad_id = str(raw_id).strip()
        if not ad_id:
            return None

        # Price can be nested: {"amount": 5000} or integer
        price_raw = doc.get("price")
        price: Optional[int] = None
        if isinstance(price_raw, dict):
            price_val = price_raw.get("amount")
        else:
            price_val = price_raw

        if price_val is not None:
            try:
                price = int(price_val)
            except (ValueError, TypeError):
                price = None

        heading = (doc.get("heading") or "").strip()
        location = doc.get("location")
        canonical_url = doc.get("canonical_url")
        url = canonical_url or f"https://www.blocket.se/recommerce/forsale/item/{ad_id}"

        memory_doc = doc.get("memory_size")
        model, storage, phone_key = cls.extract_model_and_memory(
            heading, memory_doc=memory_doc, model_hint=model_hint
        )

        return cls(
            id=ad_id,
            heading=heading,
            price=price,
            location=location,
            url=url,
            memory=storage,
            model_name=model,
            phone_key=phone_key,
        )

    def to_dict(self) -> Dict[str, Any]:
        """Convert listing to dictionary format for backward compatibility."""
        return {
            "id": self.id,
            "heading": self.heading,
            "price": self.price,
            "location": self.location,
            "url": self.url,
            "description": self.description,
            "memory": self.memory,
            "model_name": self.model_name,
            "phone_key": self.phone_key,
            "passed_filter": self.passed_filter,
            "is_deal": self.is_deal,
            "ai_reason": self.ai_reason,
            "deal_score": self.deal_score,
            "status": self.status,
            "missed_cycles": self.missed_cycles,
            "first_seen": self.first_seen,
            "last_seen": self.last_seen,
            "sold_or_expired_at": self.sold_or_expired_at,
            "notified_discord": self.notified_discord,
        }

    def __getitem__(self, key: str) -> Any:
        """Allow dictionary-like access (e.g. listing['id']) for backward compatibility."""
        try:
            return getattr(self, key)
        except AttributeError:
            raise KeyError(key)

    def __contains__(self, key: str) -> bool:
        """Allow 'key in listing' check."""
        return hasattr(self, key)

    def format_summary(self) -> str:
        """Format a concise human-readable summary of the listing."""
        price_str = f"{self.price:,} SEK".replace(",", " ") if self.price is not None else "Price not set"
        return f"[{self.id}] {self.heading} - {price_str}"
