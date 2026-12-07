"""
AI Deal Evaluator powered by Gemini Flash Lite.
Uses historical median market pricing from the database to analyze whether
a listing represents a genuine bargain or has hidden defects explaining the discount.
"""

import json
import logging
from typing import Any, Dict, Optional
import requests

from blocket_sniper.config import DEFAULT_CONFIG, AIConfig
from blocket_sniper.models import Listing

logger = logging.getLogger("BlocketSniper.AIEvaluator")


class GeminiEvaluator:
    """
    Synchronous evaluator that prompts Gemini Flash Lite with market context,
    historical median prices, and listing descriptions to verify real deals.
    """

    def __init__(self, config: Optional[AIConfig] = None) -> None:
        self.config = config or DEFAULT_CONFIG.ai
        self.api_key = self.config.api_key
        self.model = self.config.model
        self.timeout = self.config.timeout
        self.min_discount_pct = self.config.min_discount_pct

    def evaluate_deal(
        self,
        listing: Listing,
        historical_median_price: float,
    ) -> Dict[str, Any]:
        """
        Evaluate if a listing is a good deal compared to the historical median price.
        Returns a dict with: 'is_deal', 'deal_score', 'reason', 'discount_pct', etc.
        """
        if listing.price is None or historical_median_price <= 0:
            return {
                "is_deal": False,
                "deal_score": 0,
                "discount_pct": 0.0,
                "reason": "Missing price or historical baseline.",
            }

        # Calculate discount percentage
        discount_amount = historical_median_price - listing.price
        discount_pct = (discount_amount / historical_median_price) * 100.0

        phone_identifier = listing.phone_key or listing.heading

        # If asking price is above or barely below median, skip AI call
        if discount_pct < self.min_discount_pct:
            return {
                "is_deal": False,
                "deal_score": 3,
                "discount_pct": round(discount_pct, 1),
                "reason": f"Discount {discount_pct:.1f}% is below required threshold of {self.min_discount_pct}%.",
            }

        # If no Gemini API key is provided, provide a graceful heuristic fallback
        if not self.api_key:
            logger.warning(
                "GEMINI_API_KEY not configured. Falling back to rule-based discount evaluation. "
                "Set GEMINI_API_KEY environment variable or in config.py for Gemini Flash Lite analysis."
            )
            is_deal = discount_pct >= self.min_discount_pct
            return {
                "is_deal": is_deal,
                "deal_score": 7 if is_deal else 4,
                "discount_pct": round(discount_pct, 1),
                "reason": (
                    f"Historical median price for {phone_identifier} is {historical_median_price:,.0f} SEK. "
                    f"Listing asks {listing.price:,.0f} SEK ({discount_pct:.1f}% discount). "
                    "Rule-based match (Gemini API key not set)."
                ),
                "condition_summary": "Not analyzed by AI (API key missing)",
            }

        # Build prompt for Gemini Flash Lite
        prompt = (
            f"You are an expert second-hand phone market analyst in Sweden. "
            f"Evaluate if this iPhone listing on Blocket is a genuine good deal or if condition notes explain the discount.\n\n"
            f"Context:\n"
            f"- Model & Storage: {phone_identifier}\n"
            f"- Historical median price in database: {historical_median_price:,.0f} SEK\n"
            f"- Listing asking price: {listing.price:,.0f} SEK\n"
            f"- Calculated discount: {discount_pct:.1f}%\n"
            f"- Listing title: {listing.heading}\n"
            f"- Listing description:\n\"\"\"{listing.description}\"\"\"\n\n"
            f"Evaluate whether the discount is explained by damage, heavy wear, third-party screen, missing FaceID, "
            f"poor battery health, or if this is an authentic, functional bargain. "
            f"Respond strictly in JSON with keys:\n"
            f'{{"is_deal": boolean, "deal_score": integer (1-10), "reason": string, "condition_summary": string}}'
        )

        try:
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.model}:generateContent?key={self.api_key}"
            )
            payload = {
                "contents": [{"parts": [{"text": prompt}]}],
                "generationConfig": {
                    "response_mime_type": "application/json",
                    "temperature": 0.2,
                },
            }

            response = requests.post(
                url,
                json=payload,
                headers={"Content-Type": "application/json"},
                timeout=self.timeout,
            )

            if response.status_code == 200:
                result_json = response.json()
                candidates = result_json.get("candidates", [])
                if candidates:
                    parts = candidates[0].get("content", {}).get("parts", [])
                    if parts and "text" in parts[0]:
                        raw_ai_text = parts[0]["text"]
                        ai_data = json.loads(raw_ai_text)
                        ai_data["discount_pct"] = round(discount_pct, 1)
                        ai_data["historical_median"] = historical_median_price
                        return ai_data

            logger.warning(
                "Gemini API returned status %d: %s",
                response.status_code,
                response.text[:200],
            )

        except requests.exceptions.RequestException as e:
            logger.error("Network error communicating with Gemini API: %s", e)
        except Exception as e:
            logger.error("Failed to parse Gemini API response: %s", e)

        # Fallback if API call failed
        return {
            "is_deal": discount_pct >= self.min_discount_pct,
            "deal_score": 6,
            "discount_pct": round(discount_pct, 1),
            "reason": (
                f"Historical median: {historical_median_price:,.0f} SEK. "
                f"Asking: {listing.price:,.0f} SEK ({discount_pct:.1f}% discount). "
                f"API call failed; evaluated via discount threshold."
            ),
            "condition_summary": "Unverified due to API failure",
        }
