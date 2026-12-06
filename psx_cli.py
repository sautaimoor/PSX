#!/usr/bin/env python3
"""PSX Smart Advisor CLI.

  python psx_cli.py check              syntax + import + self-test of the offline logic (no network)
  python psx_cli.py selftest           live connectivity test of PSX and Investing.com (saves raw samples)
  python psx_cli.py discover [--islamic] [--refresh]   discover companies, print the 3 risk tiers
  python psx_cli.py signal OGDC        show the technical verdict for one symbol
  python psx_cli.py backtest OGDC      backtest our PSX algorithm on stored history (or --all)
  python psx_cli.py parse-file page.html   test the Investing.com parser on a saved page
  python psx_cli.py serve [--host 127.0.0.1] [--port 5000] [--prod]   dashboard + autopilot scheduler
  python psx_cli.py run-cycle <profile_id>   run one autopilot cycle now
  python psx_cli.py set-password       set / reset the dashboard password
Add --demo to any command to use synthetic data in a separate ./demo_home folder (never mixes with real data).
"""
import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if "--demo" in sys.argv:
    sys.argv.remove("--demo")
    os.environ["PSX_DEMO"] = "1"
    os.environ.setdefault("PSX_HOME", str(ROOT / "demo_home"))
sys.path.insert(0, str(ROOT))


def _tier_table(rows):
    names = {"SAFE": "SAFE SAVING (low risk)", "MEDIUM": "MEDIUM / 50-50", "HIGH": "HIGH RISK", "UNRATED": "UNRATED"}
    for tier in ("SAFE", "MEDIUM", "HIGH", "UNRATED"):
        sub = [r for r in rows if r["tier"] == tier]
        if not sub:
            continue
        print(f"\n== {names[tier]} ({len(sub)}) ==")
        print(f"{'SYMBOL':<9}{'PRICE':>10}{'CHG%':>7}{'VOL%':>6}  {'SHARIAH':<13}{'VERDICT':<12}{'RSI':>6}{'MACD':>9}  MA b/s  SRC")
        for r in sub:
            s = r["sig"] or {}
            print(f"{r['symbol']:<9}{r['price_p']/100 if r['price_p'] else 0:>10,.2f}"
                  f"{(r['change_pct'] if r['change_pct'] is not None else 0):>7.2f}"
                  f"{(r['volatility'] if r['volatility'] is not None else 0):>6.2f}  {r['shariah'] or '-':<13}"
                  f"{s.get('verdict') or '-':<12}{(s.get('rsi') if s.get('rsi') is not None else float('nan')):>6.1f}"
                  f"{(s.get('macd') if s.get('macd') is not None else float('nan')):>9.2f}  "
                  f"{s.get('ma_buy') or 0:>2}/{s.get('ma_sell') or 0:<2}  {s.get('source') or '-'}")


def cmd_discover(a):
    from psx_app import db, universe, signals
    db.init()
    if a.refresh or not db.row("SELECT 1 FROM companies LIMIT 1"):
        print("Discovering companies (first run downloads history for each; this can take several minutes)...")
        res = universe.refresh_universe()
        print("Result:", res)
    rows = db.rows("SELECT * FROM companies ORDER BY symbol")
    if a.islamic:
        rows = [r for r in rows if r["shariah"] == "Islamic"]
    for r in rows:
        r["sig"] = signals.best(r["symbol"])
    _tier_table(rows)
    print(f"\n{len(rows)} companies. Database: {db.config.DB_PATH}")


