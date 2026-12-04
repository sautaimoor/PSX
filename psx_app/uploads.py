"""Media uploaded from a phone, kept in the Uploads folder, one sub-folder per mobile ID.

    Uploads/<mobile_id>/<date>-<time>_<random>_<name>.<ext>

A mobile ID is a short name the app chooses for the phone (letters, digits, - _ .). The first time a token uploads, the ID is
tied to that token, so one phone can never write into another phone's folder. If the app sends no ID, `token-<token id>` is used.
When a token has been revoked, a new token may take over its mobile ID (for example after reinstalling the app).

Only pictures, video and audio are accepted, the start of each file must match its extension, a file may be at most 25 MB, and one
phone may keep at most 500 MB and 5,000 files. Sending the same bytes twice does not make a second copy.
"""
import hashlib
import mimetypes
import os
import re
import secrets
from pathlib import Path
from . import config, db
from .util import iso, now_pkt

MOBILE_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{2,63}")
MAX_FILE_BYTES = 25 * 1024 * 1024
DEVICE_QUOTA_BYTES = 500 * 1024 * 1024
MAX_FILES_PER_DEVICE = 5000
CHUNK = 256 * 1024
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.\-]{0,150}")


class UploadError(ValueError):
    """A refused upload or lookup. `status` is the HTTP code the API answers with."""
    def __init__(self, msg, status=400):
        super().__init__(msg)
        self.status = status


# extension -> kind of file we expect at the start of the bytes
TYPES = {
    "jpg": "jpeg", "jpeg": "jpeg", "png": "png", "gif": "gif", "webp": "webp", "heic": "isobmff", "heif": "isobmff", "avif": "isobmff",
    "mp4": "isobmff", "m4v": "isobmff", "mov": "isobmff", "3gp": "isobmff", "m4a": "isobmff", "aac": "aac",
    "webm": "ebml", "mkv": "ebml", "mp3": "mp3", "wav": "wav", "ogg": "ogg", "oga": "ogg", "opus": "ogg", "flac": "flac",
}
EXTRA_MIME = {"heic": "image/heic", "heif": "image/heif", "avif": "image/avif", "m4a": "audio/mp4", "aac": "audio/aac", "mov": "video/quicktime",
              "3gp": "video/3gpp", "opus": "audio/ogg", "flac": "audio/flac", "webp": "image/webp", "mkv": "video/x-matroska"}


def root():
    return Path(config.BASE) / "Uploads"


def ensure():
    root().mkdir(parents=True, exist_ok=True)
    return root()


def _sniff_ok(kind, head):
    if kind == "jpeg":
        return head[:3] == b"\xff\xd8\xff"
    if kind == "png":
        return head[:8] == b"\x89PNG\r\n\x1a\n"
    if kind == "gif":
        return head[:6] in (b"GIF87a", b"GIF89a")
    if kind == "webp":
        return head[:4] == b"RIFF" and head[8:12] == b"WEBP"
    if kind == "isobmff":
        return head[4:8] == b"ftyp"
    if kind == "ebml":
        return head[:4] == b"\x1a\x45\xdf\xa3"
    if kind == "mp3":
        return head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0)
    if kind == "aac":
        return len(head) > 1 and head[0] == 0xFF and head[1] & 0xF0 == 0xF0 or head[:4] == b"ADIF"
    if kind == "wav":
        return head[:4] == b"RIFF" and head[8:12] == b"WAVE"
    if kind == "ogg":
        return head[:4] == b"OggS"
    if kind == "flac":
        return head[:4] == b"fLaC"
    return False


def _clean_name(original):
    """A safe file name from whatever the phone called the file: no folders, no odd characters, a known extension."""
    base = re.split(r"[\\/]", str(original or ""))[-1].strip()
    stem, dot, ext = base.rpartition(".")
    if not dot or not stem:
        stem, ext = base, ""
    ext = ext.lower()
    if ext not in TYPES:
        raise UploadError("File type not accepted. Send a picture, video or audio file: " + ", ".join(sorted(TYPES)))
    stem = re.sub(r"[^A-Za-z0-9_\-]+", "_", stem).strip("._-")[:60] or "file"
    return stem, ext


