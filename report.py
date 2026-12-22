"""Terminal ve Markdown (STATUS.md) uzerinden 1x Long+Short Sanal Borsa durum ve piyasa radari raporu."""

import argparse
from pathlib import Path
from typing import Optional

import numpy as np
from tabulate import tabulate

from config import DB_PATH, DEFAULT_SYMBOLS, ExchangeSimConfig, QUOTE_CURRENCY
from data_loader import create_exchange, fetch_latest_closed_ohlcv, fetch_live_price
from indicators import add_all_indicators
from paper_trader import calc_liquidation_price, calc_position_value
from storage import PaperStorage


def _fmt_price(p: float) -> str:
    if p >= 100:
        return f"{p:,.2f}"
    if p >= 1:
        return f"{p:,.4f}"
    return f"{p:,.5f}"


def _build_market_radar(session, symbols, timeframe: str, positions: dict, funding_rate_8h: float):
    rows = []
    live_prices = {}
    bars_24h = {"15m": 96, "1h": 24, "4h": 6}.get(timeframe, 6)
    tf_col = "4s Degisim" if timeframe == "4h" else ("1s Degisim" if timeframe == "1h" else f"{timeframe} Degisim")

    for sym in symbols:
        try:
            df, live_price = fetch_latest_closed_ohlcv(sym, timeframe=timeframe, limit=250, exchange=session)
            live_prices[sym] = live_price
            ind = add_all_indicators(df)
            row = ind.iloc[-1]
            prev_close = float(df["close"].iloc[-1])
            chg_tf = ((live_price - prev_close) / prev_close) * 100.0 if prev_close > 0 else 0.0

            p24 = float(df["close"].iloc[-(bars_24h + 1)]) if len(df) > bars_24h else prev_close
            chg_24h = ((live_price - p24) / p24) * 100.0 if p24 > 0 else 0.0

            ema200 = float(row["ema_200"]) if not np.isnan(row["ema_200"]) else None
            st_dir = int(row["st_dir"])
            adx_v = float(row["adx_14"]) if not np.isnan(row["adx_14"]) else 0.0
            rsi_v = float(row["rsi_14"]) if not np.isnan(row["rsi_14"]) else 0.0

            yon = "▲" if chg_24h >= 0 else "▼"
            above = bool(ema200 and live_price > ema200)
            ema_txt = "Ustunde (Long)" if above else "Altinda (Short)"
            st_txt = "Yukselis" if st_dir == 1 else "Dusus"

            if sym in positions:
                p = positions[sym]
                pos_val, _, _ = calc_position_value(p, live_price, funding_rate_8h)
                pnl_pct = ((pos_val - p["notional_usdt"]) / p["notional_usdt"]) * 100.0 if p["notional_usdt"] > 0 else 0.0
                durum = f"{p.get('side', 'LONG')} ACIK ({pnl_pct:+.2f}%)"
            elif above and st_dir == -1:
                durum = "LONG Sinyaline Yakin (ST bekleniyor)"
            elif (not above) and st_dir == 1:
                durum = "SHORT Sinyaline Yakin (ST bekleniyor)"
            elif above and st_dir == 1:
                durum = "Long Trendi (Aktif)"
            else:
                durum = "Short Trendi (Aktif)"

            rows.append(
                {
                    "Parite": sym,
                    "Anlik ($)": _fmt_price(live_price),
                    tf_col: f"{chg_tf:+.2f}%",
                    "24s Degisim": f"{yon} {chg_24h:+.2f}%",
                    "RSI": f"{rsi_v:.1f}",
                    "ADX": f"{adx_v:.1f}",
                    "EMA200": ema_txt,
                    "SuperTrend": st_txt,
                    "Durum": durum,
                }
            )
        except Exception:
            continue
    return rows, live_prices


