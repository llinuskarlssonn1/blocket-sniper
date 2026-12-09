"""
Discord Webhook notification service.
Delivers rich JSON embeds for verified deals with strict timeouts and error isolation.
"""

from datetime import datetime, timezone
import logging
from typing import Any, Dict, List, Optional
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

    @staticmethod
    def _format_sek(amount: float) -> str:
        """Format a SEK integer/float cleanly with space thousands separator."""
        return f"{int(round(amount)):,} SEK".replace(",", " ")

    @classmethod
    def _build_comps_text(cls, sold_comps: List[Dict[str, Any]], max_items: int = 5) -> str:
        """Format up to `max_items` newest sold comps cleanly within Discord's 1024-char field limit."""
        lines: List[str] = []
        for comp in sold_comps[:max_items]:
            price_str = cls._format_sek(comp["price"])
            sold_raw = str(comp.get("sold_at") or "")
            date_part = sold_raw[:10] if len(sold_raw) >= 10 else "unknown date"
            loc_part = comp.get("location") or "Unknown"
            heading = (comp.get("heading") or "").strip()
            if len(heading) > 45:
                heading = heading[:42].rstrip() + "..."
            url = (comp.get("url") or "").strip()
            title_part = f"[{heading}]({url})" if url.startswith(("http://", "https://")) else heading
            lines.append(f"• **{price_str}** ({date_part}, {loc_part}) — {title_part}")
        text = "\n".join(lines)
        if len(text) > 1000:
            text = text[:997].rstrip() + "..."
        return text

    def send_deal_notification(
        self,
        listing: Listing,
        historical_median: float,
        discount_pct: float,
        ai_reason: str,
        deal_score: Optional[int] = None,
        sold_comps: Optional[List[Dict[str, Any]]] = None,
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
        asking_str = self._format_sek(listing.price)
        median_str = self._format_sek(historical_median)
        savings_str = self._format_sek(max(0.0, historical_median - listing.price))
        discount_str = f"{discount_pct:.1f}%"
        phone_title = listing.phone_key or listing.heading

        comps = sold_comps or []
        comp_prices = [c["price"] for c in comps if c.get("price") is not None]
        if comp_prices:
            min_comp_str = self._format_sek(min(comp_prices))
            max_comp_str = self._format_sek(max(comp_prices))
            median_field_val = f"{median_str} (n={len(comp_prices)})"
        else:
            median_field_val = median_str

        seller_desc = (listing.description or "").strip()
        if len(seller_desc) > 450:
            seller_desc = seller_desc[:447].rstrip() + "..."
        seller_section = f"\n\n**Seller Description:**\n> {seller_desc.replace(chr(10), chr(10) + '> ')}" if seller_desc else ""

        # Construct rich embed payload (metrics live in fields below to avoid duplication)
        score_badge = f" [Score: {deal_score}/10]" if deal_score else ""
        embed_description = (
            f"**Device:** {phone_title}\n\n"
            f"**AI Evaluation (Gemini Flash Lite):**\n"
            f"{ai_reason}"
            f"{seller_section}"
        )
        if len(embed_description) > 4000:
            embed_description = embed_description[:3997].rstrip() + "..."

        fields: List[Dict[str, Any]] = [
            {"name": "Asking Price", "value": asking_str, "inline": True},
            {"name": "Sold Median", "value": median_field_val, "inline": True},
            {"name": "Discount", "value": f"{discount_str} (-{savings_str})", "inline": True},
            {"name": "Location", "value": listing.location or "Not specified", "inline": True},
        ]
        if comp_prices:
            fields.append({
                "name": "Sold Price Range",
                "value": f"{min_comp_str} – {max_comp_str}",
                "inline": True,
            })
            fields.append({
                "name": f"Recent Sold Comps (showing {min(len(comps), 5)} of {len(comps)})",
                "value": self._build_comps_text(comps, max_items=5),
                "inline": False,
            })
        fields.append({
            "name": "Direct Link",
            "value": f"[View listing on Blocket]({listing.url})",
            "inline": False,
        })

        embed: Dict[str, Any] = {
            "title": f"🚨 Deal Found: {listing.heading}{score_badge}",
            "url": listing.url,
            "description": embed_description,
            "color": 0x2ECC71,  # Green
            "fields": fields,
            "footer": {
                "text": f"Blocket Sniper • Ad ID: {listing.id}",
            },
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }

        valid_photos = [
            u.strip() for u in (listing.image_urls or [])
            if isinstance(u, str) and u.strip().startswith(("http://", "https://"))
        ]
        if valid_photos:
            embed["image"] = {"url": valid_photos[0]}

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
