# Blocket Sniper

Synchronous marketplace baseline tracker and AI-powered deal sniper for second-hand iPhones on [Blocket](https://www.blocket.se/).

## Key Capabilities

1. **Synchronous Execution**: Rewritten from asynchronous to synchronous Python (`requests` and `curl_cffi`) with zero event loop complexity, transparent logging, and reliable error containment.
2. **Functionality 1: Market Baseline & Data Gathering**:
   - Collects and records marketplace listings over weeks/months to establish a baseline of real market prices.
   - Automatically tracks **price changes** and logs historical pricing in SQLite.
   - Detects **sold or expired ads** by comparing today's active API fetch IDs against the database. Listings no longer active are marked as `sold_or_expired` along with their last known price.
   - Enforces configurable **TTL (Time-To-Live)** data retention (e.g. 60 days) to prevent the database from growing unbounded.
3. **Functionality 2: Two-Step Deal Finding**:
   - Continuously syncs active ads and updates database statistics on every cycle.
   - **Step 1 (Deterministic Filter)**: Filters out broken/defective devices, cracked screens, carrier/iCloud locks, accessories/boxes, and battery health below 80%.
   - **Step 2 (AI Verification with Gemini Flash Lite)**: Compares listing prices against historical median prices for the exact phone model (e.g. *iPhone 13 128GB*). Queries Gemini Flash Lite to evaluate if condition notes explain the discount or if it's a genuine bargain.
4. **Discord Webhook Notifications**:
   - Delivers rich JSON embed notifications with direct Markdown hyperlinks to the Blocket ad, asking price, historical median price, calculated discount percentage, and AI reasoning.
   - Wrapped in a strict `5.0s` timeout so network issues or Discord outages never stall execution.
   - Automatically queues unnotified verified deals and retries them on subsequent cycles if a delivery fails.

---

## Project Structure

```text
blocket-sniper/
├── blocket_sniper/
│   ├── __init__.py          # Module exports
│   ├── __main__.py          # Entrypoint for `python -m blocket_sniper`
│   ├── ai_evaluator.py      # Gemini Flash Lite deal evaluation
│   ├── client.py            # Synchronous Blocket scraper with browser TLS fingerprinting
│   ├── config.py            # Centralized settings (model maps, timeouts, exclusions, thresholds)
│   ├── discord_notifier.py  # Discord webhook alerts with strict timeout & error handling
│   ├── filters.py           # Step 1 deterministic keyword and battery health filter
│   ├── models.py            # Typed Listing data model & phone storage normalizer
│   ├── pipeline.py          # Synchronous orchestration pipeline
│   └── storage.py           # SQLite persistence, price history, sold detection, and stats
├── main.py                  # Main CLI entrypoint
├── script.py                # Legacy backwards-compatible entrypoint
├── tests/
│   └── test_sniper.py       # Comprehensive unit test suite
├── requirements.txt         # Project dependencies
└── README.md
```

---

## Configuration

Settings can be changed via CLI flags, environment variables, or directly in `blocket_sniper/config.py`.

### Environment Variables

| Variable | Description | Default |
| :--- | :--- | :--- |
| `DISCORD_WEBHOOK_URL` | Discord webhook URL for deal alerts | `""` |
| `GEMINI_API_KEY` | Google Gemini API key (for Gemini Flash Lite) | `""` |

> [!NOTE]
> If `GEMINI_API_KEY` is not set, the bot gracefully falls back to rule-based discount evaluation without crashing.
> If `DISCORD_WEBHOOK_URL` is not set, deal alerts are displayed in the console and queued in DB.

---

## Quick Start

### 1. Installation

```bash
pip install -r requirements.txt
```

### 2. Gathering Market Data (Functionality 1)

Run this once a day to collect active ads, track price adjustments, detect sold items, and build your price baseline:

```bash
# Gather data for iPhone 13
python main.py gather --model "iPhone 13"

# Gather data for iPhone 15 across 5 pages
python main.py gather --model "iPhone 15" --pages 5
```

### 3. Finding Deals (Functionality 2)

Run the deal finder to monitor active ads, filter defects, evaluate against the collected median with Gemini Flash Lite, and send Discord notifications:

```bash
# Single cycle for iPhone 15 with 15% discount threshold
python main.py find-deals --model "iPhone 15" --min-discount 15

# Continuous polling every 5 minutes (300 seconds)
python main.py find-deals --model "iPhone 15" --poll-interval 300 --no-once
```

### 4. Viewing Market Statistics

Inspect current median prices, active counts, and recorded price drops:

```bash
python main.py stats --model "iPhone 13"
```

### 5. Database Cleanup & Reset

```bash
# Prune ads older than 30 days
python main.py cleanup --ttl-days 30

# Reset the entire database
python main.py --reset-db
```

---

## Running Unit Tests

Run the full test suite verifying synchronous scraping, filters, database tracking, AI evaluation, and Discord notifications:

```bash
python -m unittest discover -s tests
```
