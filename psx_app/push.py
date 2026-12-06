"""Phone push notifications through Firebase Cloud Messaging (FCM, HTTP v1).

The mobile app registers its FCM token and the profile(s) it is logged in with. Every minute the scheduler asks this module to look at the
notification feed (the same one /notifications gives): each new buy or sell of a profile, each autopilot or guardrail action, price alerts, and
system warnings. A message goes only to the phones registered for that profile (a price alert only to the phone that set it; a system warning
to every phone). Nothing here trades.

It needs a Firebase project of your own: put its service-account key at data/firebase-service-account.json (Firebase console > Project settings >
Service accounts > Generate new private key). The key is a secret: it stays on this PC and is never shown by the app. The sender talks only to
oauth2.googleapis.com and fcm.googleapis.com, and needs the `cryptography` package (pip install cryptography).
"""
import base64
import json
import logging
import re
import threading
import time
from datetime import timedelta

import requests

from . import config, db
from .util import iso, now_pkt, parse_iso

log = logging.getLogger("psx.push")
CRED_FILE = "firebase-service-account.json"
MAX_AGE_HOURS = 3                 # an alert older than this is not worth a buzz any more
MAX_PER_DEVICE = 5                # at most this many messages to one phone in one pass; the rest become one "N more" message
SCOPE = "https://www.googleapis.com/auth/firebase.messaging"
TOKEN_RE = re.compile(r"^[A-Za-z0-9_:\-\.=]{20,4096}$")
_lock = threading.Lock()
_tok = {"value": None, "exp": 0.0}


class PushError(Exception):
    """Could not talk to Google (credentials, network): worth trying again later."""


# ---------------- credentials and token ----------------
def cred_path():
    return config.DATA_DIR / CRED_FILE


def load_credentials():
    """The service-account key as a dict, or None when it is missing or not a service-account key."""
    p = cred_path()
    try:
        c = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(c, dict) or c.get("type") != "service_account" or not all(c.get(k) for k in ("project_id", "client_email", "private_key")):
        return None
    return c


