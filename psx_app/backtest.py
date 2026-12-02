"""Lightweight pure-Python historical backtester for PSX OHLCV bars.

Replays our local technical strategies (Trend + Momentum or Indicator Consensus) with realistic
next-bar execution (no look-ahead bias), brokerage fees, stop-loss, take-profit, trailing profit
protection, and post-sell cooldowns.
"""
from . import charges, db, indicators as ind, xmlstore
from .util import safe_symbol


def run_bars(
    bars,
    symbol="STOCK",
    strategy="trend",
    start_cash=1_000_000.0,
    fee_bps=15.0,
    max_profit_pct=20.0,
    max_loss_pct=10.0,
    trail_pct=3.0,
    keep_if_strong=True,
    cooldown_bars=2,
    min_avg_vol=10000,
):
    """Run a single-symbol backtest over ascending OHLCV bar dicts [{'d','c', optional 'o','h','l','v'}]."""
    if strategy not in ("trend", "consensus"):
        raise ValueError("strategy must be 'trend' or 'consensus'")
    bars = [b for b in (bars or []) if b.get("c") and float(b["c"]) > 0]
    warmup = max(ind.MIN_BARS, 50)
    if len(bars) <= warmup + 2:
        return {
            "symbol": symbol, "strategy": strategy, "ok": False,
            "error": f"Need at least {warmup + 3} daily bars (have {len(bars)})",
            "bars": len(bars), "trades": [],
        }

    fee_rate = max(0.0, float(fee_bps)) / 10000.0
    cash = float(start_cash)
    shares = 0
    entry_price = 0.0
    entry_date = None
    entry_cost = 0.0
    peak_pl = None
    cooldown_left = 0
    total_fees = 0.0
    trades = []
    equity_curve = []

    def _exec_price(bar):
        o = bar.get("o")
        return float(o) if (o is not None and float(o) > 0) else float(bar["c"])

    def _sell(exec_px, exit_date, reason):
        nonlocal cash, shares, entry_price, entry_date, entry_cost, peak_pl, cooldown_left, total_fees
        gross = shares * exec_px
        fee = gross * fee_rate
        net = gross - fee
        pl = net - entry_cost
        ret_pct = (pl / entry_cost * 100.0) if entry_cost > 0 else 0.0
        cash += net
        total_fees += fee
        trades.append({
            "entry_date": entry_date, "exit_date": exit_date,
            "entry": round(entry_price, 2), "exit": round(exec_px, 2),
            "shares": shares, "return_pct": round(ret_pct, 2),
            "net_pl": round(pl, 2), "reason": reason,
        })
        shares = 0
        entry_price = 0.0
        entry_date = None
        entry_cost = 0.0
        peak_pl = None
        cooldown_left = max(0, int(cooldown_bars))

    # Iterate through signal bar i and execute on bar i+1 (prevents look-ahead bias)
    for i in range(warmup, len(bars) - 1):
        bar = bars[i]
        nxt = bars[i + 1]
        px_close = float(bar["c"])
        eq = cash + shares * px_close
        equity_curve.append(eq)

        if cooldown_left > 0 and shares == 0:
            cooldown_left -= 1

        window = bars[:i + 1]
        if strategy == "trend":
            ev = ind.evaluate_trend_momentum(window, min_avg_vol=min_avg_vol)
            action = ev["action"]
            verdict = ev["verdict"]
        else:
            sig = ind.compute_signal(window)
            verdict = sig["verdict"]
            action = "BUY" if verdict == "STRONG BUY" else "SELL" if verdict == "STRONG SELL" else "HOLD"

        if shares > 0:
            pl_pct = (px_close / entry_price - 1.0) * 100.0
            exit_reason = None
            if max_loss_pct and pl_pct <= -max_loss_pct:
                exit_reason = f"Max loss ({pl_pct:+.1f}%)"
            elif max_profit_pct and pl_pct >= max_profit_pct:
                if keep_if_strong and verdict == "STRONG BUY":
                    if peak_pl is not None and pl_pct <= peak_pl - trail_pct:
                        exit_reason = f"Trailing stop from {peak_pl:+.1f}% ({pl_pct:+.1f}%)"
                    else:
                        peak_pl = max(peak_pl if peak_pl is not None else pl_pct, pl_pct)
                else:
                    exit_reason = f"Max profit ({pl_pct:+.1f}%)"
            elif keep_if_strong and peak_pl is not None and pl_pct <= peak_pl - trail_pct:
                exit_reason = f"Trailing stop from {peak_pl:+.1f}% ({pl_pct:+.1f}%)"
            elif action == "SELL":
                exit_reason = f"Signal {verdict}"

            if exit_reason:
                _sell(_exec_price(nxt), nxt["d"], exit_reason)
        elif cooldown_left == 0 and action == "BUY":
            ep = _exec_price(nxt)
            qty = int(cash / (ep * (1.0 + fee_rate)))
            if qty >= 1:
                gross = qty * ep
                fee = gross * fee_rate
                cash -= gross + fee
                total_fees += fee
                shares = qty
                entry_price = ep
                entry_date = nxt["d"]
                entry_cost = gross + fee
                peak_pl = None

    last_bar = bars[-1]
    last_px = float(last_bar["c"])
    end_equity = cash + shares * last_px
    equity_curve.append(end_equity)

    # Max drawdown
    peak_eq = equity_curve[0] if equity_curve else start_cash
    max_dd = 0.0
    for eq in equity_curve:
        if eq > peak_eq:
            peak_eq = eq
        if peak_eq > 0:
            dd = (eq / peak_eq - 1.0) * 100.0
            if dd < max_dd:
                max_dd = dd

    # Buy & hold baseline over the exact same tradable window (bars[warmup] -> bars[-1])
    bh_start = float(bars[warmup]["c"])
    bh_ret = ((last_px / bh_start - 1.0) * 100.0) if bh_start > 0 else 0.0
    tot_ret = ((end_equity / start_cash - 1.0) * 100.0) if start_cash > 0 else 0.0

    wins = [t for t in trades if t["net_pl"] > 0]
    losses = [t for t in trades if t["net_pl"] <= 0]
    gross_win = sum(t["net_pl"] for t in wins)
    gross_loss = abs(sum(t["net_pl"] for t in losses))
    pf = round(gross_win / gross_loss, 2) if gross_loss > 0 else (99.0 if gross_win > 0 else None)

    open_pos = None
    if shares > 0:
        open_pos = {
            "entry_date": entry_date, "entry": round(entry_price, 2),
            "last": round(last_px, 2), "shares": shares,
            "unrealized_pct": round((last_px / entry_price - 1.0) * 100.0, 2),
        }

    return {
        "symbol": symbol, "strategy": strategy, "ok": True,
        "bars": len(bars), "period": [bars[warmup]["d"], last_bar["d"]],
        "start_cash": round(start_cash, 2), "end_equity": round(end_equity, 2),
        "total_return_pct": round(tot_ret, 2), "buy_hold_pct": round(bh_ret, 2),
        "excess_return_pct": round(tot_ret - bh_ret, 2),
        "max_drawdown_pct": round(max_dd, 2),
        "trade_count": len(trades), "wins": len(wins), "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(trades) * 100.0, 1) if trades else 0.0,
        "profit_factor": pf, "total_fees": round(total_fees, 2),
        "open_position": open_pos, "trades": trades,
    }


