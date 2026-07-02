"""Curated historical universe snapshots. Manually maintained for V1."""
from __future__ import annotations


TOP_10_BY_MCAP_HISTORY: list[dict] = [
    {"date": "2022-01-01", "assets": ["BTC", "ETH", "BNB", "USDT", "SOL", "ADA", "USDC", "XRP", "LUNA", "DOT"]},
    {"date": "2022-04-01", "assets": ["BTC", "ETH", "BNB", "USDT", "USDC", "XRP", "LUNA", "SOL", "ADA", "AVAX"]},
    {"date": "2022-07-01", "assets": ["BTC", "ETH", "USDT", "USDC", "BNB", "XRP", "ADA", "SOL", "DOGE", "DOT"]},
    {"date": "2022-11-01", "assets": ["BTC", "ETH", "USDT", "USDC", "BNB", "XRP", "BUSD", "ADA", "DOGE", "MATIC"]},
    {"date": "2023-03-01", "assets": ["BTC", "ETH", "USDT", "USDC", "BNB", "XRP", "ADA", "MATIC", "DOGE", "SOL"]},
    {"date": "2024-01-01", "assets": ["BTC", "ETH", "USDT", "BNB", "SOL", "XRP", "USDC", "ADA", "AVAX", "DOGE"]},
    {"date": "2024-07-01", "assets": ["BTC", "ETH", "USDT", "BNB", "SOL", "USDC", "XRP", "DOGE", "ADA", "AVAX"]},
    {"date": "2025-01-01", "assets": ["BTC", "ETH", "USDT", "XRP", "BNB", "SOL", "USDC", "DOGE", "ADA", "TRX"]},
    {"date": "2026-01-01", "assets": ["BTC", "ETH", "USDT", "BNB", "SOL", "XRP", "USDC", "TRX", "DOGE", "ADA"]},
]


TOP_25_PERPS_HISTORY: list[dict] = [
    {"date": "2024-01-01", "assets": ["BTC", "ETH", "SOL", "BNB", "XRP", "DOGE", "ADA", "AVAX", "LINK", "MATIC",
                                       "DOT", "UNI", "LTC", "BCH", "ATOM", "TON", "TRX", "FIL", "APT", "ARB",
                                       "OP", "NEAR", "INJ", "SUI", "SEI"]},
]


KNOWN_UNIVERSES: dict[str, list[dict]] = {
    "top_10_by_mcap": TOP_10_BY_MCAP_HISTORY,
    "top_25_perps": TOP_25_PERPS_HISTORY,
}
