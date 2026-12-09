"""One 60-second tick drives everything; due-times live in SQLite so restarts lose nothing."""
import logging
import threading
from apscheduler.schedulers.background import BackgroundScheduler
from . import db, universe, autopilot, market, config, health
from .util import iso
from .util import age_minutes

log = logging.getLogger("psx.scheduler")
_sched = None
_bg = threading.Lock()


def _bg_universe():
    try:
        universe.refresh_universe()
    except Exception as e:
        log.warning("universe refresh failed: %s", e)


_cycling = set()
_cycling_lock = threading.Lock()


def _dispatch_cycle(pid):
    with _cycling_lock:
        if pid in _cycling:
            return False
        _cycling.add(pid)

    def work():
        try:
            autopilot.run_cycle(pid)
            health.ok(f"autopilot:{pid}")
        except Exception as e:
            log.exception("autopilot cycle failed for profile %s", pid)
            health.fail(f"autopilot:{pid}", str(e) or type(e).__name__)
        finally:
            with _cycling_lock:
                _cycling.discard(pid)
    threading.Thread(target=work, daemon=True, name=f"cycle-{pid}").start()
    return True


def tick():
    if not _bg.acquire(blocking=False):
        return  # previous tick still running
    try:
        # daily discovery (background thread, never blocks the tick)
        last = age_minutes(db.get_kv("last_universe_at", None))
        empty = not db.row("SELECT 1 FROM companies LIMIT 1")
        if (empty or last is None or last > 20 * 60) and not universe.status().get("running"):
            threading.Thread(target=_bg_universe, daemon=True).start()
        # quotes while the market is open; index strip every 10 min when open, hourly when closed (and once at start-up)
        is_open = market.is_open()
        if is_open or not db.get_kv("last_quotes_at", None):
            universe.ensure_quotes()
        la = age_minutes(db.get_kv("last_macro_at", None))
        if la is None or la > (10 if is_open else 60):
            universe.refresh_macro()
            db.set_kv("last_macro_at", iso())
        try:
            from . import priceorders
            priceorders.run_checks()
        except Exception:
            log.exception("price orders")
        try:
            from . import pricealerts
            pricealerts.run_checks()
        except Exception:
            log.exception("price alerts")
        try:
            from . import watchalerts
            watchalerts.check()
        except Exception:
            log.exception("watchlist alerts")
        try:
            from . import ticket
            ticket.run_checks()
        except Exception:
            log.exception("stop and target checks")
        try:
            from . import history
            history.maybe_daily()
        except Exception:
            log.exception("history backfill")
        try:
            from . import dayscore
            dayscore.refresh_stale()
        except Exception:
            log.exception("score lab refresh")
        try:
            from . import horizon
            horizon.warm_fundamentals()
        except Exception:
            log.exception("horizon fundamentals")
        try:
            from . import nccpl
            nccpl.maybe_scan()
        except Exception:
            log.exception("nccpl inbox")
        try:
            from . import push
            push.dispatch()
        except Exception:
            log.exception("push")
        try:
            from . import nccpl
            nccpl.maybe_daily()
        except Exception:
            log.exception("nccpl daily")
        for pid in autopilot.due_profiles():      # each profile runs in its own thread, so a slow scan only delays itself
            _dispatch_cycle(pid)
        try:
            from . import gemini_trader
            gemini_trader.maybe_run()
        except Exception:
            log.exception("gemini trader")
        try:
            from .agents import watch
            watch.review_due()
        except Exception:
            log.exception("agent watch")
        try:
            from . import digest
            digest.maybe_send()
        except Exception:
            log.exception("day summary")
        for pid in autopilot.due_reviews():
            try:
                autopilot.run_review(pid)
            except Exception as e:
                db.log_event(pid, "whatsapp", f"Review send failed: {e}")
    except Exception:
        log.exception("tick failed")
    finally:
        _bg.release()


def start():
    global _sched
    if _sched:
        return _sched
    st = universe.status()
    if st.get("running"):      # a fresh process cannot still be running a refresh left over from a killed one
        universe._set_status(running=False, message="Previous refresh was interrupted; restarting it")
    _sched = BackgroundScheduler(timezone=config.TZ, job_defaults={"max_instances": 1, "coalesce": True})
    _sched.add_job(tick, "interval", seconds=60, id="tick")
    _sched.start()
    threading.Thread(target=tick, daemon=True).start()  # first pass right away
    return _sched


def stop():
    global _sched
    if _sched:
        _sched.shutdown(wait=False)
        _sched = None