def cmd_check(a):
    import py_compile
    import tempfile
    import unittest
    bad = 0
    for f in sorted(list(ROOT.glob("*.py")) + list((ROOT / "psx_app").glob("*.py")) + list((ROOT / "tests").glob("*.py"))):
        try:
            py_compile.compile(str(f), doraise=True)
            print(f"  syntax ok   {f.relative_to(ROOT)}")
        except py_compile.PyCompileError as e:
            bad += 1
            print(f"  SYNTAX ERROR {f.relative_to(ROOT)}: {e.msg}")
    if bad:
        return 1
    print("Running offline test-suite (synthetic data, temporary database)...")
    tmp = tempfile.mkdtemp(prefix="psxcheck_")
    os.environ["PSX_HOME"], os.environ["PSX_DEMO"] = tmp, "1"
    suite = unittest.defaultTestLoader.discover(str(ROOT / "tests"), top_level_dir=str(ROOT))
    res = unittest.TextTestRunner(verbosity=1).run(suite)
    print("CHECK PASSED" if res.wasSuccessful() else "CHECK FAILED")
    return 0 if res.wasSuccessful() else 1


def cmd_selftest(a):
    from psx_app import config, psx_source, investing, db, urls
    db.init()
    out = config.DATA_DIR / "selftest"
    out.mkdir(parents=True, exist_ok=True)
    ok = True

    def step(name, fn):
        nonlocal ok
        try:
            msg = fn()
            print(f"[PASS] {name}: {msg}")
        except Exception as e:
            ok = False
            print(f"[FAIL] {name}: {type(e).__name__}: {e}")

    def psx_index():
        html = psx_source._get(urls.build("psx_index", code="KSE100"))
        (out / "psx_KSE100.html").write_text(html, encoding="utf-8")
        rows = psx_source.parse_index_html(html)
        assert rows, "no constituents parsed (see data/selftest/psx_KSE100.html)"
        return f"{len(rows)} constituents, e.g. {rows[0]}"

    def psx_summary():
        from psx_app import history
        for ds in reversed(history._candidate_dates(10)):
            rows = psx_source.fetch_summary(ds)
            if rows:
                sample = next((r for r in rows if r["symbol"] == "OGDC"), rows[0])
                return (f"{len(rows)} symbols for {ds}, e.g. {sample['symbol']} close {sample['close']} "
                        f"ldcp {sample['ldcp']} ({sample['name']})")
        raise RuntimeError("no daily summary file found in the last 10 days")

    def psx_kmi():
        for code in [db.get_setting("kmi_all_code")] + config.KMI_ALL_CANDIDATES:
            try:
                rows = psx_source.fetch_index(code)
                return f"index {code}: {len(rows)} members"
            except Exception:
                continue
        raise RuntimeError("no KMI all-shares index page worked; Shariah tagging will show 'Unverified' outside KMI-30")

    def inv_tech():
        html = investing.http_get(investing.technical_url("oil---gas-dev"))
        (out / "investing_ogdc_technical.html").write_text(html, encoding="utf-8")
        p = investing.parse_technical(html)
        p.pop("text_has_symbol", None)
        return (f"verdict={p['verdict']} (page said {p['verdict_page']}) ticker={p['ticker']} rsi={p['rsi']} macd={p['macd']} "
                f"MA {p['ma_buy']}b/{p['ma_sell']}s IND {p['ind_buy']}b/{p['ind_sell']}s")

    def inv_news():
        html = investing.http_get(urls.build("inv_news", slug="oil---gas-dev"))
        (out / "investing_ogdc_news.html").write_text(html, encoding="utf-8")
        items = investing.parse_news(html)
        assert items, "no headlines parsed (see data/selftest/investing_ogdc_news.html)"
        return f"{len(items)} headlines, first: {items[0]['title'][:70]}"

    def inv_components():
        html = investing.http_get(urls.build("inv_components_1"))
        (out / "investing_components.html").write_text(html, encoding="utf-8")
        pairs = investing.parse_components(html)
        assert pairs, "no components parsed"
        return f"{len(pairs)} companies, e.g. {pairs[0]}"

    def nccpl_var():
        from psx_app import nccpl
        html = nccpl.http_get(nccpl.page_url("market"))
        (out / "nccpl_market.html").write_text(html, encoding="utf-8")
        parsed = nccpl.parse_page(html)
        assert parsed["var"], f"no VaR table read (tables found: {list(parsed['tables']) or 'none'}); see data/selftest/nccpl_market.html and try Browser mode"
        r = parsed["var"][0]
        return (f"{len(parsed['var'])} VaR rows for {r['date']}, e.g. {r['symbol']} VaR {r['var_value']} haircut {r['haircut']}; "
                f"tables read: {', '.join(f'{k} {v}' for k, v in parsed['tables'].items())}")

    for name, fn in [("PSX KSE-100 constituents", psx_index), ("PSX daily price files (history)", psx_summary),
                     ("PSX KMI all-shares list", psx_kmi), ("Investing.com technical page (OGDC)", inv_tech),
                     ("Investing.com news page (OGDC)", inv_news), ("Investing.com index components", inv_components),
                     ("NCCPL VaR margins", nccpl_var)]:
        step(name, fn)
    print(f"\nRaw samples saved in {out}. If anything failed, zip that folder and send it to Claude to adjust the parsers.")
    return 0 if ok else 1