def run_symbol(symbol, **kwargs):
    symbol = safe_symbol(symbol)
    bars, _ = xmlstore.load_history(symbol)
    if "fee_bps" not in kwargs or kwargs["fee_bps"] is None:
        kwargs["fee_bps"] = charges.all_in_bps()
    return run_bars(bars, symbol=symbol, **kwargs)


def run_universe(symbols=None, limit=None, **kwargs):
    """Run backtest across multiple symbols and return sorted summary list + aggregate metrics."""
    if not symbols:
        symbols = [r["symbol"] for r in db.rows("SELECT symbol FROM companies ORDER BY symbol")]
    results = []
    for sym in symbols:
        r = run_symbol(sym, **kwargs)
        if r.get("ok"):
            results.append(r)
    results.sort(key=lambda x: x["total_return_pct"], reverse=True)
    shown = results[:limit] if limit else results
    n = len(results)
    avg_ret = round(sum(r["total_return_pct"] for r in results) / n, 2) if n else 0.0
    avg_bh = round(sum(r["buy_hold_pct"] for r in results) / n, 2) if n else 0.0
    beat = sum(1 for r in results if r["total_return_pct"] >= r["buy_hold_pct"])
    return {
        "tested": n, "avg_return_pct": avg_ret, "avg_buy_hold_pct": avg_bh,
        "beat_buy_hold": beat, "results": shown,
    }
