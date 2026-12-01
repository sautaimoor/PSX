"""WhatsApp notifications through a self-hosted WAHA server (POST /api/sendText)."""
import re
import requests
from . import db, trading, signals, xmlstore, health
from .util import iso, now_pkt


class WahaError(Exception):
    pass


def normalize_number(raw):
    """03001234567 / +92 300 1234567 / 923001234567@c.us -> 923001234567"""
    d = re.sub(r"\D", "", (raw or "").split("@")[0])
    if d.startswith("0092"):
        d = d[2:]
    if d.startswith("0"):
        d = "92" + d[1:]
    if not 10 <= len(d) <= 15:
        raise WahaError("Enter the WhatsApp number with country code, e.g. 923001234567")
    return d


GROUP_RE = re.compile(r"^\d{5,25}(-\d{1,20})?@g\.us$")
INVITE_RE = re.compile(r"(?:https?://)?chat\.whatsapp\.com/(?:invite/)?([A-Za-z0-9]{10,40})")


def invite_code(raw):
    """Accepts the full invite link or the bare code. Returns the code."""
    raw = (raw or "").strip()
    m = INVITE_RE.search(raw)
    if m:
        return m.group(1)
    if re.fullmatch(r"[A-Za-z0-9]{10,40}", raw):
        return raw
    raise WahaError("That does not look like a WhatsApp group invite link (https://chat.whatsapp.com/...)")


def check_group_id(gid):
    gid = (gid or "").strip()
    if not GROUP_RE.match(gid):
        raise WahaError("Group id must look like 120363012345678901@g.us")
    return gid


MAX_RECIPIENTS = 20


def _clean(r):
    """One stored recipient: {id, kind, label, enabled}. Returns None for anything malformed."""
    if not isinstance(r, dict):
        return None
    rid = str(r.get("id") or "")
    if GROUP_RE.match(rid):
        kind = "group"
    elif re.fullmatch(r"\d{10,15}@c\.us", rid):
        kind = "number"
    else:
        return None
    return {"id": rid, "kind": kind, "label": str(r.get("label") or "")[:60], "enabled": bool(r.get("enabled", True))}


def _save(lst):
    db.set_setting("waha_recipients", lst)


def recipients():
    """Everyone messages can go to. Each entry can be switched off (kept in the list but skipped) or removed.
    The single number / group fields of older versions are folded into this list the first time it is read."""
    stored = db.get_setting("waha_recipients")
    lst = [c for c in (_clean(r) for r in (stored if isinstance(stored, list) else [])) if c]
    s = db.all_settings()
    legacy = False
    for key, kind in (("waha_number", "number"), ("waha_group_id", "group")):
        raw = s.get(key)
        if not raw:
            continue
        legacy = True
        try:
            rid = normalize_number(raw) + "@c.us" if kind == "number" else check_group_id(raw)
        except WahaError:
            rid = None
        if rid and not any(r["id"] == rid for r in lst):
            lst.append({"id": rid, "kind": kind, "enabled": True,
                        "label": (s.get("waha_group_name") or "") if kind == "group" else "My number"})
        db.set_setting(key, "")
    if legacy:
        db.set_setting("waha_group_name", "")
        _save(lst)
    return lst


def add_recipient(raw, label=""):
    """Add a WhatsApp number (03001234567, +92 300 1234567 ...) or a group id (...@g.us). Adding an existing one just
    switches it back on."""
    raw = (raw or "").strip()
    rid = check_group_id(raw) if GROUP_RE.match(raw) else normalize_number(raw) + "@c.us"
    lst = recipients()
    cur = next((r for r in lst if r["id"] == rid), None)
    if cur:
        cur["enabled"] = True
        if label:
            cur["label"] = label[:60]
    else:
        if len(lst) >= MAX_RECIPIENTS:
            raise WahaError(f"At most {MAX_RECIPIENTS} recipients. Remove one first")
        cur = {"id": rid, "kind": "group" if rid.endswith("@g.us") else "number", "enabled": True, "label": (label or "")[:60]}
        lst.append(cur)
    _save(lst)
    return cur