def cmd_parse(a):
    from psx_app import investing
    p = investing.parse_technical(Path(a.file).read_text(encoding="utf-8", errors="ignore"))
    p.pop("text_has_symbol", None)
    print(json.dumps(p, indent=2, default=str))


def cmd_signal(a):
    from psx_app import db, signals
    db.init()
    print(json.dumps(signals.get_signal(a.symbol.upper(), force=True), indent=2, default=str))


def cmd_backtest(a):
    from psx_app import db, backtest, universe
    db.init()
    if a.all and not db.row("SELECT 1 FROM companies LIMIT 1") and os.environ.get("PSX_DEMO") == "1":
        universe.refresh_universe()
    kw = dict(strategy=a.strategy, start_cash=a.cash, max_profit_pct=a.max_profit, max_loss_pct=a.max_loss,
              trail_pct=a.trail, fee_bps=a.fee_bps, min_avg_vol=a.min_vol)
    if a.all or not a.symbol:
        res = backtest.run_universe(limit=a.top, **kw)
        if a.json:
            print(json.dumps(res, indent=2, default=str))
            return 0
        print(f"\nBacktest ({a.strategy}) across {res['tested']} stocks | Avg return: {res['avg_return_pct']:+.2f}% vs Buy&Hold: {res['avg_buy_hold_pct']:+.2f}% | Beat B&H: {res['beat_buy_hold']}/{res['tested']}")
        print(f"{'SYMBOL':<9}{'RET%':>8}{'B&H%':>8}{'MAXDD%':>8}{'TRADES':>7}{'WIN%':>7}{'PF':>6}  PERIOD")
        for r in res["results"]:
            pf = f"{r['profit_factor']:.2f}" if r["profit_factor"] is not None else "-"
            print(f"{r['symbol']:<9}{r['total_return_pct']:>+8.2f}{r['buy_hold_pct']:>+8.2f}{r['max_drawdown_pct']:>8.2f}"
                  f"{r['trade_count']:>7}{r['win_rate_pct']:>7.1f}{pf:>6}  {r['period'][0]}..{r['period'][1]}")
        return 0
    r = backtest.run_symbol(a.symbol.upper(), **kw)
    if a.json:
        print(json.dumps(r, indent=2, default=str))
        return 0 if r.get("ok") else 1
    if not r.get("ok"):
        print(f"Cannot backtest {r['symbol']}: {r.get('error')}")
        return 1
    print(f"\nBacktest {r['symbol']} ({r['strategy']}) | {r['period'][0]} to {r['period'][1]} ({r['bars']} bars)")
    print(f"  Start cash:   PKR {r['start_cash']:>12,.2f}")
    print(f"  End equity:   PKR {r['end_equity']:>12,.2f}")
    print(f"  Return:           {r['total_return_pct']:>+8.2f}%  (Buy & Hold: {r['buy_hold_pct']:+.2f}%, Excess: {r['excess_return_pct']:+.2f}%)")
    print(f"  Max drawdown:     {r['max_drawdown_pct']:>8.2f}%")
    print(f"  Trades:           {r['trade_count']} ({r['wins']}W / {r['losses']}L, Win rate {r['win_rate_pct']:.1f}%, PF {r['profit_factor'] if r['profit_factor'] is not None else '-'})")
    print(f"  Fees paid:    PKR {r['total_fees']:>12,.2f}")
    if r["open_position"]:
        op = r["open_position"]
        print(f"  Open pos:     {op['shares']} sh @ {op['entry']:,.2f} since {op['entry_date']} (last {op['last']:,.2f}, {op['unrealized_pct']:+.2f}%)")
    if r["trades"]:
        print("\n  Recent trades:")
        for t in r["trades"][-10:]:
            print(f"    {t['entry_date']} -> {t['exit_date']}  {t['shares']:>6} sh  {t['entry']:>8,.2f} -> {t['exit']:>8,.2f}  {t['return_pct']:>+6.2f}%  ({t['reason']})")
    return 0