def build_report(
    db_path: Path,
    fetch_live: bool = True,
    limit: int = 15,
    markdown_out: Optional[Path] = None,
    timeframe: str = "4h",
) -> str:
    storage = PaperStorage(db_path=db_path)
    account = storage.get_account()
    if not account:
        msg = "Henuz kayitli sanal hesap yok. Once 'py paper_trader.py' ile botu baslatin."
        print(msg)
        return msg

    ex_cfg = ExchangeSimConfig()
    positions = storage.get_open_positions()
    trades = storage.get_closed_trades(limit=500)

    live_prices = {}
    radar_rows = []
    usdt_try_rate: Optional[float] = None
    sess = create_exchange() if fetch_live else None

    if fetch_live and sess is not None:
        try:
            usdt_try_rate = fetch_live_price("USDT/TRY", session=sess)
        except Exception:
            usdt_try_rate = None
        radar_rows, live_prices = _build_market_radar(
            sess, DEFAULT_SYMBOLS, timeframe, positions, ex_cfg.funding_rate_8h
        )
        for sym in positions:
            if sym not in live_prices:
                try:
                    live_prices[sym] = fetch_live_price(sym, session=sess)
                except Exception:
                    live_prices[sym] = positions[sym]["entry_price"]

    positions_val = sum(
        calc_position_value(p, live_prices.get(sym, p["entry_price"]), ex_cfg.funding_rate_8h)[0]
        for sym, p in positions.items()
    )
    total_equity = account["cash_usdt"] + positions_val
    init_cap = account["initial_capital"]
    net_pnl = total_equity - init_cap
    net_pnl_pct = (net_pnl / init_cap) * 100.0 if init_cap > 0 else 0.0
    dd_pct = (
        ((account["peak_equity"] - total_equity) / account["peak_equity"]) * 100.0
        if account["peak_equity"] > 0
        else 0.0
    )
    updated_str = account["updated_at"][:19].replace("T", " ") + " UTC"

    usdt_note = ""
    if usdt_try_rate and usdt_try_rate > 0:
        usdt_eq = total_equity / usdt_try_rate
        usdt_note = f" (~{usdt_eq:.2f} USDT, kur: {usdt_try_rate:.2f})"

    summary_rows = [
        ["Mod / Strateji", f"{ex_cfg.leverage:g}x Izole LONG + SHORT (Agresif Sanal Mod | 4h supertrend_ls)"],
        ["Baslangic Kasa", f"{init_cap:,.2f} {QUOTE_CURRENCY}"],
        ["Guncel Toplam Kasa", f"{total_equity:,.2f} {QUOTE_CURRENCY} ({net_pnl:+,.2f} {QUOTE_CURRENCY} / {net_pnl_pct:+.2f}%){usdt_note}"],
        ["Serbest Nakit", f"{account['cash_usdt']:,.2f} {QUOTE_CURRENCY}"],
        ["Acik Pozisyon Degeri", f"{positions_val:,.2f} {QUOTE_CURRENCY} ({len(positions)} pozisyon)"],
        ["Zirve Kasa / Anlik DD", f"{account['peak_equity']:,.2f} {QUOTE_CURRENCY} / %{dd_pct:.2f}"],
        ["Gunluk Kill-Switch", "AKTIF (Durduruldu)" if account["daily_halted"] else "Normal"],
        ["Max DD Korumasi", "AKTIF (Durduruldu)" if account["dd_halted"] else "Normal"],
        ["Son Guncelleme", updated_str],
    ]

    pos_rows = []
    for sym, p in positions.items():
        cur = live_prices.get(sym, p["entry_price"])
        pos_val, _, _ = calc_position_value(p, cur, ex_cfg.funding_rate_8h)
        unr_val = pos_val - p["notional_usdt"]
        unr_pct = (unr_val / p["notional_usdt"]) * 100.0 if p["notional_usdt"] > 0 else 0.0
        lev = float(p.get("leverage", 1.0))
        liq_p = calc_liquidation_price(p)
        pos_rows.append(
            {
                "Parite": sym,
                "Yon": f"{p.get('side', 'LONG')} {lev:g}x",
                "Giris ($)": _fmt_price(p["entry_price"]),
                "Anlik ($)": _fmt_price(cur),
                f"Teminat ({QUOTE_CURRENCY})": f"{p['notional_usdt']:,.2f}",
                "Anlik PnL": f"{unr_val:+.2f} {QUOTE_CURRENCY} ({unr_pct:+.2f}%)",
                "Stop-Loss": _fmt_price(p["stop_loss"]) if p["stop_loss"] else "-",
                "Likidasyon": _fmt_price(liq_p) if liq_p else "Yok (1x)",
            }
        )

    trade_stats_line = "Henuz tamamlanmis islem yok."
    trade_rows = []
    if trades:
        wins = [t for t in trades if t["pnl_usdt"] > 0]
        losses = [t for t in trades if t["pnl_usdt"] <= 0]
        longs = sum(1 for t in trades if t.get("side", "LONG") == "LONG")
        shorts = sum(1 for t in trades if t.get("side", "LONG") == "SHORT")
        win_rate = (len(wins) / len(trades)) * 100.0
        gross_p = sum(t["pnl_usdt"] for t in wins)
        gross_l = abs(sum(t["pnl_usdt"] for t in losses))
        pf = (gross_p / gross_l) if gross_l > 0 else (99.0 if gross_p > 0 else 0.0)
        total_fees = sum(t["fees_usdt"] for t in trades)
        trade_stats_line = (
            f"Toplam Islem: **{len(trades)}** ({longs} Long / {shorts} Short) | Kazanan: **{len(wins)}** | "
            f"Kaybeden: **{len(losses)}** | Win Rate: **%{win_rate:.1f}** | Profit Factor: **{pf:.2f}** | "
            f"Maliyet: **{total_fees:,.2f} {QUOTE_CURRENCY}**"
        )
        for t in trades[:limit]:
            trade_rows.append(
                {
                    "Cikis (UTC)": t["exit_time"][:16].replace("T", " "),
                    "Parite": t["symbol"],
                    "Yon": t.get("side", "LONG"),
                    "Giris ($)": _fmt_price(t["entry_price"]),
                    "Cikis ($)": _fmt_price(t["exit_price"]),
                    f"PnL ({QUOTE_CURRENCY})": f"{t['pnl_usdt']:+.2f}",
                    "PnL %": f"{t['pnl_pct']:+.2f}%",
                    "Neden": t["exit_reason"],
                }
            )

    print("=" * 98)
    print(f"1x LONG+SHORT SANAL BORSA DURUM RAPORU ({QUOTE_CURRENCY})")
    print("=" * 98)
    print(tabulate(summary_rows, tablefmt="simple"))
    if radar_rows:
        print("\n--- PIYASA RADARI (4h LONG & SHORT SINYAL DURUMU) ---")
        print(tabulate(radar_rows, headers="keys", tablefmt="github", disable_numparse=True))
    print("\n--- ACIK POZISYONLAR ---")
    print(tabulate(pos_rows, headers="keys", tablefmt="github", disable_numparse=True) if pos_rows else "Acik pozisyon yok.")
    print("\n--- KAPALI ISLEM ISTATISTIKLERI ---")
    print(trade_stats_line.replace("**", ""))
    if trade_rows:
        print(f"\n--- SON {len(trade_rows)} KAPALI ISLEM ---")
        print(tabulate(trade_rows, headers="keys", tablefmt="github", disable_numparse=True))

    md_parts = [
        f"# 1x Long + Short Sanal Borsa Canli Durum ({QUOTE_CURRENCY})\n",
        tabulate(summary_rows, headers=["Metrik", "Deger"], tablefmt="github"),
    ]
    if radar_rows:
        md_parts.append("\n\n## Piyasa Radari (4h Long & Short Sinyal Durumu)\n")
        md_parts.append(tabulate(radar_rows, headers="keys", tablefmt="github", disable_numparse=True))
    md_parts.extend(
        [
            "\n\n## Acik Pozisyonlar\n",
            tabulate(pos_rows, headers="keys", tablefmt="github", disable_numparse=True) if pos_rows else "_Acik pozisyon yok._",
            "\n\n## Kapali Islem Istatistikleri\n",
            trade_stats_line,
        ]
    )
    if trade_rows:
        md_parts.append(f"\n\n## Son {len(trade_rows)} Kapali Islem\n")
        md_parts.append(tabulate(trade_rows, headers="keys", tablefmt="github", disable_numparse=True))
    md_text = "\n".join(md_parts) + "\n"

    if markdown_out is not None:
        markdown_out.write_text(md_text, encoding="utf-8")

    return md_text


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="1x Long+Short Sanal Borsa Durum Raporu")
    parser.add_argument("--db", type=str, default=str(DB_PATH))
    parser.add_argument("--timeframe", default="4h")
    parser.add_argument("--no-live", action="store_true", help="Canli fiyat cekmeden raporla")
    parser.add_argument("--limit", type=int, default=15)
    parser.add_argument("--markdown", type=str, default=None, help="Markdown rapor dosyasi (orn. STATUS.md)")
    args = parser.parse_args()

    build_report(
        db_path=Path(args.db),
        fetch_live=not args.no_live,
        limit=args.limit,
        markdown_out=Path(args.markdown) if args.markdown else None,
        timeframe=args.timeframe,
    )
