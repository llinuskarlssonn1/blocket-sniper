"""
Discord Webhook notification service.
Delivers rich JSON embeds for verified deals with strict timeouts and error isolation.
"""

from datetime import datetime, timezone
import logging
from typing import Any, Dict, Optional
import requests

from blocket_sniper.config import DEFAULT_CONFIG, DiscordConfig
from blocket_sniper.models import Listing

logger = logging.getLogger("BlocketSniper.Discord")


class DiscordNotifier:
    """
    Synchronous Discord webhook client.
    Sends formatted deal alerts and ensures network hiccups or timeouts
    never crash the main polling loop.
    """

    def __init__(self, config: Optional[DiscordConfig] = None) -> None:
        self.config = config or DEFAULT_CONFIG.discord
        self.webhook_url = self.config.webhook_url.strip()
        self.timeout = self.config.timeout  # Strict 5.0 seconds

    def send_deal_notification(
        self,
        listing: Listing,
        historical_median: float,
        discount_pct: float,
        ai_reason: str,
        deal_score: Optional[int] = None,
    ) -> bool:
        """
        Send a rich JSON embed alert to Discord.
        Returns True if the message was successfully posted, False otherwise.
        Guaranteed not to raise an exception or hang longer than timeout (5.0s).
        """
        if not self.webhook_url:
            logger.info("Discord webhook URL not configured. Set DISCORD_WEBHOOK_URL to enable alerts.")
            return False

        if listing.price is None:
            return False

        # Format price strings cleanly
        asking_str = f"{listing.price:,} SEK".replace(",", " ")
        median_str = f"{int(historical_median):,} SEK".replace(",", " ")
        discount_str = f"{discount_pct:.1f}%"
        phone_title = listing.phone_key or listing.heading

        # Construct rich embed payload
        score_badge = f" [Score: {deal_score}/10]" if deal_score else ""
        embed: Dict[str, Any] = {
            "title": f"🚨 Deal Found: {listing.heading}{score_badge}",
            "url": listing.url,
            "description": (
                f"**Device:** {phone_title}\n"
                f"**Asking Price:** `{asking_str}`\n"
                f"**Historical Median:** `{median_str}`\n"
                f"**Calculated Discount:** **{discount_str} below market**\n\n"
                f"**AI Evaluation (Gemini Flash Lite):**\n"
                f"{ai_reason}\n\n"
                f"🔗 [**View listing on Blocket**]({listing.url})"
            ),
            "color": 0x2ECC71,  # Green
            "fields": [
                {"name": "Asking Price", "value": asking_str, "inline": True},
                {"name": "Historical Median", "value": median_str, "inline": True},
                {"name": "Discount", "value": discount_str, "inline": True},
                {"name": "Location", "value": listing.location or "Not specified", "inline": True},
                {"name": "Direct Link", "value": f"[Open Ad in Browser]({listing.url})", "inline": False},
            ],
            "footer": {
                "text": f"Blocket Sniper • Ad ID: {listing.id}",
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        payload = {
            "username": "Blocket Sniper",
            "embeds": [embed],
        }

        try:
            # Strict 5.0 second timeout prevents Discord issues from stalling execution
            response = requests.post(
                self.webhook_url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )

            if response.status_code in (200, 204):
                logger.info("Discord deal alert delivered successfully for ad [%s].", listing.id)
                return True
            else:
                logger.warning(
                    "Discord webhook rejected alert for ad [%s] with HTTP %d: %s",
                    listing.id,
                    response.status_code,
                    response.text[:200],
                )
                return False

        except requests.exceptions.Timeout:
            logger.warning(
                "Discord webhook timed out (>%.1fs) for ad [%s]. Will retry next cycle.",
                self.timeout,
                listing.id,
            )
            return False
        except requests.exceptions.RequestException as e:
            logger.warning(
                "Discord webhook network error for ad [%s]: %s. Will retry next cycle.",
                listing.id,
                e,
            )
            return False
        except Exception as e:
            logger.error(
                "Unexpected error during Discord webhook notification: %s",
                e,
            )
            return False
