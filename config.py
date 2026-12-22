"""Merkezi yapilandirma dosyasi."""

from dataclasses import dataclass, field
from pathlib import Path
from typing import List

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
LOGS_DIR = BASE_DIR / "logs"
DB_PATH = BASE_DIR / "paper_trading.db"
TRADES_CSV_PATH = LOGS_DIR / "paper_trades.csv"
EQUITY_CSV_PATH = LOGS_DIR / "equity_curve.csv"

QUOTE_CURRENCY = "TRY"

# 1x Long+Short (Binance Futures USDT-M mantigiyla temiz kuresel fiyatlar, altin PAXG dahil)
DEFAULT_SYMBOLS: List[str] = [
    "BTC/USDT",
    "ETH/USDT",
    "SOL/USDT",
    "BNB/USDT",
    "XRP/USDT",
    "LINK/USDT",
    "DOGE/USDT",
    "TRX/USDT",
    "LTC/USDT",
    "PAXG/USDT",
]

DEFAULT_TIMEFRAMES: List[str] = ["15m", "1h", "4h"]


@dataclass
class ExchangeSimConfig:
    """Gercekci borsa maliyet ve emir simulasyon parametreleri (izole kaldiracli)."""
    initial_capital: float = 1000.0         # Baslangic sanal kasa (TRY)
    min_notional: float = 100.0             # Minimum teminat tutari (TRY)
    leverage: float = 5.0                   # Izole kaldirac (5x agresif sanal test)
    fee_rate: float = 0.0005                # Binance Futures taker %0.05 (tek yon)
    slippage_rate: float = 0.0005           # %0.05 tahmini kayma (tek yon)
    funding_rate_8h: float = 0.0001         # %0.01 / 8 saat tahmini fonlama maliyeti


@dataclass
class RiskConfig:
    """Agresif sanal test risk ayarlari (5x izole kaldirac)."""
    risk_per_trade_pct: float = 0.08        # Islem basi maksimum kasa riski (%8.0)
    max_position_pct: float = 0.95          # Tek isleme ayrilabilecek maksimum teminat orani
    max_open_positions: int = 4             # Ayni anda max acik pozisyon
    daily_max_loss_pct: float = 0.25        # Gunluk %25 kayipta yeni islem durdurulur
    max_drawdown_pause_pct: float = 0.75    # Zirveden %75 dususte koruma
    cooldown_candles_after_loss: int = 1    # Stop-loss sonrasi beklenecek mum sayisi


@dataclass
class PaperBotConfig:
    """Canli sanal (paper trading) bot ayarlari."""
    strategy_name: str = "supertrend_ls"
    symbols: List[str] = field(default_factory=lambda: list(DEFAULT_SYMBOLS))
    timeframe: str = "4h"
    poll_interval_seconds: int = 60
    exchange: ExchangeSimConfig = field(default_factory=ExchangeSimConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
