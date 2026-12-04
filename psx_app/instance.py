"""Single-instance guard: only one copy of the app may run on a data folder (two would double-trade and double-message).

Uses an OS file lock, so it is released automatically if the app crashes or the PC restarts (no stale lock files).
"""
import os
from . import config

_handle = None


class AlreadyRunning(Exception):
    pass


def acquire():
    global _handle
    if _handle is not None:
        return
    config.BASE.mkdir(parents=True, exist_ok=True)
    path = config.BASE / "psx_app.lock"
    f = open(path, "a+")
    try:
        if os.name == "nt":
            import msvcrt
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        # On Windows the locked byte (the first one) cannot be read by anyone else, so the process number is kept after it.
        try:
            f.seek(1)
            other = (f.read() or "").strip()
        except OSError:
            other = ""
        f.close()
        raise AlreadyRunning(f"Another copy of PSX Smart Advisor is already using this folder"
                             f"{' (process ' + other + ')' if other.isdigit() else ''}. Close it first.")
    f.seek(0)
    f.truncate()
    f.write("L" + str(os.getpid()))                    # "L" sits on the locked byte; the number follows it
    f.flush()
    _handle = f


def release():
    global _handle
    if _handle is not None:
        try:
            if os.name == "nt":
                import msvcrt
                _handle.seek(0)
                msvcrt.locking(_handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(_handle.fileno(), fcntl.LOCK_UN)
        finally:
            _handle.close()
            _handle = None
