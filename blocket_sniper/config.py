"""
Configuration settings for Blocket Sniper.
Centralizes API endpoints, browser headers, search parameters, filter rules,
database settings, Gemini AI deal evaluation, and Discord webhook notifications.
"""

from dataclasses import dataclass, field
import os
from typing import Dict, List, Optional, Set


# Map human-readable iPhone model names to Blocket's mobile_model filter ID
IPHONE_MODEL_MAP: Dict[str, str] = {
    "iphone 12": "3",
    "iphone 13": "4",
    "iphone 14": "5",
    "iphone 15": "6",
    "iphone 16": "7",
    "iphone 17": "3066",
    "iphone se": "2",
    # Short forms
    "12": "3",
    "13": "4",
    "14": "5",
    "15": "6",
    "16": "7",
    "17": "3066",
    "se": "2",
}


@dataclass
class StorageConfig:
    """Database persistence and retention configuration."""
    db_path: str = "sniper_cache.db"
    # Time-to-live (TTL) window in days before active listings are marked expired.
    ttl_days: int = 30
    # Minimum number of sold samples required to trust a phone_key or model median.
    min_sold_samples: int = 5
    # Rolling time window (days) and sample cap to keep sold medians fresh.
    median_window_days: int = 60
    median_max_samples: int = 25
    # Extended window (days) used only when primary window has fewer than min_sold_samples.
    median_fallback_days: int = 120
    # Directory where per-model sold-baseline HTML reports are automatically synced (None disables).
    reports_dir: Optional[str] = "reports"


@dataclass
class FilterConfig:
    """Rules and exclusions for deal evaluation (Step 1 Deterministic Filter)."""
    # Exclude accessories, phone cases, and junk pricing below this amount (SEK)
    min_price: int = 1500

    # Defect/lockout keywords disqualified in both headings and descriptions
    critical_exclusions: Set[str] = field(
        default_factory=lambda: {
            "trasig",
            "defekt",
            "spricka",
            "krossad",
            "repor",
            "repad",
            "glapp",
            "icloud",
            "låst",
            "operatörslåst",
            "reservdelar",
            "sönder",
            "fungerar ej",
            "startar ej",
            "touch ur funktion",
            "fuktskadad",
            "bortskänkes",
        }
    )

    # Accessory/box-only keywords checked in headings only (not in descriptions)
    title_only_exclusions: Set[str] = field(
        default_factory=lambda: {
            "skal",
            "fodral",
            "kartong",
            "endast låda",
        }
    )

    # Matches battery health reports strictly below 80% (e.g. 'batteri 78%', 'batterihälsa: 75%')
    battery_sub_80_pattern: str = (
        r"(?:batteri(?:hälsa)?|battery)\D*(?:[0-7][0-9]|10)\s*%"
    )


@dataclass
class SearchConfig:
    """Blocket marketplace search parameters."""
    base_url: str = (
        "https://www.blocket.se/recommerce/forsale/search/api/search/SEARCH_ID_BAP_COMMON"
    )
    brand: str = "631"                # Apple
    category: str = "2.93.3217.39"     # Mobiltelefoner
    # mobile_model ID on Blocket (e.g. '4'=iPhone 13, '5'=iPhone 14, '6'=iPhone 15)
    model: str = "6"
    model_name: str = "iPhone 15"
    query: Optional[str] = None       # Optional free-text search (q param)
    # Blocket location filter codes: Göteborg ('1.300014.311480') and Halland ('0.300013')
    locations: List[str] = field(
        default_factory=lambda: ["1.300014.311480", "0.300013"]
    )
    max_pages: int = 5                # Number of search pages to paginate through
    retries: int = 3


@dataclass
class AIConfig:
    """Gemini Flash Lite configuration for Step 2 AI deal evaluation."""
    # API key read from environment variable or set directly here
    api_key: str = field(
        default_factory=lambda: os.getenv("GEMINI_API_KEY", os.getenv("GOOGLE_API_KEY", ""))
    )
    model: str = "gemini-3.5-flash-lite"
    # Minimum discount % compared to historical median price to trigger Gemini AI evaluation
    min_discount_pct: float = 15.0
    timeout: float = 10.0


@dataclass
class DiscordConfig:
    """Discord webhook notification settings."""
    # Webhook URL read from environment or set directly here
    webhook_url: str = field(
        default_factory=lambda: os.getenv("DISCORD_WEBHOOK_URL", "")
    )
    # Strict 5.0 second timeout to ensure polling loop never hangs
    timeout: float = 5.0
    enabled: bool = True


@dataclass
class ClientConfig:
    """Synchronous network settings and browser impersonation."""
    search_timeout: float = 10.0
    detail_timeout: float = 8.0
    delay_between_requests: float = 1.0      # Minimum polite delay between requests (seconds)
    delay_between_requests_max: float = 2.0  # Upper bound for randomized delay (seconds)
    impersonate_profile: str = "chrome110"

    headers: Dict[str, str] = field(
        default_factory=lambda: {
            "Accept": "application/json, text/plain, */*",
            "Accept-Encoding": "gzip, deflate, br, zstd",
            "Accept-Language": "sv-SE,sv;q=0.9,en-US;q=0.8,en;q=0.7",
            "Referer": "https://www.blocket.se/",
            "Sec-Ch-Ua": '"Chromium";v="154", "Google Chrome";v="154", "Not A(Brand";v="99"',
            "Sec-Ch-Ua-Mobile": "?0",
            "Sec-Ch-Ua-Platform": '"Windows"',
            "Sec-Fetch-Dest": "empty",
            "Sec-Fetch-Mode": "cors",
            "Sec-Fetch-Site": "same-origin",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) "
                "Chrome/154.0.0.0 Safari/537.36"
            ),
        }
    )


@dataclass
class Config:
    """Root configuration combining all components."""
    # Operational mode: 'gather' for market baseline gathering, 'find-deals' for deal finding
    mode: str = "gather"
    storage: StorageConfig = field(default_factory=StorageConfig)
    filter: FilterConfig = field(default_factory=FilterConfig)
    search: SearchConfig = field(default_factory=SearchConfig)
    ai: AIConfig = field(default_factory=AIConfig)
    discord: DiscordConfig = field(default_factory=DiscordConfig)
    client: ClientConfig = field(default_factory=ClientConfig)

    def set_iphone_model(self, model_input: str) -> None:
        """Easily set the target iPhone model by name or ID (e.g. 'iPhone 13' or '13' or '4')."""
        clean_input = model_input.strip().lower()
        if clean_input in IPHONE_MODEL_MAP:
            self.search.model = IPHONE_MODEL_MAP[clean_input]
            self.search.model_name = f"iPhone {clean_input.replace('iphone', '').strip().upper()}"
        elif clean_input.isdigit():
            self.search.model = clean_input
            self.search.model_name = f"iPhone (ID: {clean_input})"
        else:
            # Fallback to text query (clear model ID so default model doesn't constrain query)
            self.search.model = ""
            self.search.query = model_input
            self.search.model_name = model_input


# Default shared configuration instance
DEFAULT_CONFIG = Config()
