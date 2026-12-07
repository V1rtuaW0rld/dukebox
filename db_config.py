import json
import os
import shutil
import socket
import sqlite3
import sys
import threading
import time
from dotenv import load_dotenv

if os.name == "nt":
    import ctypes

if getattr(sys, "frozen", False):
    BASE_DIR = sys._MEIPASS
else:
    BASE_DIR = os.path.dirname(os.path.abspath(__file__))

DATA_DIR = os.getenv("DATA_DIR", "/data" if os.path.isdir("/data") else BASE_DIR)
os.makedirs(DATA_DIR, exist_ok=True)

ENV_PATH = os.path.join(DATA_DIR, ".env")
if not os.path.exists(ENV_PATH) and os.path.exists(os.path.join(BASE_DIR, ".env")):
    ENV_PATH = os.path.join(BASE_DIR, ".env")
load_dotenv(ENV_PATH)

LOCAL_QUEUE_DB = os.path.join(DATA_DIR, "local_queue.db")
SCAN_LOCK_MAX_AGE_SECONDS = 6 * 3600  # 6 hours stale-lock safeguard

_cache_lock = threading.Lock()
_cache_paths = [
    os.path.join(DATA_DIR, "local_cache_0.db"),
    os.path.join(DATA_DIR, "local_cache_1.db"),
]
_active_cache_idx = -1
_cached_source_path = ""
_cached_source_mtime = 0.0
_last_mtime_check = 0.0
CACHE_CHECK_INTERVAL = 3.0


def invalidate_read_cache():
    """Force the next readonly DB access to refresh from the shared DB."""
    global _cached_source_mtime, _last_mtime_check
    with _cache_lock:
        _cached_source_mtime = 0.0
        _last_mtime_check = 0.0


def is_network_path(path: str) -> bool:
    """Return True if path is a UNC share or on a Windows mapped network drive (DRIVE_REMOTE)."""
    if not path:
        return False
    p = path.strip()
    if p.startswith("\\\\") or p.startswith("//"):
        return True
    if os.name == "nt" and len(p) >= 2 and p[1] == ":" and p[0].isalpha():
        try:
            drive_root = f"{p[0].upper()}:\\"
            return ctypes.windll.kernel32.GetDriveTypeW(drive_root) == 4  # DRIVE_REMOTE
        except Exception:
            return False
    return False


def resolve_db_path(raw_path: str = None) -> str:
    """Resolve DB_PATH from argument or environment; defaults to local jukebox.db."""
    if raw_path is None:
        load_dotenv(ENV_PATH, override=True)
        raw_path = os.getenv("DB_PATH", "")

    raw_path = (raw_path or "").strip()
    if not raw_path:
        return os.path.join(DATA_DIR, "jukebox.db")

    if len(raw_path) == 2 and raw_path[1] == ":" and raw_path[0].isalpha():
        raw_path = raw_path + "\\"

    norm = os.path.normpath(raw_path)
    lower = norm.lower()
    if not (lower.endswith(".db") or lower.endswith(".sqlite") or lower.endswith(".sqlite3")):
        norm = os.path.join(norm, "jukebox.db")
    return norm


def get_read_db_path(db_path: str = None, force: bool = False) -> str:
    """Return a fast local SSD copy of a network DB, refreshed automatically when mtime changes."""
    global _active_cache_idx, _cached_source_path, _cached_source_mtime, _last_mtime_check
    target = resolve_db_path(db_path)
    if not is_network_path(target):
        return target

    with _cache_lock:
        now = time.time()
        if (
            not force
            and _active_cache_idx >= 0
            and _cached_source_path == target
            and (now - _last_mtime_check) < CACHE_CHECK_INTERVAL
            and os.path.exists(_cache_paths[_active_cache_idx])
        ):
            return _cache_paths[_active_cache_idx]

        try:
            src_mtime = os.path.getmtime(target)
        except OSError:
            if _active_cache_idx >= 0 and os.path.exists(_cache_paths[_active_cache_idx]):
                return _cache_paths[_active_cache_idx]
            return target

        _last_mtime_check = now
        if (
            not force
            and _active_cache_idx >= 0
            and _cached_source_path == target
            and src_mtime == _cached_source_mtime
            and os.path.exists(_cache_paths[_active_cache_idx])
        ):
            return _cache_paths[_active_cache_idx]

        next_idx = 0 if _active_cache_idx != 0 else 1
        for candidate_idx in (next_idx, 1 - next_idx):
            dest = _cache_paths[candidate_idx]
            try:
                shutil.copy2(target, dest)
                _active_cache_idx = candidate_idx
                _cached_source_path = target
                _cached_source_mtime = src_mtime
                return dest
            except PermissionError:
                continue
            except Exception as e:
                print(f"⚠️ Erreur copie cache BDD locale: {e}")
                break

        if _active_cache_idx >= 0 and os.path.exists(_cache_paths[_active_cache_idx]):
            return _cache_paths[_active_cache_idx]
        return target


