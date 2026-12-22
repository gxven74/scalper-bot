"""Hafif, VPS/Bulut uyumlu 1x Long + Short Sanal Borsa (Paper Trading) Botu.

Ozellikler:
- Hem yukseliste (LONG) hem dususte (SHORT) 1x kaldiracsiz (likidasyon riski sifir) islem acar.
- Sadece kapanmis mumlardan sinyal uretir (repaint / sahte sinyal yok).
- Acik pozisyonlar icin anlik fiyatla Stop-Loss / Take-Profit ve iz suren stop takibi yapar.
- Komisyon (%0.05/yon), kayma (%0.05/yon) ve 8 saatlik fonlama maliyeti (%0.01/8s) gercekci dusulur.
- Risk bazli pozisyon boyutlandirma (%1.5/islem), gunluk zarar kesici (%4) ve max DD korumasina sahiptir.
- Tum durum SQLite + CSV olarak saklanir; yeniden baslatmada sifir veri kaybi.
"""

import argparse
import logging
import signal
import sys
import time
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Dict

import numpy as np

from config import (
    DB_PATH,
    DEFAULT_SYMBOLS,
    EQUITY_CSV_PATH,
    ExchangeSimConfig,
    LOGS_DIR,
    PaperBotConfig,
    QUOTE_CURRENCY,
    RiskConfig,
    TRADES_CSV_PATH,
)
from data_loader import create_exchange, fetch_latest_closed_ohlcv
from indicators import add_all_indicators
from storage import PaperStorage
from strategies import STRATEGIES

_STOP_REQUESTED = False


def _handle_signal(signum, frame):
    global _STOP_REQUESTED
    _STOP_REQUESTED = True