def cmd_cycle(a):
    from psx_app import db, autopilot
    db.init()
    print(json.dumps(autopilot.run_cycle(a.profile_id, force=True), indent=2, default=str))


def cmd_ieng(a):
    from psx_app import db, investing_engine as ie
    db.init()
    try:
        if a.action == "status":
            st = ie.status()
            print(f"Engine: {st['engine']} ({st['mode']}); Scrapling {st['scrapling_version'] or 'not installed'}; Python {st['python']}")
            print("HTTP mode:", "ok" if st["scrapling_http"]["ok"] else st["scrapling_http"]["reason"])
            print("Browser mode:", "ok" if st["scrapling_browser"]["ok"] else st["scrapling_browser"]["reason"])
        elif a.action == "test":
            print(ie.test(a.engine, a.mode)["message"])
        else:
            r = ie.update([x for x in (a.symbols or "").replace(",", " ").split() if x] or None)
            print(r["message"])
            for s, e in r["failed"].items():
                print(f"  {s}: {e}")
            return 0 if r["ok"] else 1
    except ValueError as e:
        print("Investing.com engine:", e)
        return 1


def cmd_nccpl(a):
    from psx_app import db, nccpl
    db.init()
    try:
        if a.action == "parse":
            text = Path(a.file).read_text(encoding="utf-8-sig", errors="ignore")
            parsed = nccpl.parse_xml(text) if a.file.lower().endswith(".xml") or text.lstrip().startswith("<?xml") else nccpl.parse_page(text)
            print(f"date {parsed['date']}; rows read per table: {parsed['tables'] or 'none'}; futures left out: {parsed['futures']}")
            for note in parsed["notes"]:
                print("  note:", note)
            for key in ("var", "flows", "mfs", "settle"):
                for r in parsed[key][:3]:
                    print(f"  {key}", r)
            return 0
        if a.action == "inbox":
            r = nccpl.run_inbox(quiet=0, force=True)
            print(f"Folder {nccpl.inbox_dir()}: {r['read']} file(s) read, {r['failed']} could not be read")
            for m in r["messages"]:
                print("  ", m)
            return 0 if not r["failed"] else 1
        if a.action == "status":
            st = nccpl.status()
            ib = st["inbox"]
            print(f"XML folder: {ib['dir']} (newest file: {ib['newest'] or 'none'}; last read: {', '.join(ib['done'][:1]) or 'none'})")
            print(f"Engine: {st['engine']} ({st['mode']}); daily save {'on' if st['daily'] else 'off'}")
            print("Scrapling HTTP mode:", "ok" if st["scrapling_http"]["ok"] else st["scrapling_http"]["reason"])
            s = st["summary"]
            print(f"VaR: {s['var_stocks']} stocks on {s['var_date']} ({s['var_days']} days saved); flows: {s['flow_date']} ({s['flow_days']} days saved); "
                  f"financing: {s['mfs_date']}; settlement: {s['settle_date']}")
            ds = st["daily_state"]
            if st["daily"]:
                print(f"Daily saver: day {ds['day']}, {'done' if ds['done'] else 'gave up' if ds['gave_up'] else 'waiting'}, tries {ds['tries']}, next try {ds['next_at'] or '-'}")
            if st["last"]:
                print("Last fetch:", st["last"]["message"])
            return 0
        rec = nccpl.fetch_all(engine=a.engine, mode=a.mode, progress=lambda i, n, name: print(f"reading {name} ({i + 1}/{n})"))
        print(rec["message"])
        for d in rec["done"]:
            print(f"  {d['page']}: {d['kb']} KB, date {d['date']}, rows per table {d['tables'] or 'none'}, raw page saved at {d['raw']}")
            for note in d["notes"]:
                print("    note:", note)
        return 0 if rec["ok"] else 1
    except ValueError as e:
        print("NCCPL:", e)
        return 1