def get_user_queue_db_path(session_key: str = None) -> str:
    """Return the SQLite queue DB path for a specific session (or default local_queue.db)."""
    if not session_key:
        return LOCAL_QUEUE_DB
    queues_dir = os.path.join(DATA_DIR, "queues")
    os.makedirs(queues_dir, exist_ok=True)
    safe_key = "".join(c for c in str(session_key) if c.isalnum() or c in ("_", "-"))
    return os.path.join(queues_dir, f"session_{safe_key}.db")


def delete_session_queue_db(session_key: str):
    """Remove the SQLite queue DB files (-wal, -shm, main) for an expired/logged-out session."""
    if not session_key:
        return
    base = get_user_queue_db_path(session_key)
    for suffix in ("", "-wal", "-shm"):
        p = base + suffix
        if os.path.exists(p):
            try:
                os.remove(p)
            except OSError:
                pass


def connect_shared_db(
    db_path: str = None,
    attach_local_queue: bool = False,
    timeout: int = 30,
    readonly: bool = False,
    configure_journal: bool = False,
    queue_db_path: str = None,
) -> sqlite3.Connection:
    """Open SQLite connection (using local SSD cache when readonly=True on network paths)."""
    if readonly:
        target = get_read_db_path(db_path)
    else:
        target = resolve_db_path(db_path)

    conn = sqlite3.connect(target, timeout=timeout)
    conn.execute(f"PRAGMA busy_timeout = {int(timeout * 1000)}")
    if configure_journal:
        if is_network_path(target):
            conn.execute("PRAGMA journal_mode = DELETE")
        else:
            conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA foreign_keys = ON")

    if attach_local_queue:
        q_path = queue_db_path or LOCAL_QUEUE_DB
        conn.execute("ATTACH DATABASE ? AS local_q", (q_path,))
        if configure_journal:
            conn.execute("PRAGMA local_q.journal_mode = WAL")
    return conn


def get_scan_lock_path(db_path: str = None) -> str:
    """Return path to the shared scan lock file located next to the database."""
    target = resolve_db_path(db_path)
    return os.path.join(os.path.dirname(target), "jukebox_scan.lock")


def read_scan_lock(db_path: str = None):
    """Return active lock info dict if another scan is running, else None."""
    lock_path = get_scan_lock_path(db_path)
    if not os.path.exists(lock_path):
        return None
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            info = json.load(f)
        started_at = float(info.get("started_at", 0))
        if time.time() - started_at > SCAN_LOCK_MAX_AGE_SECONDS:
            try:
                os.remove(lock_path)
            except OSError:
                pass
            return None
        return info
    except Exception:
        return None


def acquire_scan_lock(scan_type: str = "scan", db_path: str = None):
    """Acquire shared scan lock next to the DB. Returns (True, None) or (False, existing_info)."""
    existing = read_scan_lock(db_path)
    current_host = socket.gethostname()
    current_pid = os.getpid()
    if existing:
        if not (existing.get("host") == current_host and existing.get("pid") == current_pid):
            return False, existing

    lock_path = get_scan_lock_path(db_path)
    payload = {
        "host": current_host,
        "pid": current_pid,
        "type": scan_type,
        "started_at": time.time(),
    }
    try:
        with open(lock_path, "w", encoding="utf-8") as f:
            json.dump(payload, f)
    except Exception as e:
        print(f"⚠️ Impossible d'écrire le verrou de scan ({lock_path}): {e}")
    return True, None


def release_scan_lock(db_path: str = None):
    """Release shared scan lock if owned by this host/pid."""
    lock_path = get_scan_lock_path(db_path)
    if not os.path.exists(lock_path):
        return
    try:
        with open(lock_path, "r", encoding="utf-8") as f:
            info = json.load(f)
        if info.get("host") == socket.gethostname() and info.get("pid") == os.getpid():
            os.remove(lock_path)
    except Exception:
        try:
            os.remove(lock_path)
        except OSError:
            pass
