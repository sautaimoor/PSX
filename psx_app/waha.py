"""WhatsApp notifications through a self-hosted WAHA server (POST /api/sendText)."""
import re
import requests
from . import db, trading, signals, xmlstore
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


def targets():
    """Chat ids that receive messages: your own number and/or the group."""
    s = db.all_settings()
    out = []
    if s["waha_number"]:
        out.append(normalize_number(s["waha_number"]) + "@c.us")
    if s.get("waha_group_id"):
        out.append(check_group_id(s["waha_group_id"]))
    return out


def configured():
    s = db.all_settings()
    return bool(s["waha_url"] and (s["waha_number"] or s.get("waha_group_id")))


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
        raise WahaError(f"Could not reach WAHA at {s['waha_url']}: {e}")
    if r.status_code >= 300:
        raise WahaError(f"WAHA returned HTTP {r.status_code}: {r.text[:200]}")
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


def send_text(text):
    s = db.all_settings()
    if not (s["waha_url"] and (s["waha_number"] or s.get("waha_group_id"))):
        raise WahaError("WAHA URL and a WhatsApp number or group are not configured")
    url = s["waha_url"].rstrip("/") + "/api/sendText"
    headers = {"Content-Type": "application/json"}
    if s["waha_api_key"]:
        headers["X-Api-Key"] = s["waha_api_key"]
    chunks = _chunks(text)
    errors = []
    for chat_id in targets():
        for ch in chunks:
            try:
                r = requests.post(url, json={"session": s["waha_session"] or "default", "chatId": chat_id, "text": ch},
                                  headers=headers, timeout=20)
            except requests.RequestException as e:
                raise WahaError(f"Could not reach WAHA at {s['waha_url']}: {e}")
            if r.status_code >= 300:
                where = "the group" if chat_id.endswith("@g.us") else "your number"
                errors.append(f"{where}: HTTP {r.status_code} {r.text[:150]}")
                break
    if errors:
        raise WahaError("WAHA could not deliver to " + "; ".join(errors))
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