def set_recipient_enabled(rid, enabled):
    lst = recipients()
    r = next((x for x in lst if x["id"] == rid), None)
    if not r:
        raise WahaError("That recipient is not in the list")
    r["enabled"] = bool(enabled)
    _save(lst)
    return r


def remove_recipient(rid):
    lst = recipients()
    new = [x for x in lst if x["id"] != rid]
    if len(new) == len(lst):
        raise WahaError("That recipient is not in the list")
    _save(new)
    return next(x for x in lst if x["id"] == rid)


def targets():
    """Chat ids that receive messages: only the recipients that are switched on."""
    seen, out = set(), []
    for r in recipients():
        if r["enabled"] and r["id"] not in seen:
            seen.add(r["id"])
            out.append(r["id"])
    return out


def configured():
    return bool(db.all_settings()["waha_url"] and targets())


def _call(method, path, **kw):
    s = db.all_settings()
    if not s["waha_url"]:
        raise WahaError("WAHA URL is not configured")
    headers = {"Content-Type": "application/json"}
    if s["waha_api_key"]:
        headers["X-Api-Key"] = s["waha_api_key"]
    sess = s["waha_session"] or "default"
    url = s["waha_url"].rstrip("/") + path.replace("{session}", requests.utils.quote(sess, safe=""))
    try:
        r = requests.request(method, url, headers=headers, timeout=25, **kw)
    except requests.RequestException as e:
        health.fail("waha", f"Could not reach WAHA at {s['waha_url']}: {e}")
        raise WahaError(f"Could not reach WAHA at {s['waha_url']}: {e}")
    if r.status_code >= 300:
        health.fail("waha", f"WAHA returned HTTP {r.status_code}: {r.text[:120]}")
        raise WahaError(f"WAHA returned HTTP {r.status_code}: {r.text[:200]}")
    health.ok("waha")
    try:
        return r.json()
    except ValueError:
        return {}


def _gid(obj):
    """Group id from the different shapes WAHA engines return."""
    if isinstance(obj, dict):
        v = obj.get("id")
        if isinstance(v, dict):
            v = v.get("_serialized")
        if isinstance(v, str) and GROUP_RE.match(v):
            return v
    return None


def list_groups():
    data = _call("GET", "/api/{session}/groups", params={"exclude": "participants"})
    items = data if isinstance(data, list) else (list(data.values()) if isinstance(data, dict) else [])
    out = []
    for g in items:
        gid = _gid(g)
        if gid:
            out.append({"id": gid, "name": g.get("subject") or g.get("name") or ""})
    return sorted(out, key=lambda x: x["name"].lower())


def resolve_invite(raw):
    """Find the group id for an invite link WITHOUT joining: ask WAHA for the invite's info, then match it
    against the groups this WhatsApp account is already in. Returns {id, name, member, ...}."""
    code = invite_code(raw)
    info = {}
    try:
        info = _call("GET", "/api/{session}/groups/join-info", params={"code": code}) or {}
    except WahaError as e:
        info = {"_error": str(e)}
    name = info.get("subject") or info.get("name") or (info.get("groupInfo") or {}).get("subject") if isinstance(info, dict) else None
    gid = _gid(info) or _gid(info.get("groupInfo") or {}) if isinstance(info, dict) else None
    member = None
    try:
        groups = list_groups()
    except WahaError:
        groups = []
    if gid:
        member = any(g["id"] == gid for g in groups) if groups else None
    elif name:
        same = [g for g in groups if g["name"].strip().lower() == name.strip().lower()]
        if len(same) == 1:
            gid, member = same[0]["id"], True
    return {"code": code, "id": gid, "name": name or "", "member": member, "groups": groups,
            "error": info.get("_error") if isinstance(info, dict) else None}


def join_group(raw):
    code = invite_code(raw)
    data = _call("POST", "/api/{session}/groups/join", json={"code": code})
    gid = _gid(data) if isinstance(data, dict) else None
    if not gid:
        raise WahaError("Joined, but WAHA did not return the group id. Use 'Load my groups' and pick it.")
    return gid