def check_mobile_id(mobile_id):
    mid = str(mobile_id or "").strip()
    if not MOBILE_ID_RE.fullmatch(mid) or ".." in mid or mid.endswith("."):
        raise UploadError("mobile_id must be 3-64 characters: letters, digits, dot, dash or underscore, starting with a letter or digit")
    return mid


def device_for(token, mobile_id=None, create=True):
    """The device (mobile ID) a token uploads as. Ties the ID to the token the first time."""
    tid = token["id"]
    row = db.row("SELECT * FROM mobile_devices WHERE token_id=?", (tid,))
    if row:
        if mobile_id and str(mobile_id).strip() != row["mobile_id"]:
            raise UploadError(f"This token is already linked to mobile ID {row['mobile_id']}. Use that ID, or make a new token for a different phone")
        return row
    if not create:
        return None
    mid = check_mobile_id(mobile_id) if mobile_id else f"token-{tid}"
    other = db.row("SELECT d.*, t.revoked FROM mobile_devices d LEFT JOIN api_tokens t ON t.id=d.token_id WHERE d.mobile_id=?", (mid,))
    if other and other["token_id"] != tid:
        if not other["revoked"] and other["revoked"] is not None:
            raise UploadError(f"The mobile ID {mid} is already used by another token. Choose a different ID", 409)
        with db.tx() as c:                                         # its token was revoked: the new token takes the ID over
            c.execute("UPDATE mobile_devices SET token_id=? WHERE mobile_id=?", (tid, mid))
    elif not other:
        with db.tx() as c:
            c.execute("INSERT INTO mobile_devices(mobile_id,token_id,created) VALUES(?,?,?)", (mid, tid, iso()))
    ensure()
    (root() / mid).mkdir(parents=True, exist_ok=True)
    return db.row("SELECT * FROM mobile_devices WHERE mobile_id=?", (mid,))


def _view(f, mid):
    return {"name": f["name"], "original_name": f["original"], "size": f["size"], "type": f["mime"], "uploaded": f["uploaded"], "note": f["note"] or "",
            "sha256": f["sha256"], "path": f"Uploads/{mid}/{f['name']}", "url": f"/uploads/{f['name']}"}


def usage(mid):
    r = db.row("SELECT COUNT(*) n, COALESCE(SUM(size),0) b FROM mobile_files WHERE mobile_id=? AND deleted=0", (mid,))
    return r["n"], r["b"]


