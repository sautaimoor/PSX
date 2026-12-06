"""PyBroker agent (https://github.com/edtechre/pybroker, package lib-pybroker).

For one stock it replays a simple rule-based strategy over the stored daily history with PyBroker's backtesting engine
(fees included), then answers: how did the rule do on this stock, would it be in or out of the stock right now, and
is the track record good enough to trust. Three strategies are available; "auto" tries all three and reports the one
with the best record (chosen on past data, so treat that choice with caution).

Honest limits: our history holds daily closes and volumes only, so open/high/low are set equal to the close and every
order fills at a daily close. Past results do not predict future results. Long-only, one stock at a time, fully
invested while in a position, simulated money.
"""
import math
import sys
import threading
from . import base
from .. import db, xmlstore
from ..util import iso, now_pkt, parse_iso, safe_symbol

MIN_BARS = 120                 # stored days needed for a test: 30 warm-up, then about 50 to build the rule on and 40 unseen
WARMUP = 30
OOS_DAYS = 40                  # the unseen part is the newest 40 days, or 30% of a longer history
CACHE_HOURS = 6
STRATS = [
    {"id": "trend", "label": "Trend: 10/30-day average crossover", "about": "Buys when the 10-day average rises above the 30-day average, sells when it falls back below."},
    {"id": "breakout", "label": "Breakout: new 20-day high", "about": "Buys when the close is a new 20-day high, sells when it drops below the 10-day low."},
    {"id": "dip", "label": "Dip buy: RSI below 35", "about": "Buys after a sharp fall (RSI(14) below 35), sells when RSI recovers above 55 or after 15 days."},
]
_lock = threading.Lock()
_pb = None


def _load():
    """Import PyBroker once and quieten it. Raises AgentError with a clear message when it cannot be used."""
    global _pb
    if _pb is not None:
        return _pb
    if sys.version_info < (3, 11):
        raise base.AgentError(f"PyBroker needs Python 3.11 or newer; this app runs on {sys.version_info.major}.{sys.version_info.minor}")
    try:
        import numpy  # noqa: F401
        import pandas  # noqa: F401
        import pybroker
    except ImportError as e:
        raise base.AgentError("PyBroker is not installed. Close the app, run bat\\install_agents.bat (or control.bat, option G), then start it again") from e
    pybroker.disable_logging()
    pybroker.disable_progress_bar()
    pybroker.disable_caches()
    _pb = pybroker
    return pybroker


def _num(x, nd=2):
    try:
        x = float(x)
    except (TypeError, ValueError):
        return None
    return None if math.isnan(x) or math.isinf(x) else round(x, nd)


