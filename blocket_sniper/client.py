"""
Network client for interacting with Blocket endpoints synchronously.
Handles browser fingerprint spoofing via curl_cffi and robust HTML/JSON description extraction.
"""

import html
import logging
import random
import re
import time
from typing import Any, Dict, List, Optional, Tuple
from curl_cffi import requests

from blocket_sniper.config import DEFAULT_CONFIG, ClientConfig, SearchConfig

logger = logging.getLogger("BlocketSniper.Client")


class BlocketIngestor:
    """
    Synchronous network engine handling browser fingerprint spoofing,
    session reuse, rate-limiting, and error handling.
    """

    def __init__(
        self,
        client_config: Optional[ClientConfig] = None,
        search_config: Optional[SearchConfig] = None,
    ) -> None:
        self.client_config = client_config or DEFAULT_CONFIG.client
        self.search_config = search_config or DEFAULT_CONFIG.search

        # Synchronous curl_cffi session with browser TLS fingerprint impersonation
        self.session = requests.Session(
            impersonate=self.client_config.impersonate_profile
        )
        self.headers = dict(self.client_config.headers)
        self.last_page_error: bool = False
        self.last_fetch_complete: bool = True

    def fetch_search_page(
        self,
        brand: Optional[str] = None,
        category: Optional[str] = None,
        model: Optional[str] = None,
        query: Optional[str] = None,
        locations: Optional[List[str]] = None,
        page: int = 1,
        retries: Optional[int] = None,
    ) -> Tuple[List[Dict[str, Any]], int, int]:
        """
        Query the Blocket BAP search API synchronously for listings matching criteria.
        Returns a tuple: (docs_list, total_matches, last_page_number).
        Retries on rate-limiting with exponential backoff.
        """
        base_url = self.search_config.base_url
        params: Dict[str, Any] = {
            "brand": brand or self.search_config.brand,
            "product_category": category or self.search_config.category,
            "page": page,
        }

        # Model ID filter if provided
        selected_model = model or self.search_config.model
        if selected_model:
            params["mobile_model"] = selected_model

        # Free-text search query if provided
        selected_query = query or self.search_config.query
        if selected_query:
            params["q"] = selected_query

        # Region/municipality filter if provided (e.g. Göteborg + Halland)
        selected_locations = (
            locations if locations is not None else self.search_config.locations
        )
        if selected_locations:
            params["location"] = list(selected_locations)

        max_retries = retries if retries is not None else self.search_config.retries
        self.last_page_error = False

        for attempt in range(1, max_retries + 1):
            try:
                response = self.session.get(
                    url=base_url,
                    headers=self.headers,
                    params=params,
                    timeout=self.client_config.search_timeout,
                )

                if response.status_code == 200:
                    payload = response.json()
                    docs = payload.get("docs", [])
                    metadata = payload.get("metadata", {})
                    paging = metadata.get("paging", {})
                    result_size = metadata.get("result_size", {})

                    total_matches = result_size.get("match_count", len(docs))
                    last_page = paging.get("last", 1)
                    return docs, total_matches, last_page

                elif response.status_code == 429:
                    backoff = 2**attempt
                    logger.warning("Rate limited (429). Exponential backoff: %ds", backoff)
                    time.sleep(backoff)
                elif response.status_code == 403:
                    logger.error("403 Forbidden: WAF blocked connection.")
                    self.last_page_error = True
                    return [], 0, 1
                else:
                    logger.warning(
                        "Search request failed with status: %d (attempt %d/%d)",
                        response.status_code,
                        attempt,
                        max_retries,
                    )
                    time.sleep(1)
            except Exception as e:
                logger.error("Network fault during search: %s", e)
                time.sleep(1)

        self.last_page_error = True
        return [], 0, 1

    def fetch_all_search_pages(
        self,
        brand: Optional[str] = None,
        category: Optional[str] = None,
        model: Optional[str] = None,
        query: Optional[str] = None,
        locations: Optional[List[str]] = None,
        max_pages: Optional[int] = None,
    ) -> List[Dict[str, Any]]:
        """
        Fetch multiple pages of active listings synchronously up to max_pages.
        """
        target_max_pages = (
            max_pages if max_pages is not None else self.search_config.max_pages
        )
        all_docs: List[Dict[str, Any]] = []
        page = 1
        self.last_fetch_complete = True

        while page <= target_max_pages:
            logger.info("Fetching search results page %d of %d...", page, target_max_pages)
            docs, total_matches, last_page = self.fetch_search_page(
                brand=brand,
                category=category,
                model=model,
                query=query,
                locations=locations,
                page=page,
            )

            if self.last_page_error:
                self.last_fetch_complete = False
                break

            if not docs:
                break

            all_docs.extend(docs)

            if page >= last_page:
                break

            page += 1
            # Polite randomized pause between pages
            self.sleep_between_requests()

        logger.info("Completed search fetch. Retrieved %d total ads.", len(all_docs))
        return all_docs

    def sleep_between_requests(self) -> float:
        """Sleep a randomized polite interval between requests (no-op if base delay <= 0)."""
        min_delay = self.client_config.delay_between_requests
        if min_delay <= 0:
            return 0.0
        max_delay = max(min_delay, self.client_config.delay_between_requests_max)
        delay = random.uniform(min_delay, max_delay) if max_delay > min_delay else min_delay
        time.sleep(delay)
        return delay

    def fetch_ad_description(self, ad_id: str, url: Optional[str] = None) -> str:
        """
        Fetch ad detail page synchronously and extract description from SSR JSON payload or HTML.
        """
        target_url = url or f"https://www.blocket.se/recommerce/forsale/item/{ad_id}"

        try:
            response = self.session.get(
                target_url,
                headers=self.headers,
                timeout=self.client_config.detail_timeout,
            )
            if response.status_code == 404 and "recommerce" in target_url:
                # Fallback to legacy URL format if recommerce returns 404
                fallback_url = f"https://www.blocket.se/annons/{ad_id}"
                response = self.session.get(
                    fallback_url,
                    headers=self.headers,
                    timeout=self.client_config.detail_timeout,
                )

            if response.status_code != 200:
                logger.warning("Ad %s returned HTTP status %d at %s", ad_id, response.status_code, target_url)
                return ""

            # 1. Try parsing JSON directly (recommerce endpoint returns pure JSON with application/json headers)
            try:
                payload = response.json()
                if isinstance(payload, dict):
                    desc = payload.get("itemData", {}).get("description")
                    if desc:
                        return desc.strip()
            except Exception:
                pass

            # 2. Fallback to HTML extraction
            return self._extract_description_from_html(response.text)

        except Exception as e:
            logger.warning("Detail fetch error on ad %s: %s", ad_id, e)

        return ""

    @staticmethod
    def _extract_description_from_html(html_content: str) -> str:
        """
        Target description from HTML/SSR hydration tags, avoiding empty image gallery descriptions.
        """
        if not html_content:
            return ""

        # Target itemData or adViewTypeLabel description
        match = re.search(r'"adViewTypeLabel":"[^"]*","description":"(.*?)"', html_content, re.DOTALL)
        if not match:
            # Target escaped JSON string injected into Next.js/SSR hydration tags
            match = re.search(r'\\"description\\":\\"(.*?)\\"', html_content)
        if not match:
            # Secondary fallback: non-empty description
            match = re.search(r'"description":"([^"]+)"', html_content)

        if match:
            raw_desc = match.group(1)
            try:
                # Resolve escaped unicode (e.g. \u00e4) and special chars
                decoded_desc = raw_desc.encode("utf-8").decode("unicode_escape")
            except Exception:
                decoded_desc = raw_desc
            return html.unescape(decoded_desc).strip()

        return ""

    def close(self) -> None:
        """Close client session synchronously."""
        self.session.close()

    def __enter__(self) -> "BlocketIngestor":
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        self.close()