def _b64(b):
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _sign_jwt(cred, now):
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding
    head = _b64(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
    claim = _b64(json.dumps({"iss": cred["client_email"], "scope": SCOPE, "aud": "https://oauth2.googleapis.com/token", "iat": int(now), "exp": int(now) + 3300}).encode())
    key = serialization.load_pem_private_key(cred["private_key"].encode(), password=None)
    sig = key.sign(f"{head}.{claim}".encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{head}.{claim}.{_b64(sig)}"


def access_token(cred=None):
    """OAuth token for FCM, kept for about 55 minutes."""
    now = time.time()
    if _tok["value"] and _tok["exp"] > now + 60:
        return _tok["value"]
    cred = cred or load_credentials()
    if not cred:
        raise PushError("The Firebase service-account key is missing (data/firebase-service-account.json)")
    try:
        assertion = _sign_jwt(cred, now)
    except ImportError:
        raise PushError("The cryptography package is not installed (pip install cryptography)")
    except Exception as e:
        raise PushError(f"The service-account key could not be used: {type(e).__name__}")
    try:
        r = requests.post("https://oauth2.googleapis.com/token", data={"grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer", "assertion": assertion}, timeout=20)
    except requests.RequestException as e:
        raise PushError(f"Could not reach Google: {type(e).__name__}")
    if r.status_code != 200:
        raise PushError(f"Google refused the key (HTTP {r.status_code})")
    j = r.json()
    _tok.update(value=j["access_token"], exp=now + int(j.get("expires_in", 3600)))
    return _tok["value"]


# ---------------- phones ----------------
def _profiles_of(row):
    if row["profiles"] in (None, ""):
        return None
    try:
        return [int(x) for x in json.loads(row["profiles"])]
    except (ValueError, TypeError):
        return None


def register(token_id, b):
    """A phone says: send my alerts. fcm_token is Firebase's token; profile_ids lists the profile(s) logged in on the phone (missing or empty = all)."""
    tok = str(b.get("fcm_token") or "").strip()
    if not TOKEN_RE.match(tok):
        raise ValueError("fcm_token is missing or not a Firebase token")
    ids = b.get("profile_ids")
    if ids is None and b.get("profile_id") is not None:
        ids = [b.get("profile_id")]
    prof = None
    if ids:
        if not isinstance(ids, list):
            raise ValueError("profile_ids must be a list of profile ids")
        known = {p["id"] for p in db.rows("SELECT id FROM profiles")}
        try:
            prof = sorted({int(i) for i in ids})
        except (TypeError, ValueError):
            raise ValueError("profile_ids must be whole numbers")
        bad = [i for i in prof if i not in known]
        if bad:
            raise ValueError(f"Unknown profile id: {bad[0]}")
    platform = str(b.get("platform") or "android").lower()
    if platform not in ("android", "ios", "web"):
        raise ValueError("platform must be android, ios or web")
    name = re.sub(r"[^\w .\-]", "", str(b.get("name") or ""))[:60]
    with db.tx() as c:
        c.execute("INSERT INTO push_devices(token_id,fcm_token,profiles,platform,name,created,last_seen) VALUES(?,?,?,?,?,?,?) "
                  "ON CONFLICT(fcm_token) DO UPDATE SET token_id=excluded.token_id, profiles=excluded.profiles, platform=excluded.platform, "
                  "name=excluded.name, last_seen=excluded.last_seen, fails=0",
                  (token_id, tok, json.dumps(prof) if prof else None, platform, name, iso(), iso()))
    return {"registered": True, "profile_ids": prof, "platform": platform, "push_ready": ready()[0], "note": ready()[1]}


def unregister(token_id, b):
    tok = str(b.get("fcm_token") or "").strip()
    if not tok:
        raise ValueError("fcm_token is required")
    with db.tx() as c:
        n = c.execute("DELETE FROM push_devices WHERE fcm_token=? AND token_id=?", (tok, token_id)).rowcount
    return {"unregistered": bool(n)}


def ready():
    """(ok, why not)."""
    if not db.get_setting("push_enabled"):
        return False, "Push is switched off in the app's settings"
    if not load_credentials():
        return False, "The server has no Firebase key yet (data/firebase-service-account.json), so no push can be sent"
    return True, ""


# ---------------- what goes to whom ----------------
def _wants(dev, item):
    if item.get("type") == "pricealert":
        return dev["token_id"] == item.get("token_id")             # a price alert belongs to the phone that set it
    pid = item.get("profile_id")
    if not pid:
        return True                                                # system warnings go to every phone
    prof = _profiles_of(dev)
    return prof is None or pid in prof


def message_for(item):
    title = item.get("title") or "PSX Advisor"
    if item.get("profile") and item.get("type") != "pricealert":
        title = f"{item['profile']}: {title}"
    body = " | ".join(str(x) for x in (item.get("body") or [])[:3])[:300]
    data = {"id": str(item["id"]), "type": str(item.get("type") or ""), "level": str(item.get("level") or ""), "profile_id": str(item.get("profile_id") or ""),
            "symbol": str(item.get("symbol") or (item["trades"][0]["symbol"] if item.get("trades") else ""))}
    return {"title": title[:120], "body": body or title[:120], "data": data}


def _send(cred, token, msg):
    """One FCM message. Returns 'ok', 'gone' (the token is dead: forget the phone) or 'error: why'. Raises PushError on credentials or network trouble."""
    url = f"https://fcm.googleapis.com/v1/projects/{cred['project_id']}/messages:send"
    payload = {"message": {"token": token, "notification": {"title": msg["title"], "body": msg["body"]}, "data": msg["data"],
                           "android": {"priority": "HIGH", "notification": {"channel_id": "psx_alerts"}}}}
    try:
        r = requests.post(url, json=payload, headers={"Authorization": "Bearer " + access_token(cred)}, timeout=20)
    except requests.RequestException as e:
        raise PushError(f"Could not reach Google: {type(e).__name__}")
    if r.status_code == 200:
        return "ok"
    if r.status_code in (401, 403):
        _tok["value"] = None
        raise PushError(f"Google refused the request (HTTP {r.status_code}): check the key and that Firebase Cloud Messaging is enabled")
    try:
        err = r.json().get("error", {})
    except ValueError:
        err = {}
    code = str(err.get("status") or "")
    if r.status_code == 404 or code in ("UNREGISTERED", "NOT_FOUND"):
        return "gone"
    if r.status_code == 400 and code == "INVALID_ARGUMENT":
        return "gone"                                              # a malformed or foreign token will never work
    return f"error: HTTP {r.status_code} {code}".strip()


def _deliver(cred, dev, msgs):
    """Send msgs to one phone; returns (sent, outcome)."""
    sent, outcome = 0, "ok"
    for m in msgs:
        out = _send(cred, dev["fcm_token"], m)
        if out == "ok":
            sent += 1
            continue
        outcome = out
        break
    with db.tx() as c:
        if outcome == "gone":
            c.execute("DELETE FROM push_devices WHERE id=?", (dev["id"],))
        elif outcome == "ok":
            c.execute("UPDATE push_devices SET last_ok=?, last_error=NULL, fails=0 WHERE id=?", (iso(), dev["id"]))
        else:
            c.execute("UPDATE push_devices SET last_error=?, fails=fails+1 WHERE id=?", (outcome[:200], dev["id"]))
    return sent, outcome


def _top_event_id():
    r = db.row("SELECT MAX(id) m FROM events")
    return (r["m"] or 0) if r else 0


def dispatch(now=None):
    """Send what is new since the last pass. Safe to call every minute. Returns a small report (also kept for the status screen)."""
    from . import mobile
    if not _lock.acquire(blocking=False):
        return {"skipped": "busy"}
    try:
        now = now or now_pkt()
        cur = db.get_kv("push_cursor", None)
        if cur is None:                                            # first run: start from now, never replay history
            db.set_kv("push_cursor", _top_event_id())
            return {"started": True}
        ok, why = ready()
        devs = db.rows("SELECT * FROM push_devices")
        feed = mobile.notifications(None, after=int(cur), limit=100, token_id="any")
        items = feed["notifications"]
        if not ok or not devs or not items:
            if items or feed["cursor"] > int(cur):
                db.set_kv("push_cursor", max(int(cur), feed["cursor"]))
            return {"sent": 0, "waiting": 0, "why": why or ("no phone registered" if not devs and items else "")}
        cutoff = now - timedelta(hours=MAX_AGE_HOURS)
        fresh = []
        for it in items:
            try:
                if parse_iso(it["ts"]) >= cutoff:
                    fresh.append(it)
            except (TypeError, ValueError):
                fresh.append(it)
        cred = load_credentials()
        sent = failed = transport = 0
        err = None
        for dev in devs:
            mine = [it for it in fresh if _wants(dev, it)]
            if not mine:
                continue
            msgs = [message_for(it) for it in mine]
            if len(msgs) > MAX_PER_DEVICE:
                extra = len(msgs) - (MAX_PER_DEVICE - 1)
                msgs = msgs[:MAX_PER_DEVICE - 1] + [{"title": f"{extra} more updates", "body": "Open the app to see them", "data": {"id": str(mine[-1]["id"]), "type": "summary", "level": "trade", "profile_id": "", "symbol": ""}}]
            try:
                n, out = _deliver(cred, dev, msgs)
            except PushError as e:
                transport += 1
                err = str(e)
                continue
            sent += n
            if out not in ("ok", "gone"):
                failed += 1
                err = out
        report = {"at": iso(now), "sent": sent, "items": len(fresh), "devices": len(devs), "failed": failed, "error": err}
        if transport and not sent and transport == len([d for d in devs if any(_wants(d, it) for it in fresh)]):
            report["retry"] = True                                 # nothing got through: keep the cursor, try again next minute (until the alerts get too old)
            db.set_kv("push_last", report)
            return report
        db.set_kv("push_cursor", feed["cursor"])
        db.set_kv("push_last", report)
        if sent:
            log.info("push: %d message(s) to %d phone(s)", sent, len(devs))
        return report
    finally:
        _lock.release()


def send_test(profile_id=None):
    """A test message to every phone registered for the profile (or to all phones). Returns how many were sent."""
    ok, why = ready()
    if not ok:
        raise ValueError(why)
    cred = load_credentials()
    devs = [d for d in db.rows("SELECT * FROM push_devices") if profile_id is None or _profiles_of(d) is None or int(profile_id) in _profiles_of(d)]
    if not devs:
        raise ValueError("No phone is registered for that profile yet. Open the mobile app and log in so it registers.")
    msg = {"title": "PSX Advisor test", "body": "Push notifications are working on this phone.", "data": {"id": "0", "type": "test", "level": "info", "profile_id": "", "symbol": ""}}
    sent, bad = 0, []
    for d in devs:
        try:
            n, out = _deliver(cred, d, [msg])
        except PushError as e:
            raise ValueError(str(e))
        sent += n
        if out != "ok":
            bad.append(out)
    return {"sent": sent, "phones": len(devs), "problems": bad}


def status():
    ok, why = ready()
    cred = load_credentials()
    devs = [{"id": d["id"], "name": d["name"] or "(unnamed)", "platform": d["platform"], "profiles": _profiles_of(d), "token_id": d["token_id"],
             "registered": d["created"], "last_ok": d["last_ok"], "last_error": d["last_error"]} for d in db.rows("SELECT * FROM push_devices ORDER BY id")]
    names = {p["id"]: p["name"] for p in db.rows("SELECT id,name FROM profiles")}
    for d in devs:
        d["profile_names"] = "all profiles" if d["profiles"] is None else ", ".join(names.get(i, f"#{i}") for i in d["profiles"])
    return {"enabled": bool(db.get_setting("push_enabled")), "ready": ok, "why": why, "has_key": bool(cred), "project": cred["project_id"] if cred else None,
            "key_file": str(cred_path()), "devices": devs, "last": db.get_kv("push_last", None)}