class PyBrokerAgent(base.Agent):
    id = "pybroker"
    name = "Asad"
    description = ("Asad (built on the PyBroker backtesting engine) tests simple trading rules on this stock's own price history (fees included) and tells you whether the rule "
                   "has worked and what it would do now.")
    strategies = [{"id": "auto", "label": "Auto: best of the three", "about": "Runs all three and reports the one with the best record."}] + STRATS
    limits = ("Uses daily closing prices only (open, high and low are taken as the close). Past results do not predict the future, "
              "and choosing the best of several rules on past data flatters it. An opinion, not advice; simulated money only.")

    def available(self):
        try:
            _load()
            return True, ""
        except base.AgentError as e:
            return False, str(e)

    # ---------------------------------------------------------------- data
    def _frame(self, symbol):
        import pandas as pd
        bars, _ = xmlstore.load_history(symbol)
        bars = [b for b in bars if b["c"] > 0]
        if len(bars) < MIN_BARS:
            raise base.AgentError(f"{symbol}: only {len(bars)} daily bars stored, at least {MIN_BARS} are needed for a fair test")
        bars = bars[-400:]
        df = pd.DataFrame({"symbol": symbol, "date": pd.to_datetime([b["d"] for b in bars]), "open": [b["c"] for b in bars],
                           "high": [b["c"] for b in bars], "low": [b["c"] for b in bars], "close": [b["c"] for b in bars],
                           "volume": [max(b["v"], 1) for b in bars]})
        return df.drop_duplicates("date").sort_values("date").reset_index(drop=True)

    # ---------------------------------------------------------------- strategies
    def _strategy_defs(self):
        import numpy as np
        import pandas as pd
        pb = _load()

        def sma(n):
            return lambda d: pd.Series(d.close).rolling(n).mean().to_numpy()

        def hi(n):
            return lambda d: pd.Series(d.close).rolling(n).max().shift(1).to_numpy()      # highest close of the PRIOR n days

        def lo(n):
            return lambda d: pd.Series(d.close).rolling(n).min().shift(1).to_numpy()

        def rsi(n):
            def f(d):
                c = pd.Series(d.close)
                dl = c.diff()
                up = dl.clip(lower=0).ewm(alpha=1.0 / n, adjust=False).mean()
                dn = (-dl.clip(upper=0)).ewm(alpha=1.0 / n, adjust=False).mean()
                return (100 - 100 / (1 + up / dn.replace(0, np.nan))).fillna(50).to_numpy()
            return f
        ind = {"trend": [pb.indicator("psx_sma10", sma(10)), pb.indicator("psx_sma30", sma(30))],
               "breakout": [pb.indicator("psx_hi20", hi(20)), pb.indicator("psx_lo10", lo(10))],
               "dip": [pb.indicator("psx_rsi14", rsi(14))]}
        return ind

    def _exec(self, key, stop, state, total_bars):
        import numpy as np

        def act(ctx, want_buy, want_sell):
            pos = ctx.long_pos()
            last = ctx.bars >= total_bars
            if not pos and want_buy:
                ctx.buy_shares = ctx.calc_target_shares(1.0)
                ctx.stop_loss_pct = stop
                if key == "dip":
                    ctx.hold_bars = 15
                if last:
                    state["intent"] = "BUY"
            elif pos and want_sell:
                ctx.sell_all_shares()
                if last:
                    state["intent"] = "SELL"
            elif last:
                state["intent"] = "HOLD" if pos else "WAIT"

        def trend(ctx):
            f, s = ctx.indicator("psx_sma10"), ctx.indicator("psx_sma30")
            if len(s) < 2 or np.isnan(s[-1]) or np.isnan(s[-2]):
                return
            act(ctx, f[-1] > s[-1] and f[-2] <= s[-2], f[-1] < s[-1])

        def breakout(ctx):
            h, l_ = ctx.indicator("psx_hi20"), ctx.indicator("psx_lo10")
            if len(h) < 1 or np.isnan(h[-1]) or np.isnan(l_[-1]):
                return
            c = ctx.close[-1]
            act(ctx, c > h[-1], c < l_[-1])

        def dip(ctx):
            r = ctx.indicator("psx_rsi14")
            if len(r) < 1 or np.isnan(r[-1]):
                return
            act(ctx, r[-1] < 35, r[-1] > 55)
        return {"trend": trend, "breakout": breakout, "dip": dip}[key]

    def _run_one(self, df, key, stop, fee_bps):
        pb = _load()
        defs = self._strategy_defs()
        state = {"intent": "WAIT"}
        cfg = pb.StrategyConfig(initial_cash=1_000_000, fee_mode=pb.FeeMode.ORDER_PERCENT, fee_amount=fee_bps / 100.0, bars_per_year=250)
        st = pb.Strategy(df, start_date=df["date"].iloc[0], end_date=df["date"].iloc[-1], config=cfg)
        st.add_execution(self._exec(key, stop, state, len(df)), df["symbol"].iloc[0], indicators=defs[key])
        res = st.backtest(warmup=WARMUP, calc_bootstrap=False)
        m = {r["name"]: r["value"] for r in res.metrics_df.to_dict("records")}
        trades = res.trades
        oos_n = max(OOS_DAYS, int(len(df) * 0.3))
        split = df["date"].iloc[len(df) - oos_n]
        tl = []
        for _, t in trades.iterrows():
            tl.append({"entry_date": str(t["entry_date"])[:10], "exit_date": str(t["exit_date"])[:10], "entry": _num(t["entry"]), "exit": _num(t["exit"]),
                       "return_pct": _num(t["return_pct"]), "bars": int(t["bars"]), "oos": bool(t["entry_date"] >= split)})
        oos = [t for t in tl if t["oos"]]
        first = df["close"].iloc[WARMUP]
        out = {"strategy": key, "intent": state["intent"],
               "metrics": {k: _num(m.get(k)) for k in ("total_return_pct", "annual_return_pct", "max_drawdown_pct", "win_rate", "profit_factor",
                                                       "trade_count", "sharpe", "avg_return_pct", "total_fees", "avg_trade_bars", "largest_loss_pct")},
               "buy_hold_pct": _num((df["close"].iloc[-1] / first - 1) * 100),
               "oos": {"days": oos_n, "trades": len(oos), "win_rate": _num(100.0 * sum(1 for t in oos if (t["return_pct"] or 0) > 0) / len(oos), 0) if oos else None,
                       "avg_return_pct": _num(sum(t["return_pct"] or 0 for t in oos) / len(oos)) if oos else None},
               "recent_trades": tl[-6:], "period": [str(df["date"].iloc[WARMUP])[:10], str(df["date"].iloc[-1])[:10]], "bars": len(df)}
        out["score"], out["rating"], out["why"] = self._score(out)
        return out

    @staticmethod
    def _score(r):
        """0-100 track-record score. Transparent on purpose: profit factor 30, net return 25, drawdown 20, win rate 15,
        enough trades 10, minus a penalty when the most recent 30% of history was a loser."""
        m = r["metrics"]
        n = int(m.get("trade_count") or 0)
        pf = m.get("profit_factor")
        pf = 3.0 if (pf is None and n and (m.get("win_rate") or 0) >= 100) else min(pf or 0.0, 3.0)
        s = 30 * (pf / 3.0)
        s += 25 * max(0.0, min((m.get("total_return_pct") or 0) / 30.0, 1.0))
        s += 20 * max(0.0, 1.0 - abs(m.get("max_drawdown_pct") or 0) / 25.0)
        s += 15 * min((m.get("win_rate") or 0) / 100.0, 1.0)
        s += 10 * min(n / 8.0, 1.0)
        why = []
        if r["oos"]["trades"] >= 3 and (r["oos"]["avg_return_pct"] or 0) < 0:
            s -= 15
            why.append("the most recent (unseen) part of the history lost money")
        s = max(0.0, min(100.0, s))
        if n < 4:
            return round(s, 1), "Too few trades", ["only %d trade(s) in the period, not enough to judge" % n] + why
        rating = "Supportive" if s >= 65 else "Mixed" if s >= 40 else "Weak"
        return round(s, 1), rating, why

    # ---------------------------------------------------------------- public
    def evaluate(self, symbol, strategy="auto", stop_loss_pct=5.0, fee_bps=None, force=False):
        symbol = safe_symbol(symbol)
        _load()
        strategy = strategy or "auto"
        if strategy not in {s["id"] for s in self.strategies}:
            raise base.AgentError("Unknown strategy")
        stop = float(stop_loss_pct)
        if not 0.5 <= stop <= 50:
            raise base.AgentError("Stop loss must be between 0.5 and 50 percent")
        fee = float(db.get_setting("fee_bps") if fee_bps is None else fee_bps)
        df = self._frame(symbol)
        key = f"agent:pybroker:{symbol}:{strategy}:{stop:g}:{fee:g}"
        sig = f"{df['date'].iloc[-1].date()}|{df['close'].iloc[-1]:.2f}|{len(df)}"
        c = db.get_kv(key)
        if c and not force and c.get("sig") == sig and (now_pkt() - parse_iso(c["ts"])).total_seconds() < CACHE_HOURS * 3600:
            return c["result"]
        with _lock:
            runs = [self._run_one(df, k, stop, fee) for k in ([s["id"] for s in STRATS] if strategy == "auto" else [strategy])]
        best = max(runs, key=lambda r: (r["rating"] != "Too few trades", r["score"]))      # a rule with a real track record beats one with 2 lucky trades
        result = self._verdict(symbol, best, runs, strategy)
        db.set_kv(key, {"sig": sig, "ts": iso(), "result": result})
        return result

    @staticmethod
    def _verdict(symbol, best, runs, requested):
        intent, rating, score = best["intent"], best["rating"], best["score"]
        label = next(s["label"] for s in STRATS if s["id"] == best["strategy"])
        m = best["metrics"]
        reasons = [f"{label}: {int(m['trade_count'] or 0)} trades since {best['period'][0]}, {m['total_return_pct']:+.1f}% after fees "
                   f"(just holding the stock: {best['buy_hold_pct']:+.1f}%), worst fall {abs(m['max_drawdown_pct'] or 0):.1f}%"
                   + ("" if m["win_rate"] is None else f", {m['win_rate']:.0f}% of trades won")]
        reasons += [w[0].upper() + w[1:] for w in best["why"]]
        if best["oos"]["trades"]:
            reasons.append(f"Most recent {best['oos'].get('days', 40)} days (kept unseen): {best['oos']['trades']} trade(s), {best['oos']['win_rate']:.0f}% won, "
                           f"average {best['oos']['avg_return_pct']:+.2f}% per trade")
        if best["buy_hold_pct"] is not None and (m["total_return_pct"] or 0) < best["buy_hold_pct"]:
            reasons.append("The rule did worse than simply holding the stock over this period")
        if rating == "Too few trades":
            verdict = "NO VERDICT"
        elif rating == "Weak":
            verdict = "NO EDGE"
        else:
            verdict = intent                                  # BUY / HOLD / SELL / WAIT
        meaning = {"BUY": "the rule would buy on the next bar", "HOLD": "the rule is in the stock now and would stay in",
                   "SELL": "the rule would sell on the next bar", "WAIT": "the rule is out of the stock and sees no entry now",
                   "NO EDGE": "this rule has not worked well on this stock", "NO VERDICT": "not enough trades to judge"}[verdict]
        return {"agent": "pybroker", "symbol": symbol, "verdict": verdict, "meaning": meaning, "score": score, "rating": rating,
                "strategy": best["strategy"], "strategy_label": label, "requested": requested, "reasons": reasons,
                "metrics": m, "buy_hold_pct": best["buy_hold_pct"], "oos": best["oos"], "recent_trades": best["recent_trades"],
                "period": best["period"], "bars": best["bars"], "intent": intent,
                "others": [{"strategy": r["strategy"], "score": r["score"], "rating": r["rating"], "intent": r["intent"],
                            "total_return_pct": r["metrics"]["total_return_pct"]} for r in runs] if len(runs) > 1 else [],
                "asof": iso()}