def save(token, stream, filename, mobile_id=None, note=""):
    """Store one uploaded file. `stream` is a binary file-like object. Returns {"file": {...}, "duplicate": bool, "mobile_id": ...}."""
    dev = device_for(token, mobile_id)
    mid = dev["mobile_id"]
    stem, ext = _clean_name(filename)
    folder = root() / mid
    folder.mkdir(parents=True, exist_ok=True)
    tmp = folder / (".incoming-" + secrets.token_hex(6))
    size, h, head = 0, hashlib.sha256(), b""
    try:
        with open(tmp, "wb") as out:
            while True:
                chunk = stream.read(CHUNK)
                if not chunk:
                    break
                if not head:
                    head = chunk[:32]
                size += len(chunk)
                if size > MAX_FILE_BYTES:
                    raise UploadError(f"The file is bigger than {MAX_FILE_BYTES // (1024 * 1024)} MB", 413)
                h.update(chunk)
                out.write(chunk)
        if size == 0:
            raise UploadError("The file is empty")
        if not _sniff_ok(TYPES[ext], head):
            raise UploadError(f"The content does not look like a .{ext} file")
        digest = h.hexdigest()
        same = db.row("SELECT * FROM mobile_files WHERE mobile_id=? AND sha256=? AND deleted=0", (mid, digest))
        if same and (folder / same["name"]).exists():
            tmp.unlink()
            return {"file": _view(same, mid), "duplicate": True, "mobile_id": mid}
        n, used = usage(mid)
        if n >= MAX_FILES_PER_DEVICE:
            raise UploadError(f"This phone already has {MAX_FILES_PER_DEVICE} files. Delete some first", 413)
        if used + size > DEVICE_QUOTA_BYTES:
            raise UploadError(f"This phone's folder is full ({DEVICE_QUOTA_BYTES // (1024 * 1024)} MB). Delete some files first", 413)
        name = f"{now_pkt().strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(3)}_{stem}.{ext}"
        os.replace(tmp, folder / name)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass
    mime = EXTRA_MIME.get(ext) or mimetypes.guess_type("x." + ext)[0] or "application/octet-stream"
    note = str(note or "").strip()[:200]
    with db.tx() as c:
        c.execute("INSERT INTO mobile_files(mobile_id,name,original,size,mime,sha256,note,uploaded) VALUES(?,?,?,?,?,?,?,?)",
                  (mid, name, str(filename or "")[-120:], size, mime, digest, note, iso()))
        c.execute("UPDATE mobile_devices SET last_upload=? WHERE mobile_id=?", (iso(), mid))
    return {"file": _view(db.row("SELECT * FROM mobile_files WHERE mobile_id=? AND name=?", (mid, name)), mid), "duplicate": False, "mobile_id": mid}


def _live_rows(mid):
    """Files of one phone that are still on disk (a file someone removed by hand is dropped from the list)."""
    out = []
    for f in db.rows("SELECT * FROM mobile_files WHERE mobile_id=? AND deleted=0 ORDER BY id DESC", (mid,)):
        if (root() / mid / f["name"]).is_file():
            out.append(f)
        else:
            with db.tx() as c:
                c.execute("UPDATE mobile_files SET deleted=1 WHERE id=?", (f["id"],))
    return out


def list_files(mid, limit=50, offset=0):
    rows = _live_rows(mid)
    n, b = len(rows), sum(r["size"] or 0 for r in rows)
    return {"mobile_id": mid, "count": n, "total_bytes": b, "quota_bytes": DEVICE_QUOTA_BYTES, "max_file_bytes": MAX_FILE_BYTES,
            "files": [_view(r, mid) for r in rows[offset:offset + limit]], "folder": f"Uploads/{mid}"}


def file_path(mid, name):
    if not NAME_RE.fullmatch(str(name or "")):
        raise UploadError("File not found", 404)
    f = db.row("SELECT * FROM mobile_files WHERE mobile_id=? AND name=? AND deleted=0", (mid, name))
    p = root() / mid / name
    if not f or not p.is_file():
        raise UploadError("File not found", 404)
    return p, f


def delete(mid, name):
    p, f = file_path(mid, name)
    try:
        p.unlink()
    except PermissionError:
        # Windows refuses to delete a file that is still open (a download in progress, a virus scan, a preview)
        raise UploadError("The file is in use right now (maybe still downloading). Try again in a moment.", 409)
    with db.tx() as c:
        c.execute("UPDATE mobile_files SET deleted=1 WHERE id=?", (f["id"],))
    return {"deleted": name, "mobile_id": mid}


def devices():
    """Every phone with files or a linked token, for the web page."""
    out = []
    for d in db.rows("SELECT d.*, t.name token_name, t.revoked FROM mobile_devices d LEFT JOIN api_tokens t ON t.id=d.token_id ORDER BY d.created"):
        rows = _live_rows(d["mobile_id"])
        out.append({"mobile_id": d["mobile_id"], "token": d["token_name"], "token_revoked": bool(d["revoked"]), "created": d["created"],
                    "last_upload": d["last_upload"], "files": len(rows), "bytes": sum(r["size"] or 0 for r in rows), "folder": f"Uploads/{d['mobile_id']}"})
    return {"folder": str(root()), "devices": out}