def setup_logger(log_file: Path) -> logging.Logger:
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("paper_trader")
    logger.setLevel(logging.INFO)
    logger.handlers.clear()

    fmt = logging.Formatter("%(asctime)s | %(levelname)-7s | %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    stream_h = logging.StreamHandler(sys.stdout)
    stream_h.setFormatter(fmt)
    file_h = RotatingFileHandler(log_file, maxBytes=2_000_000, backupCount=5, encoding="utf-8")
    file_h.setFormatter(fmt)

    logger.addHandler(stream_h)
    logger.addHandler(file_h)
    return logger


def calc_liquidation_price(pos: Dict) -> float | None:
    """Izole kaldiracli pozisyon icin yaklasik likidasyon fiyati (%90 teminat kaybi)."""
    lev = float(pos.get("leverage", 1.0))
    if lev <= 1.0:
        return None
    entry = pos["entry_price"]
    if pos.get("side", "LONG") == "SHORT":
        return entry * (1.0 + 0.90 / lev)
    return entry * (1.0 - 0.90 / lev)


def calc_position_value(pos: Dict, current_price: float, funding_rate_8h: float) -> tuple[float, float, float]:
    """(pos_value, gross_pnl, funding_cost) dondurur (izole teminat * kaldirac)."""
    margin = pos["notional_usdt"]
    lev = float(pos.get("leverage", 1.0))
    effective_notional = margin * lev
    entry = pos["entry_price"]
    side = pos.get("side", "LONG")

    if side == "SHORT":
        gross_pnl = effective_notional * ((entry - current_price) / entry) if entry > 0 else 0.0
    else:
        gross_pnl = effective_notional * ((current_price - entry) / entry) if entry > 0 else 0.0

    try:
        entry_dt = datetime.fromisoformat(pos["entry_time"])
        hours_held = max(0.0, (datetime.now(timezone.utc) - entry_dt).total_seconds() / 3600.0)
        funding_periods = int(hours_held // 8)
    except Exception:
        funding_periods = 0

    funding_cost = effective_notional * funding_rate_8h * funding_periods
    pos_value = max(0.0, margin + gross_pnl - pos["entry_fee_usdt"] - funding_cost)
    return pos_value, gross_pnl, funding_cost


class PaperTradingBot:
    def __init__(self, cfg: PaperBotConfig, storage: PaperStorage, logger: logging.Logger):
        self.cfg = cfg
        self.storage = storage
        self.logger = logger
        self.exchange = create_exchange()
        self.strategy_fn = STRATEGIES[cfg.strategy_name]

    def _close_position(
        self,
        pos: Dict,
        raw_exit_price: float,
        exit_reason: str,
        account: Dict,
        liquidated: bool = False,
    ) -> float:
        ex_cfg = self.cfg.exchange
        side = pos.get("side", "LONG")
        lev = float(pos.get("leverage", 1.0))
        fill_exit = (
            raw_exit_price * (1.0 - ex_cfg.slippage_rate)
            if side == "LONG"
            else raw_exit_price * (1.0 + ex_cfg.slippage_rate)
        )

        margin = pos["notional_usdt"]
        effective_notional = margin * lev

        if liquidated:
            total_fees = pos["entry_fee_usdt"]
            net_pnl = -margin
            returned_cash = 0.0
        else:
            _, gross_pnl, funding_cost = calc_position_value(pos, fill_exit, ex_cfg.funding_rate_8h)
            exit_fee = effective_notional * (fill_exit / pos["entry_price"]) * ex_cfg.fee_rate
            total_fees = pos["entry_fee_usdt"] + exit_fee + funding_cost
            net_pnl = max(-margin, gross_pnl - total_fees)
            returned_cash = max(0.0, margin + net_pnl)

        new_cash = account["cash_usdt"] + returned_cash
        pnl_pct = (net_pnl / margin) * 100.0 if margin > 0 else 0.0

        now_iso = datetime.now(timezone.utc).isoformat()
        self.storage.record_closed_trade(
            {
                "symbol": pos["symbol"],
                "side": side,
                "leverage": lev,
                "strategy": pos["strategy"],
                "timeframe": pos["timeframe"],
                "entry_time": pos["entry_time"],
                "exit_time": now_iso,
                "entry_price": pos["entry_price"],
                "exit_price": fill_exit,
                "qty": pos["qty"],
                "notional_usdt": margin,
                "pnl_usdt": round(net_pnl, 6),
                "pnl_pct": round(pnl_pct, 4),
                "fees_usdt": round(total_fees, 6),
                "exit_reason": exit_reason,
                "cash_after": round(new_cash, 6),
            }
        )
        self.storage.delete_open_position(pos["symbol"])

        if net_pnl < 0:
            st = self.storage.get_symbol_state(pos["symbol"])
            self.storage.set_symbol_state(
                pos["symbol"],
                st["last_candle_ts_ms"],
                self.cfg.risk.cooldown_candles_after_loss,
            )

        account["cash_usdt"] = new_cash
        tag = "LIKIDASYON" if liquidated else ("KAR" if net_pnl >= 0 else "ZARAR")
        self.logger.info(
            "[CIKIS-%s %gx %s] %s | Neden: %s | Giris: %.4f -> Cikis: %.4f | PnL: %+.2f %s (%+.2f%%) | Maliyet: %.2f %s | Nakit: %.2f %s",
            side,
            lev,
            tag,
            pos["symbol"],
            exit_reason,
            pos["entry_price"],
            fill_exit,
            net_pnl,
            QUOTE_CURRENCY,
            pnl_pct,
            total_fees,
            QUOTE_CURRENCY,
            new_cash,
            QUOTE_CURRENCY,
        )
        return new_cash

    def _open_position(
        self,
        symbol: str,
        side: str,
        raw_entry_price: float,
        sig,
        total_equity: float,
        account: Dict,
    ) -> bool:
        ex_cfg = self.cfg.exchange
        risk_cfg = self.cfg.risk
        lev = max(1.0, float(ex_cfg.leverage))

        fill_entry = (
            raw_entry_price * (1.0 + ex_cfg.slippage_rate)
            if side == "LONG"
            else raw_entry_price * (1.0 - ex_cfg.slippage_rate)
        )
        sl = sig.stop_loss
        if side == "LONG" and (sl is None or sl >= fill_entry):
            sl = fill_entry * 0.985
        elif side == "SHORT" and (sl is None or sl <= fill_entry):
            sl = fill_entry * 1.015

        per_slot_margin_cap = total_equity * min(risk_cfg.max_position_pct, 1.0 / max(1, risk_cfg.max_open_positions))
        risk_per_unit_pct = abs(fill_entry - sl) / fill_entry
        if risk_per_unit_pct > 0:
            risk_amt = total_equity * risk_cfg.risk_per_trade_pct
            target_effective_notional = risk_amt / risk_per_unit_pct
            target_margin = target_effective_notional / lev
            margin = min(account["cash_usdt"], per_slot_margin_cap, target_margin)
        else:
            margin = min(account["cash_usdt"], per_slot_margin_cap)

        if margin < ex_cfg.min_notional:
            self.logger.info(
                "[ATLANDI] %s (%s) icin yeterli nakit yok (teminat: %.2f %s < %.0f %s)",
                symbol,
                side,
                margin,
                QUOTE_CURRENCY,
                ex_cfg.min_notional,
                QUOTE_CURRENCY,
            )
            return False

        effective_notional = margin * lev
        entry_fee = effective_notional * ex_cfg.fee_rate
        qty = effective_notional / fill_entry
        account["cash_usdt"] -= margin

        now_iso = datetime.now(timezone.utc).isoformat()
        pos = {
            "symbol": symbol,
            "side": side,
            "leverage": lev,
            "strategy": self.cfg.strategy_name,
            "timeframe": self.cfg.timeframe,
            "entry_time": now_iso,
            "entry_price": fill_entry,
            "qty": qty,
            "notional_usdt": margin,
            "entry_fee_usdt": entry_fee,
            "stop_loss": sl,
            "take_profit": sig.take_profit,
            "trailing_atr_mult": sig.trailing_atr_mult,
            "highest_price": fill_entry,
            "entry_reason": sig.reason,
        }
        self.storage.save_open_position(pos)
        liq_p = calc_liquidation_price(pos)
        self.logger.info(
            "[ACILDI-%s %gx] %s | Fiyat: %.4f | Teminat: %.2f %s (Hacim: %.2f %s) | SL: %.4f | Liq: %s | Neden: %s",
            side,
            lev,
            symbol,
            fill_entry,
            margin,
            QUOTE_CURRENCY,
            effective_notional,
            QUOTE_CURRENCY,
            sl,
            f"{liq_p:.4f}" if liq_p else "-",
            sig.reason,
        )
        return True

    def run_cycle(self) -> None:
        account = self.storage.ensure_account(self.cfg.exchange.initial_capital)
        positions = self.storage.get_open_positions()
        today_utc = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        live_prices: Dict[str, float] = {}
        closed_frames = {}

        # 1) Tum pariteler icin son kapanmis mumlar ve anlik fiyatlari cek
        for sym in self.cfg.symbols:
            try:
                closed_df, live_price = fetch_latest_closed_ohlcv(
                    sym, timeframe=self.cfg.timeframe, limit=260, exchange=self.exchange
                )
                live_prices[sym] = live_price
                closed_frames[sym] = closed_df
            except Exception as e:
                self.logger.warning("[VERI HATASI] %s verisi alinamadi: %s", sym, e)

        if not live_prices:
            self.logger.warning("Hicbir pariteden veri alinamadi, sonraki dongu bekleniyor.")
            return

        open_val_now = sum(
            calc_position_value(pos, live_prices.get(sym, pos["entry_price"]), self.cfg.exchange.funding_rate_8h)[0]
            for sym, pos in positions.items()
        )
        total_equity = account["cash_usdt"] + open_val_now

        if account["day_utc"] != today_utc:
            account["day_utc"] = today_utc
            account["day_start_equity"] = total_equity
            account["daily_halted"] = 0
            self.logger.info("[YENI GUN UTC] %s | Gun basi kasa: %.2f %s", today_utc, total_equity, QUOTE_CURRENCY)

        # 2) Acik pozisyonlar icin ANLIK Likidasyon / SL / TP kontrolu (LONG ve SHORT yonune gore)
        for sym in list(positions.keys()):
            if sym not in live_prices:
                continue
            pos = positions[sym]
            price = live_prices[sym]
            side = pos.get("side", "LONG")
            sl = pos["stop_loss"]
            tp = pos["take_profit"]
            liq_p = calc_liquidation_price(pos)

            if side == "LONG":
                if liq_p is not None and price <= liq_p:
                    self._close_position(pos, price, "LIKIDASYON (Izole)", account, liquidated=True)
                    del positions[sym]
                elif sl is not None and price <= sl:
                    self._close_position(pos, price, "Stop-Loss (Anlik)", account)
                    del positions[sym]
                elif tp is not None and price >= tp:
                    self._close_position(pos, price, "Take-Profit (Anlik)", account)
                    del positions[sym]
            else:
                if liq_p is not None and price >= liq_p:
                    self._close_position(pos, price, "LIKIDASYON (Izole)", account, liquidated=True)
                    del positions[sym]
                elif sl is not None and price >= sl:
                    self._close_position(pos, price, "Stop-Loss (Anlik)", account)
                    del positions[sym]
                elif tp is not None and price <= tp:
                    self._close_position(pos, price, "Take-Profit (Anlik)", account)
                    del positions[sym]

        # 3) Kapanmis yeni mum varsa indikator/sinyal ve trailing stop degerlendir
        for sym in self.cfg.symbols:
            if sym not in closed_frames:
                continue
            df_closed = closed_frames[sym]
            if len(df_closed) < 210:
                self.logger.warning("[YETERSIZ VERI] %s icin %d mum var (en az 210 gerekli)", sym, len(df_closed))
                continue

            last_closed_ts_ms = int(df_closed["timestamp_ms"].iloc[-1])
            sym_state = self.storage.get_symbol_state(sym)
            is_new_candle = last_closed_ts_ms > sym_state["last_candle_ts_ms"]
            cooldown = sym_state["cooldown_candles"]

            if not is_new_candle:
                continue

            if sym_state["last_candle_ts_ms"] == 0:
                self.storage.set_symbol_state(sym, last_closed_ts_ms, 0)
                self.logger.info(
                    "[SENKRON] %s | Son kapanmis %s mumu kaydedildi (%s) | Anlik: %.4f",
                    sym,
                    self.cfg.timeframe,
                    df_closed["timestamp"].iloc[-1].strftime("%Y-%m-%d %H:%M UTC"),
                    live_prices[sym],
                )
                continue

            df_ind = add_all_indicators(df_closed)
            # Arada GitHub cron gecikmesi olduysa kapanan TUM yeni mumlari sirayla tara (sinyal kacirma!)
            new_indices = df_ind.index[df_ind["timestamp_ms"] > sym_state["last_candle_ts_ms"]].tolist()
            latest_st_dir = int(df_ind.iloc[-1]["st_dir"])

            for idx in new_indices:
                if idx < 1:
                    continue
                row = df_ind.iloc[idx]
                prev = df_ind.iloc[idx - 1]
                in_pos = sym in positions
                cur_side = positions[sym].get("side", "LONG") if in_pos else None

                # Acik pozisyon varsa trailing stop guncelle
                if in_pos:
                    pos = positions[sym]
                    mult = pos["trailing_atr_mult"]
                    atr_val = float(row["atr_14"])
                    if cur_side == "LONG":
                        if float(row["high"]) > pos["highest_price"]:
                            pos["highest_price"] = float(row["high"])
                        if mult is not None and not np.isnan(atr_val):
                            new_sl = pos["highest_price"] - mult * atr_val
                            if pos["stop_loss"] is None or new_sl > pos["stop_loss"]:
                                pos["stop_loss"] = new_sl
                                self.logger.info("[TRAILING SL LONG] %s yeni stop: %.4f", sym, new_sl)
                    else:
                        if float(row["low"]) < pos["highest_price"]:
                            pos["highest_price"] = float(row["low"])
                        if mult is not None and not np.isnan(atr_val):
                            new_sl = pos["highest_price"] + mult * atr_val
                            if pos["stop_loss"] is None or new_sl < pos["stop_loss"]:
                                pos["stop_loss"] = new_sl
                                self.logger.info("[TRAILING SL SHORT] %s yeni stop: %.4f", sym, new_sl)
                    self.storage.save_open_position(pos)

                strat_arg = cur_side if self.cfg.strategy_name.endswith("_ls") else in_pos
                sig = self.strategy_fn(row, prev, strat_arg)

                if in_pos and sig.action in ("SELL", "EXIT"):
                    self._close_position(positions[sym], live_prices[sym], sig.reason or "Signal Exit", account)
                    del positions[sym]
                elif (not in_pos) and sig.action in ("BUY", "LONG", "SHORT"):
                    entry_side = "SHORT" if sig.action == "SHORT" else "LONG"
                    # Gecikmeli yakalanan sinyal anlik fiyatta hala gecerli mi kontrol et
                    still_valid = True
                    if self.cfg.strategy_name in ("supertrend_ls", "supertrend_ema"):
                        if entry_side == "LONG" and latest_st_dir != 1:
                            still_valid = False
                        elif entry_side == "SHORT" and latest_st_dir != -1:
                            still_valid = False
                    if entry_side == "LONG" and sig.stop_loss is not None and live_prices[sym] <= sig.stop_loss:
                        still_valid = False
                    if entry_side == "SHORT" and sig.stop_loss is not None and live_prices[sym] >= sig.stop_loss:
                        still_valid = False

                    if not still_valid:
                        continue

                    blocked_reasons = []
                    if account["daily_halted"]:
                        blocked_reasons.append("gunluk zarar limiti")
                    if account["dd_halted"]:
                        blocked_reasons.append("max drawdown korumasi")
                    if cooldown > 0:
                        blocked_reasons.append(f"cooldown ({cooldown} mum)")
                    if len(positions) >= self.cfg.risk.max_open_positions:
                        blocked_reasons.append(f"max acik pozisyon ({self.cfg.risk.max_open_positions})")

                    if blocked_reasons:
                        self.logger.info(
                            "[SINYAL ENGELLENDI] %s %s (%s) -> Neden: %s",
                            sym,
                            entry_side,
                            sig.reason,
                            ", ".join(blocked_reasons),
                        )
                    else:
                        open_val_cur = sum(
                            calc_position_value(p, live_prices.get(s, p["entry_price"]), self.cfg.exchange.funding_rate_8h)[0]
                            for s, p in positions.items()
                        )
                        eq_cur = account["cash_usdt"] + open_val_cur
                        if self._open_position(sym, entry_side, live_prices[sym], sig, eq_cur, account):
                            positions = self.storage.get_open_positions()

                if cooldown > 0 and sym not in positions:
                    cooldown -= 1

            self.storage.set_symbol_state(sym, last_closed_ts_ms, cooldown)

        # 4) Kasa, Peak Equity ve Kill-Switch guncelleme
        positions_val = sum(
            calc_position_value(pos, live_prices.get(sym, pos["entry_price"]), self.cfg.exchange.funding_rate_8h)[0]
            for sym, pos in positions.items()
        )
        total_equity = account["cash_usdt"] + positions_val
        peak_equity = max(account["peak_equity"], total_equity)

        daily_loss_pct = (
            (account["day_start_equity"] - total_equity) / account["day_start_equity"]
            if account["day_start_equity"] > 0
            else 0.0
        )
        dd_pct = (peak_equity - total_equity) / peak_equity if peak_equity > 0 else 0.0

        daily_halted = bool(account["daily_halted"]) or (daily_loss_pct >= self.cfg.risk.daily_max_loss_pct)
        dd_halted = bool(account["dd_halted"]) or (dd_pct >= self.cfg.risk.max_drawdown_pause_pct)

        if daily_halted and not account["daily_halted"]:
            self.logger.warning(
                "[KILL-SWITCH] Gunluk kayip %%%.2f esigini asti! Yeni islemler gun sonuna kadar durduruldu.",
                daily_loss_pct * 100.0,
            )
        if dd_halted and not account["dd_halted"]:
            self.logger.warning(
                "[MAX DD KORUMASI] Zirveden dusus %%%.2f! Bot yeni islemleri durdurdu.",
                dd_pct * 100.0,
            )

        self.storage.update_account(
            cash_usdt=account["cash_usdt"],
            peak_equity=peak_equity,
            day_utc=account["day_utc"],
            day_start_equity=account["day_start_equity"],
            daily_halted=daily_halted,
            dd_halted=dd_halted,
        )
        self.storage.record_equity_snapshot(account["cash_usdt"], positions_val, len(positions))

        net_pnl_pct = ((total_equity - account["initial_capital"]) / account["initial_capital"]) * 100.0
        self.logger.info(
            "[DURUM] Kasa: %.2f %s (%+.2f%%) | Nakit: %.2f %s | Acik Poz: %d (%.2f %s) | DD: %.2f%%",
            total_equity,
            QUOTE_CURRENCY,
            net_pnl_pct,
            account["cash_usdt"],
            QUOTE_CURRENCY,
            len(positions),
            positions_val,
            QUOTE_CURRENCY,
            dd_pct * 100.0,
        )

    def run_forever(self) -> None:
        self.logger.info("=" * 80)
        self.logger.info(
            "1x LONG+SHORT SANAL BORSA BOTU BASLATILDI | Strateji: %s | TF: %s",
            self.cfg.strategy_name,
            self.cfg.timeframe,
        )
        self.logger.info(
            "Pariteler: %s | Kontrol: %dsn | Risk/Islem: %%%.1f | Gunluk Max Zarar: %%%.1f",
            ", ".join(self.cfg.symbols),
            self.cfg.poll_interval_seconds,
            self.cfg.risk.risk_per_trade_pct * 100.0,
            self.cfg.risk.daily_max_loss_pct * 100.0,
        )
        self.logger.info("=" * 80)

        while not _STOP_REQUESTED:
            try:
                self.run_cycle()
            except Exception as e:
                self.logger.exception("Dongu sirasinda beklenmeyen hata: %s", e)

            for _ in range(self.cfg.poll_interval_seconds):
                if _STOP_REQUESTED:
                    break
                time.sleep(1)

        self.logger.info("Bot guvenli sekilde durduruldu. Tum veriler SQLite veritabaninda korundu.")


def main():
    parser = argparse.ArgumentParser(description="1x Long+Short Canli Sanal Borsa Botu")
    parser.add_argument("--strategy", choices=list(STRATEGIES.keys()), default="supertrend_ls")
    parser.add_argument("--timeframe", choices=["15m", "1h", "4h"], default="4h")
    parser.add_argument("--symbols", nargs="+", default=DEFAULT_SYMBOLS)
    parser.add_argument("--capital", type=float, default=1000.0, help=f"Baslangic sanal kasa ({QUOTE_CURRENCY})")
    parser.add_argument("--leverage", type=float, default=5.0, help="Izole kaldirac carpani (orn. 1, 3, 5)")
    parser.add_argument("--interval", type=int, default=60, help="Kontrol araligi (saniye)")
    parser.add_argument("--db", type=str, default=str(DB_PATH), help="SQLite veritabani yolu")
    parser.add_argument("--once", action="store_true", help="Tek kontrol dongusu calistir ve cik")
    parser.add_argument("--reset", action="store_true", help="Sanal kasayi ve gecmisi sifirla")
    args = parser.parse_args()

    signal.signal(signal.SIGINT, _handle_signal)
    signal.signal(signal.SIGTERM, _handle_signal)

    logger = setup_logger(LOGS_DIR / "bot.log")
    storage = PaperStorage(db_path=Path(args.db), trades_csv=TRADES_CSV_PATH, equity_csv=EQUITY_CSV_PATH)

    if args.reset:
        storage.reset_account(args.capital)
        logger.info("Sanal hesap %.2f %s ile sifirlandi.", args.capital, QUOTE_CURRENCY)

    cfg = PaperBotConfig(
        strategy_name=args.strategy,
        symbols=args.symbols,
        timeframe=args.timeframe,
        poll_interval_seconds=args.interval,
        exchange=ExchangeSimConfig(initial_capital=args.capital, leverage=args.leverage),
        risk=RiskConfig(),
    )

    bot = PaperTradingBot(cfg=cfg, storage=storage, logger=logger)
    if args.once:
        bot.run_cycle()
    else:
        bot.run_forever()


if __name__ == "__main__":
    main()