def cmd_lab(a):
    from psx_app import db, dayscore
    db.init()
    try:
        if a.action == "stock":
            r = dayscore.stock_detail(a.symbols.split()[0] if a.symbols.split() else "", a.min_score)
            row = r["row"]
            print(f"{row['symbol']}: {row['status']} - {row['reason']}")
            t = row.get("today")
            if t and t.get("score") is not None:
                print(f"Score today {t['score']} ({t['verdict']}), {'can be bought' if t['eligible'] else 'cannot be bought: ' + '; '.join(t['why_not'])}")
                print("  " + ", ".join(f"{k} {v}" for k, v in t["parts"].items()))
            for tr in r["trades"][:15]:
                print(f"  {tr['signal_date']} -> {tr['entry_date']}..{tr['exit_date']}  {tr['net_pct']:+.2f}%  {tr['reason']}  score {tr['score']}")
            return 0
        rep = dayscore.run_report({"tiers": [x.strip() for x in a.tiers.split(",") if x.strip()], "min_score": a.min_score, "limit": a.limit,
                                   "symbols": a.symbols}, lambda k, n, s: print(f"\r{k + 1}/{n} {s}      ", end="", flush=True))
    except ValueError as e:
        print("Score Lab:", e)
        return 1
    print(f"\n{rep['stocks']} stocks in {rep['seconds']} s: {rep['counts']}")
    for b in rep["buckets"]:
        print(f"  score {b['from']}-{b['to']}: {b['all']['n']} trades, win {b['all']['win_rate']}%, avg net {b['all']['avg_net']}%")
    print(f"  any day (no signal): {rep['baseline']['all']['n']} trades, win {rep['baseline']['all']['win_rate']}%, avg net {rep['baseline']['all']['avg_net']}%")
    print("  persistence:", rep["persistence"])
    for r in [x for x in rep["rows"] if x["status"] == "fits"][:30]:
        print(f"  FITS {r['symbol']:<8} test: {r['test']['n']} trades, win {r['test']['win_rate']}%, avg net {r['test']['avg_net']}%")
    return 0


def cmd_password(a):
    import getpass
    from werkzeug.security import generate_password_hash
    from psx_app import db
    db.init()
    pw = getpass.getpass("New dashboard password: ")
    if len(pw) < 6:
        print("Use at least 6 characters.")
        return 1
    db.set_kv("password_hash", generate_password_hash(pw))
    print("Password updated.")


def cmd_serve(a):
    import logging
    from psx_app import web, scheduler, config, instance
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
    try:
        instance.acquire()
    except instance.AlreadyRunning as e:
        print("\nNOT STARTED: " + str(e))
        return 1
    app = web.create_app()
    scheduler.start()
    mode = "DEMO (synthetic data)" if config.demo_mode() else "LIVE"
    print(f"PSX Smart Advisor [{mode}] on http://{a.host}:{a.port}  (Ctrl+C to stop)")
    if a.host not in ("127.0.0.1", "localhost"):
        print("NOTE: reachable from other devices. Use a strong password; do not expose it to the internet without HTTPS or a VPN.")
    if a.prod:
        try:
            from waitress import serve
        except ImportError:
            print("waitress is not installed (pip install waitress); falling back to the Flask server.")
        else:
            serve(app, host=a.host, port=a.port, threads=8)
            return
    app.run(host=a.host, port=a.port, debug=False, use_reloader=False, threaded=True)