def send_text(text, only=None):
    """Send to every enabled recipient, or just to `only` (a chat id from the list, even if switched off: used by the
    per-recipient Test button)."""
    s = db.all_settings()
    if only:
        names = {r["id"]: r for r in recipients()}
        if only not in names:
            raise WahaError("That recipient is not in the list")
        chat_ids = [only]
    else:
        names = {r["id"]: r for r in recipients()}
        chat_ids = targets()
    if not (s["waha_url"] and chat_ids):
        raise WahaError("WAHA URL and at least one switched-on WhatsApp number or group are needed")
    url = s["waha_url"].rstrip("/") + "/api/sendText"
    headers = {"Content-Type": "application/json"}
    if s["waha_api_key"]:
        headers["X-Api-Key"] = s["waha_api_key"]
    chunks = _chunks(text)
    errors = []
    for chat_id in chat_ids:
        for ch in chunks:
            try:
                r = requests.post(url, json={"session": s["waha_session"] or "default", "chatId": chat_id, "text": ch},
                                  headers=headers, timeout=20)
            except requests.RequestException as e:
                health.fail("waha", f"Could not reach WAHA at {s['waha_url']}: {e}")
                raise WahaError(f"Could not reach WAHA at {s['waha_url']}: {e}")
            if r.status_code >= 300:
                rec = names.get(chat_id) or {}
                where = rec.get("label") or ("the group" if chat_id.endswith("@g.us") else chat_id.split("@")[0])
                errors.append(f"{where}: HTTP {r.status_code} {r.text[:150]}")
                break
    if errors:
        health.fail("waha", "WAHA could not deliver to " + "; ".join(errors))
        raise WahaError("WAHA could not deliver to " + "; ".join(errors))
    health.ok("waha")
    return len(chunks)


def _chunks(text, size=3500):
    if len(text) <= size:
        return [text]
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > size and cur:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur:
        out.append(cur)
    return out


def _pkr(x):
    return f"PKR {x:,.2f}"


def build_message(pid, kind="cycle", actions=None):
    pf = trading.portfolio(pid)
    sc, p = pf["scorecard"], pf["profile"]
    title = {"cycle": "Autopilot update", "manual": "Portfolio snapshot", "review": "Long-term review"}.get(kind, "Update")
    lines = [f"*PSX Advisor - {title}*", f"Profile: *{p['name']}*  ({now_pkt().strftime('%d %b %Y %H:%M')} PKT)", "",
             f"Total invested: {_pkr(sc['total_invested'])}",
             f"Portfolio value: {_pkr(sc['market_value'])}",
             f"Net P/L (open): {_pkr(sc['net_unrealized'])} ({sc['net_unrealized_pct']:+.2f}%)",
             f"Available cash: {_pkr(sc['available_cash'])}"]
    if kind == "review":
        lines += [f"Since start ({_pkr(sc['start_cash'])}): {_pkr(sc['overall_pl'])} ({sc['overall_pl_pct']:+.2f}%)",
                  f"Realized P/L: {_pkr(sc['realized'])}   Fees paid: {_pkr(sc['fees'])}"]
    if actions:
        lines += ["", "*Actions this cycle*"] + [f"- {a}" for a in actions]
    lines += ["", f"*Holdings ({len(pf['holdings'])})*"]
    if not pf["holdings"]:
        lines.append("No open positions.")
    for h in pf["holdings"]:
        news, _ = xmlstore.load_news(h["symbol"])
        src = "" if h["signal_source"] in ("investing", "demo") else " (computed)"
        lines.append(f"*{h['symbol']}*  {_pkr(h['price'])}  P/L {h['pl']:+,.2f} ({h['pl_pct']:+.2f}%)")
        lines.append(f"  RSI {h['rsi'] if h['rsi'] is not None else '-'} | MACD {h['macd'] if h['macd'] is not None else '-'}"
                     f" | MA {h['ma_buy'] or 0} buy / {h['ma_sell'] or 0} sell | *{h['verdict'] or 'N/A'}*{src}")
        for n in news[:2]:
            lines.append(f"  - {n['title'][:110]}")
    lines += ["", "_Simulated money. Not investment advice._"]
    return "\n".join(lines)


def notify(pid, kind="cycle", actions=None):
    msg = build_message(pid, kind, actions)
    n = send_text(msg)
    with db.tx() as c:
        c.execute("UPDATE profiles SET last_wa=? WHERE id=?", (iso(), pid))
    return n
