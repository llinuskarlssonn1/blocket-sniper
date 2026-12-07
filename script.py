"""
Legacy entrypoint and backwards-compatibility shim for Blocket Sniper.
Imports core components from the modularized blocket_sniper package.
"""

from blocket_sniper.ai_evaluator import GeminiEvaluator
from blocket_sniper.client import BlocketIngestor
from blocket_sniper.config import Config, DEFAULT_CONFIG
from blocket_sniper.discord_notifier import DiscordNotifier
from blocket_sniper.filters import DeterministicFilter
from blocket_sniper.models import Listing
from blocket_sniper.pipeline import SniperPipeline
from blocket_sniper.storage import StorageManager
from main import main

__all__ = [
    "BlocketIngestor",
    "Config",
    "DEFAULT_CONFIG",
    "DiscordNotifier",
    "DeterministicFilter",
    "GeminiEvaluator",
    "Listing",
    "SniperPipeline",
    "StorageManager",
    "main",
]

if __name__ == "__main__":
    main()