def main():
    ap = argparse.ArgumentParser(description="PSX Smart Advisor CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)
    d = sub.add_parser("discover"); d.add_argument("--islamic", action="store_true"); d.add_argument("--refresh", action="store_true"); d.set_defaults(fn=cmd_discover)
    sub.add_parser("check").set_defaults(fn=cmd_check)
    sub.add_parser("selftest").set_defaults(fn=cmd_selftest)
    p = sub.add_parser("parse-file"); p.add_argument("file"); p.set_defaults(fn=cmd_parse)
    s = sub.add_parser("signal"); s.add_argument("symbol"); s.set_defaults(fn=cmd_signal)
    bt = sub.add_parser("backtest"); bt.add_argument("symbol", nargs="?"); bt.add_argument("--all", action="store_true")
    bt.add_argument("--strategy", choices=("trend", "consensus"), default="trend")
    bt.add_argument("--cash", type=float, default=1_000_000.0); bt.add_argument("--max-profit", type=float, default=20.0)
    bt.add_argument("--max-loss", type=float, default=10.0); bt.add_argument("--trail", type=float, default=3.0)
    bt.add_argument("--fee-bps", type=float, default=None); bt.add_argument("--min-vol", type=int, default=10000)
    bt.add_argument("--top", type=int, default=20); bt.add_argument("--json", action="store_true"); bt.set_defaults(fn=cmd_backtest)
    r = sub.add_parser("run-cycle"); r.add_argument("profile_id", type=int); r.set_defaults(fn=cmd_cycle)
    sub.add_parser("set-password").set_defaults(fn=cmd_password)
    lb = sub.add_parser("score-lab", help="test the daily short-term score on stored history (nothing trades)")
    lb.add_argument("action", choices=["run", "stock"]); lb.add_argument("--tiers", default="HIGH"); lb.add_argument("--min-score", dest="min_score", type=float, default=60.0)
    lb.add_argument("--limit", type=int, default=600); lb.add_argument("--symbols", default="", help="run: only these; stock: the symbol"); lb.set_defaults(fn=cmd_lab)
    nc = sub.add_parser("nccpl", help="read the XML inbox, fetch (with Scrapling by default), parse or show the NCCPL market data (VaR, investor flows, financing, settlement)")
    nc.add_argument("action", choices=["fetch", "status", "parse", "inbox"]); nc.add_argument("--engine", choices=["builtin", "scrapling"]); nc.add_argument("--mode", choices=["http", "browser"])
    nc.add_argument("--file", default="", help="parse: a saved page or an XML file, e.g. data/nccpl_raw/market.html"); nc.set_defaults(fn=cmd_nccpl)
    ie = sub.add_parser("investing-engine", help="status, test or update Investing.com signals with the built-in or Scrapling engine")
    ie.add_argument("action", choices=["status", "test", "update"]); ie.add_argument("--engine", choices=["builtin", "scrapling"]); ie.add_argument("--mode", choices=["http", "browser"])
    ie.add_argument("--symbols", default="", help="update only; blank = stocks you hold or watch"); ie.set_defaults(fn=cmd_ieng)
    v = sub.add_parser("serve"); v.add_argument("--host", default=os.environ.get("PSX_HOST", "127.0.0.1"))
    v.add_argument("--port", type=int, default=int(os.environ.get("PSX_PORT", "5000")))
    v.add_argument("--prod", action="store_true", help="use the waitress production server"); v.set_defaults(fn=cmd_serve)
    a = ap.parse_args()
    sys.exit(a.fn(a) or 0)


if __name__ == "__main__":
    main()
