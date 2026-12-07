#lancer le fichier actuel avec cette commande ci-dessous pour avoir un reload auto à chaque ctrl+s
# uvicorn server:app --reload --host 0.0.0.0 --port 8000
import subprocess
import os
import sys
import sqlite3
import uvicorn
import json
import time
import random
import ctypes
import asyncio
import threading
import unicodedata
import hashlib
import hmac
import secrets
import contextvars
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.staticfiles import StaticFiles
from fastapi.responses import FileResponse, JSONResponse
import re
import glob
import datetime
import tag  # Import ici
import db_config
from dotenv import load_dotenv, set_key
from pydantic import BaseModel
import mutagen

# --- GESTION MISE EN VEILLE (Windows uniquement) ---
ES_CONTINUOUS = 0x80000000
ES_SYSTEM_REQUIRED = 0x00000001
ES_DISPLAY_REQUIRED = 0x00000002

def set_keep_awake(enable=True):
    """Empêche la mise en veille sous Windows (sans effet sous Linux/Docker)."""
    if sys.platform != "win32":
        return
    try:
        if enable:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS | ES_SYSTEM_REQUIRED
            )
        else:
            ctypes.windll.kernel32.SetThreadExecutionState(
                ES_CONTINUOUS
            )
    except Exception:
        pass

last_music_time = time.time()
TIMEOUT_DELAY = 5 * 60

# --- CONFIGURATION INITIALE ---
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = db_config.DATA_DIR
ENV_PATH = db_config.ENV_PATH
load_dotenv(ENV_PATH)

DEFAULT_MUSIC = "/music" if os.path.isdir("/music") else os.path.join(BASE_DIR, "music")
raw_music_folder = os.getenv("MUSIC_FOLDER", DEFAULT_MUSIC)
MUSIC_FOLDER = os.path.normpath(raw_music_folder)
print(f">>> MUSIC_FOLDER = {MUSIC_FOLDER}")

if getattr(sys, 'frozen', False):
    base_path = sys._MEIPASS
else:
    base_path = os.path.dirname(os.path.abspath(__file__))

DB_NAME = db_config.resolve_db_path()
SCAN_STATUS_PATH = os.path.join(DATA_DIR, "scan_status.json")
FAST_SCAN_STATUS_PATH = os.path.join(DATA_DIR, "fast_scan_status.json")
STATIC_PATH = os.path.join(BASE_DIR, "static")
DEVICE_ID = "Stream Only (Docker)"
playlist_library_version = 0
active_scan_process = None

SESSION_COOKIE_NAME = "jukebox_session"
SESSION_TTL_SECONDS = 30 * 24 * 3600  # 30 jours
_current_user_ctx: contextvars.ContextVar = contextvars.ContextVar("current_user", default=None)
_setup_lock = threading.Lock()


class VirtualPlayer:
    """Horloge virtuelle Stream-Only pour Docker/Linux (aucune sortie audio locale requise)."""

    def __init__(self):
        self._lock = threading.Lock()
        self.active = False
        self.duration = 0.0
        self.paused = False
        self.paused_pos = 0.0
        self.started_at = 0.0

    def start(self, file_path: str, duration_hint: float = 0.0):
        dur = float(duration_hint or 0.0)
        if dur <= 0 and file_path and os.path.exists(file_path):
            try:
                audio = mutagen.File(file_path)
                if audio and audio.info and getattr(audio.info, "length", 0):
                    dur = float(audio.info.length)
            except Exception:
                pass
        with self._lock:
            self.active = True
            self.duration = max(0.0, dur)
            self.paused = False
            self.paused_pos = 0.0
            self.started_at = time.monotonic()

    def stop(self):
        with self._lock:
            self.active = False
            self.paused = False
            self.paused_pos = 0.0
            self.duration = 0.0

    def toggle_pause(self):
        with self._lock:
            if not self.active:
                return
            if self.paused:
                self.started_at = time.monotonic()
                self.paused = False
            else:
                self.paused_pos = self._compute_pos_locked()
                self.paused = True

    def seek(self, delta_seconds: float):
        with self._lock:
            if not self.active:
                return
            pos = self._compute_pos_locked() + float(delta_seconds)
            pos = max(0.0, pos)
            if self.duration > 0:
                pos = min(pos, self.duration)
            self.paused_pos = pos
            self.started_at = time.monotonic()

    def set_pos(self, position: float):
        with self._lock:
            if not self.active:
                return
            pos = max(0.0, float(position))
            if self.duration > 0:
                pos = min(pos, self.duration)
            self.paused_pos = pos
            self.started_at = time.monotonic()

    def _compute_pos_locked(self) -> float:
        if not self.active:
            return 0.0
        if self.paused:
            pos = self.paused_pos
        else:
            pos = self.paused_pos + (time.monotonic() - self.started_at)
        if self.duration > 0:
            return min(pos, self.duration)
        return max(0.0, pos)

    def get_state(self):
        with self._lock:
            return self.active, self._compute_pos_locked(), self.duration, self.paused


class UserPlayerSession:
    """État de lecture et lecteur virtuel isolés par session navigateur/appareil."""

    def __init__(self, user_id: int, session_id: str):
        self.user_id = user_id
        self.session_id = session_id
        self.virtual_player = VirtualPlayer()
        self.shuffle_mode = False
        self.repeat_mode = "off"  # "off" | "all" | "one"
        self.current_playing_id = None
        self.current_volume = 70
        self.current_playlist_name = "Playlist"
        self.is_temporary_playlist = False
        self.playlist_active_version = 0
        self.current_folder_playlist = []
        self.current_folder_index = -1
        self.current_source = "none"
        self.current_mode = "playlist"
        self.current_track_path = ""
        self.last_music_time = time.time()


class SessionManager:
    """Gère les sessions de lecture par session_id (façon DS Audio) de manière thread-safe."""

    def __init__(self):
        self._lock = threading.Lock()
        self._sessions: dict[str, UserPlayerSession] = {}

    def get(self, session_id: str, user_id: int) -> UserPlayerSession:
        with self._lock:
            sess = self._sessions.get(session_id)
            if sess is None:
                sess = UserPlayerSession(user_id=user_id, session_id=session_id)
                self._sessions[session_id] = sess
            return sess

    def remove(self, session_id: str):
        with self._lock:
            sess = self._sessions.pop(session_id, None)
            if sess:
                sess.virtual_player.stop()
        _initialized_queue_dbs.discard(session_id)
        db_config.delete_session_queue_db(session_id)

    def remove_by_user(self, user_id: int):
        with self._lock:
            sids = [sid for sid, sess in self._sessions.items() if sess.user_id == user_id]
        for sid in sids:
            self.remove(sid)

    def all_sessions(self):
        with self._lock:
            return list(self._sessions.values())


session_manager = SessionManager()
_initialized_queue_dbs: set[str] = set()
_queue_init_lock = threading.Lock()


def token_to_session_id(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()[:16]


def get_current_user():
    user = _current_user_ctx.get()
    if user is None:
        raise HTTPException(status_code=401, detail="Authentification requise")
    return user


def get_current_user_id() -> int:
    return int(get_current_user()["id"])


def get_current_session_id() -> str:
    user = get_current_user()
    sid = user.get("session_id")
    if not sid:
        return f"u{int(user['id'])}"
    return str(sid)


def require_admin():
    user = get_current_user()
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Accès administrateur requis")
    return user


def get_session(session_id: str = None, user_id: int = None) -> UserPlayerSession:
    if session_id is None or user_id is None:
        u = get_current_user()
        uid = int(u["id"]) if user_id is None else int(user_id)
        sid = str(u.get("session_id") or f"u{uid}") if session_id is None else str(session_id)
        return session_manager.get(sid, uid)
    return session_manager.get(str(session_id), int(user_id))


def _ensure_user_queue_tables(conn: sqlite3.Connection):
    c = conn.cursor()
    c.execute('''CREATE TABLE IF NOT EXISTS local_q.playlist 
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  track_id INTEGER NOT NULL, 
                  position INTEGER NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS local_q.shuffled_playlist 
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  track_id INTEGER NOT NULL, 
                  position INTEGER NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS local_q.playlist_album 
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  track_id INTEGER NOT NULL, 
                  position INTEGER NOT NULL)''')
    c.execute('''CREATE TABLE IF NOT EXISTS local_q.playlist_folder 
                 (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                  position INTEGER,
                  title TEXT DEFAULT '',
                  artist TEXT DEFAULT '',
                  album TEXT DEFAULT '',
                  path TEXT DEFAULT '',
                  cover_path TEXT DEFAULT '')''')
    conn.commit()


def get_db_conn(
    readonly: bool = False,
    configure_journal: bool = False,
    session_id: str = None,
    attach_local_queue: bool = True,
):
    sid = session_id
    if sid is None and attach_local_queue:
        u = _current_user_ctx.get()
        if u is not None:
            sid = str(u.get("session_id") or f"u{int(u['id'])}")

    q_path = db_config.get_user_queue_db_path(sid)
    conn = db_config.connect_shared_db(
        DB_NAME,
        attach_local_queue=attach_local_queue,
        timeout=30,
        readonly=readonly,
        configure_journal=configure_journal,
        queue_db_path=q_path,
    )
    if attach_local_queue and sid is not None:
        with _queue_init_lock:
            if sid not in _initialized_queue_dbs:
                _ensure_user_queue_tables(conn)
                _initialized_queue_dbs.add(sid)
    return conn


def hash_password(password: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 200_000)
    return f"pbkdf2_sha256$200000${salt.hex()}${dk.hex()}"


def verify_password(password: str, stored_hash: str) -> bool:
    try:
        algo, iters_str, salt_hex, hash_hex = stored_hash.split("$", 3)
        if algo != "pbkdf2_sha256":
            return False
        dk = hashlib.pbkdf2_hmac(
            "sha256",
            password.encode("utf-8"),
            bytes.fromhex(salt_hex),
            int(iters_str),
        )
        return hmac.compare_digest(dk.hex(), hash_hex)
    except Exception:
        return False


def count_users() -> int:
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        row = conn.execute("SELECT COUNT(*) FROM users").fetchone()
        return int(row[0]) if row else 0
    finally:
        conn.close()


def create_auth_session(user_id: int) -> str:
    token = secrets.token_urlsafe(32)
    now = time.time()
    expires = now + SESSION_TTL_SECONDS
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        expired_rows = conn.execute(
            "SELECT token FROM auth_sessions WHERE expires_at < ?", (now,)
        ).fetchall()
        conn.execute("DELETE FROM auth_sessions WHERE expires_at < ?", (now,))
        conn.execute(
            "INSERT INTO auth_sessions (token, user_id, created_at, expires_at) VALUES (?, ?, ?, ?)",
            (token, int(user_id), now, expires),
        )
        conn.commit()
        for (old_tok,) in expired_rows:
            session_manager.remove(token_to_session_id(old_tok))
        return token
    finally:
        conn.close()


def get_user_by_token(token: str):
    if not token:
        return None
    now = time.time()
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        row = conn.execute(
            """SELECT u.id, u.username, u.role
               FROM auth_sessions s
               JOIN users u ON u.id = s.user_id
               WHERE s.token = ? AND s.expires_at > ?""",
            (token, now),
        ).fetchone()
        if not row:
            return None
        return {
            "id": int(row[0]),
            "username": row[1],
            "role": row[2],
            "session_id": token_to_session_id(token),
        }
    finally:
        conn.close()


def delete_auth_session(token: str):
    if not token:
        return
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        conn.execute("DELETE FROM auth_sessions WHERE token = ?", (token,))
        conn.commit()
    finally:
        conn.close()
    session_manager.remove(token_to_session_id(token))


def extract_token_from_request(request: Request) -> str:
    auth_header = request.headers.get("authorization", "")
    if auth_header.lower().startswith("bearer "):
        return auth_header[7:].strip()
    cookie_tok = request.cookies.get(SESSION_COOKIE_NAME, "")
    if cookie_tok:
        return cookie_tok
    return request.query_params.get("token", "")


def run_mpv_command(command_list):
    """Compatibilite API : redirige vers VirtualPlayer en mode Stream-Only."""
    if not command_list:
        return
    s = get_session()
    cmd = command_list[0]
    if cmd == "cycle" and len(command_list) > 1 and command_list[1] == "pause":
        s.virtual_player.toggle_pause()
    elif cmd == "seek" and len(command_list) > 1:
        s.virtual_player.seek(command_list[1])
    elif cmd == "set_property" and len(command_list) > 2 and command_list[1] == "time-pos":
        s.virtual_player.set_pos(command_list[2])


def read_mpv_property(prop):
    """Compatibilite API : lit l'etat depuis VirtualPlayer."""
    s = get_session()
    active, pos, duration, paused = s.virtual_player.get_state()
    if not active:
        return None
    if prop == "time-pos":
        return pos
    if prop == "duration":
        return duration
    if prop == "pause":
        return paused
    return None


from contextlib import asynccontextmanager


# --- INITIALISATION BDD (Au démarrage) ---
def init_db():
    """Initialise la base de données au démarrage (First Run Experience)."""
    try:
        conn = get_db_conn(readonly=False, configure_journal=True, attach_local_queue=True)
        c = conn.cursor()

        # 1. Table Tracks
        c.execute('''CREATE TABLE IF NOT EXISTS tracks
                     (id INTEGER PRIMARY KEY AUTOINCREMENT,
                      title TEXT DEFAULT '', 
                      artist TEXT DEFAULT '', 
                      album TEXT DEFAULT '', 
                      path TEXT UNIQUE, 
                      cover_path TEXT DEFAULT '',
                      full INTEGER DEFAULT 0,
                      folder_mtime REAL DEFAULT 0,
                      last_seen REAL DEFAULT 0,
                      hash TEXT DEFAULT '',
                      duration INTEGER DEFAULT 0,
                      file_size INTEGER DEFAULT 0,
                      file_mtime REAL DEFAULT 0)''')

        # 2. Tables Queue Locale (fallback local_queue.db)
        _ensure_user_queue_tables(conn)

        # 3. Tables Utilisateurs & Sessions
        c.execute('''CREATE TABLE IF NOT EXISTS users (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        username TEXT UNIQUE NOT NULL,
                        password_hash TEXT NOT NULL,
                        role TEXT NOT NULL DEFAULT 'user',
                        created_at DATETIME DEFAULT CURRENT_TIMESTAMP
                     )''')
        c.execute('''CREATE TABLE IF NOT EXISTS auth_sessions (
                        token TEXT PRIMARY KEY,
                        user_id INTEGER NOT NULL,
                        created_at REAL NOT NULL,
                        expires_at REAL NOT NULL,
                        FOREIGN KEY(user_id) REFERENCES users(id) ON DELETE CASCADE
                     )''')

        # 4. Tables Saved Playlists (multi-utilisateurs + partage)
        c.execute('''CREATE TABLE IF NOT EXISTS saved_playlists_info 
                     (id INTEGER PRIMARY KEY AUTOINCREMENT, 
                      name TEXT NOT NULL, 
                      created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                      play_count INTEGER DEFAULT 0,
                      owner_id INTEGER DEFAULT NULL,
                      is_shared INTEGER DEFAULT 0,
                      UNIQUE(owner_id, name))''')
        c.execute("PRAGMA table_info(saved_playlists_info)")
        existing_cols = {row[1] for row in c.fetchall()}
        if "play_count" not in existing_cols:
            c.execute("ALTER TABLE saved_playlists_info ADD COLUMN play_count INTEGER DEFAULT 0")
        if "owner_id" not in existing_cols:
            c.execute("ALTER TABLE saved_playlists_info ADD COLUMN owner_id INTEGER DEFAULT NULL")
        if "is_shared" not in existing_cols:
            c.execute("ALTER TABLE saved_playlists_info ADD COLUMN is_shared INTEGER DEFAULT 0")

        # Migration de l'ancienne contrainte UNIQUE(name) vers UNIQUE(owner_id, name) si nécessaire
        idx_rows = c.execute("PRAGMA index_list(saved_playlists_info)").fetchall()
        needs_unique_migration = False
        for idx in idx_rows:
            if idx[2] == 1:  # unique
                cols = [r[2] for r in c.execute(f"PRAGMA index_info('{idx[1]}')").fetchall()]
                if cols == ["name"]:
                    needs_unique_migration = True
                    break
        if needs_unique_migration:
            c.execute("PRAGMA foreign_keys = OFF")
            c.execute('''CREATE TABLE saved_playlists_info_new (
                            id INTEGER PRIMARY KEY AUTOINCREMENT,
                            name TEXT NOT NULL,
                            created_at DATETIME DEFAULT CURRENT_TIMESTAMP,
                            play_count INTEGER DEFAULT 0,
                            owner_id INTEGER DEFAULT NULL,
                            is_shared INTEGER DEFAULT 0,
                            UNIQUE(owner_id, name)
                         )''')
            c.execute('''INSERT INTO saved_playlists_info_new (id, name, created_at, play_count, owner_id, is_shared)
                         SELECT id, name, created_at, COALESCE(play_count, 0), owner_id, COALESCE(is_shared, 0)
                         FROM saved_playlists_info''')
            c.execute("DROP TABLE saved_playlists_info")
            c.execute("ALTER TABLE saved_playlists_info_new RENAME TO saved_playlists_info")
            c.execute("PRAGMA foreign_keys = ON")

        c.execute('''CREATE TABLE IF NOT EXISTS saved_playlists_content (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        playlist_id INTEGER NOT NULL,
                        track_id INTEGER NOT NULL,
                        position INTEGER NOT NULL,
                        FOREIGN KEY(playlist_id) REFERENCES saved_playlists_info(id) ON DELETE CASCADE)''')

        # 5. Index de performance pour accélérer recherches et affichage d'albums
        c.execute("CREATE INDEX IF NOT EXISTS idx_tracks_album_artist_full ON tracks(album, artist, full)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_tracks_full_artist_album ON tracks(full, artist, album)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_tracks_full_title ON tracks(full, title)")
        c.execute("CREATE INDEX IF NOT EXISTS idx_saved_pl_content_pid ON saved_playlists_content(playlist_id, position)")
        
        conn.commit()
        conn.close()
        db_config.invalidate_read_cache()
        if db_config.is_network_path(DB_NAME):
            db_config.get_read_db_path(DB_NAME, force=True)
        print(">>> DB INIT SUCCESS: Schema verified.")
    except Exception as e:
        print(f"!!! DB INIT FAILED: {e}")

# --- GESTION DU CYCLE DE VIE (LIFESPAN) ---
@asynccontextmanager
async def lifespan(app: FastAPI):
    # --- INIT DB (Pour le premier lancement à vide) ---
    init_db()

    loop = asyncio.get_running_loop()
    print(f">>> [LIFESPAN] Running with loop: {type(loop)}")
    print(f">>> [LIFESPAN] Loop policy: {type(asyncio.get_event_loop_policy())}")

    print(">>> LIFESPAN START: launching monitor_sleep_loop")
    monitor_task = asyncio.create_task(monitor_sleep_loop())
    yield
    print(">>> LIFESPAN END: stopping monitor_sleep_loop")
    
    # Nettoyage du scan en cours si nécessaire
    global active_scan_process
    if active_scan_process and active_scan_process.poll() is None:
        print(">>> LIFESPAN: Terminant le scan d'indexation actif...")
        active_scan_process.terminate()
        
    monitor_task.cancel()
    set_keep_awake(False)

# --- CORRECTIF CRASH WINDOWS (SELECTOR LIMIT) ---
# On force l'utilisation de ProactorEventLoop pour supporter > 64 connexions
import sys
if sys.platform == 'win32':
    asyncio.set_event_loop_policy(asyncio.WindowsProactorEventLoopPolicy())

# --- CRÉATION DE L'APP AVEC LIFESPAN ---
app = FastAPI(lifespan=lifespan)


# 2. Configuration CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


PUBLIC_EXACT_PATHS = {"/", "/favicon.ico", "/api/auth/status", "/api/auth/setup", "/api/auth/login", "/api/auth/logout"}


@app.middleware("http")
async def auth_middleware(request: Request, call_next):
    path = request.url.path
    if (
        request.method == "OPTIONS"
        or path in PUBLIC_EXACT_PATHS
        or path.startswith("/static/")
    ):
        token = extract_token_from_request(request)
        user = get_user_by_token(token) if token else None
        tok_ctx = _current_user_ctx.set(user)
        try:
            return await call_next(request)
        finally:
            _current_user_ctx.reset(tok_ctx)

    token = extract_token_from_request(request)
    user = get_user_by_token(token) if token else None
    if not user:
        return JSONResponse(status_code=401, content={"detail": "Authentification requise"})

    tok_ctx = _current_user_ctx.set(user)
    try:
        return await call_next(request)
    finally:
        _current_user_ctx.reset(tok_ctx)


# --- AUTH & ADMIN UTILISATEURS ---
class AuthCredentials(BaseModel):
    username: str
    password: str


class AdminCreateUser(BaseModel):
    username: str
    password: str
    role: str = "user"


class AdminResetPassword(BaseModel):
    password: str


class AdminChangeRole(BaseModel):
    role: str


@app.get("/api/auth/status")
def auth_status(request: Request):
    needs_setup = count_users() == 0
    user = _current_user_ctx.get()
    return {
        "needs_setup": needs_setup,
        "authenticated": user is not None,
        "user": user,
    }


@app.post("/api/auth/setup")
def auth_setup(creds: AuthCredentials):
    username = (creds.username or "").strip()
    password = creds.password or ""
    if len(username) < 2 or len(password) < 4:
        raise HTTPException(status_code=400, detail="Identifiant (>= 2 car.) et mot de passe (>= 4 car.) requis")

    with _setup_lock:
        if count_users() > 0:
            raise HTTPException(status_code=403, detail="Un administrateur existe déjà")

        conn = get_db_conn(readonly=False, attach_local_queue=False)
        try:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
                (username, hash_password(password)),
            )
            admin_id = cur.lastrowid
            # Rattacher les playlists existantes sans propriétaire au premier admin
            cur.execute("UPDATE saved_playlists_info SET owner_id = ? WHERE owner_id IS NULL", (admin_id,))
            conn.commit()
        finally:
            conn.close()

    token = create_auth_session(admin_id)
    user = {"id": int(admin_id), "username": username, "role": "admin"}
    resp = JSONResponse({"status": "ok", "user": user, "token": token})
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
    )
    return resp


@app.post("/api/auth/login")
def auth_login(creds: AuthCredentials):
    username = (creds.username or "").strip()
    password = creds.password or ""
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        row = conn.execute(
            "SELECT id, username, password_hash, role FROM users WHERE username = ?",
            (username,),
        ).fetchone()
    finally:
        conn.close()

    if not row or not verify_password(password, row[2]):
        raise HTTPException(status_code=401, detail="Identifiant ou mot de passe incorrect")

    user = {"id": int(row[0]), "username": row[1], "role": row[3]}
    token = create_auth_session(user["id"])
    resp = JSONResponse({"status": "ok", "user": user, "token": token})
    resp.set_cookie(
        SESSION_COOKIE_NAME,
        token,
        httponly=True,
        samesite="lax",
        max_age=SESSION_TTL_SECONDS,
    )
    return resp


@app.post("/api/auth/logout")
def auth_logout(request: Request):
    token = extract_token_from_request(request)
    if token:
        delete_auth_session(token)
    resp = JSONResponse({"status": "ok"})
    resp.delete_cookie(SESSION_COOKIE_NAME)
    return resp


@app.get("/api/admin/users")
def admin_list_users():
    require_admin()
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        rows = conn.execute(
            "SELECT id, username, role, created_at FROM users ORDER BY id ASC"
        ).fetchall()
        return {
            "users": [
                {"id": r[0], "username": r[1], "role": r[2], "created_at": r[3]}
                for r in rows
            ]
        }
    finally:
        conn.close()


@app.post("/api/admin/users")
def admin_create_user(data: AdminCreateUser):
    require_admin()
    username = (data.username or "").strip()
    password = data.password or ""
    role = data.role if data.role in ("admin", "user") else "user"
    if len(username) < 2 or len(password) < 4:
        raise HTTPException(status_code=400, detail="Identifiant (>= 2 car.) et mot de passe (>= 4 car.) requis")

    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, ?)",
            (username, hash_password(password), role),
        )
        uid = cur.lastrowid
        conn.commit()
        return {"status": "ok", "user": {"id": uid, "username": username, "role": role}}
    except sqlite3.IntegrityError:
        raise HTTPException(status_code=409, detail="Ce nom d'utilisateur existe déjà")
    finally:
        conn.close()


@app.post("/api/admin/users/{user_id}/password")
def admin_reset_password(user_id: int, data: AdminResetPassword):
    require_admin()
    if len(data.password or "") < 4:
        raise HTTPException(status_code=400, detail="Mot de passe (>= 4 car.) requis")
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        cur = conn.execute(
            "UPDATE users SET password_hash = ? WHERE id = ?",
            (hash_password(data.password), user_id),
        )
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable")
        return {"status": "ok"}
    finally:
        conn.close()


@app.post("/api/admin/users/{user_id}/role")
def admin_change_role(user_id: int, data: AdminChangeRole):
    me = require_admin()
    if user_id == me["id"]:
        raise HTTPException(status_code=400, detail="Impossible de modifier votre propre rôle")
    if data.role not in ("admin", "user"):
        raise HTTPException(status_code=400, detail="Rôle invalide")
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        cur = conn.execute("UPDATE users SET role = ? WHERE id = ?", (data.role, user_id))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable")
        return {"status": "ok"}
    finally:
        conn.close()


@app.delete("/api/admin/users/{user_id}")
def admin_delete_user(user_id: int):
    me = require_admin()
    if user_id == me["id"]:
        raise HTTPException(status_code=400, detail="Impossible de supprimer votre propre compte")
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        tok_rows = conn.execute("SELECT token FROM auth_sessions WHERE user_id = ?", (user_id,)).fetchall()
        conn.execute("DELETE FROM auth_sessions WHERE user_id = ?", (user_id,))
        cur = conn.execute("DELETE FROM users WHERE id = ?", (user_id,))
        conn.commit()
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Utilisateur introuvable")
        session_manager.remove_by_user(user_id)
        for (tok_val,) in tok_rows:
            session_manager.remove(token_to_session_id(tok_val))
        return {"status": "ok"}
    finally:
        conn.close()


def handle_previous(current_id):
    """
    Détermine le morceau précédent.
    Supporte les IDs (int) pour Playlist/Album et les Paths (str) pour Folder.
    """
    s = get_session()
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    
    try:
        # --- 1. MODE FOLDER ---
        if s.current_mode == "folder":
            cur.execute("SELECT position FROM local_q.playlist_folder WHERE path = ?", (str(current_id),))
            res_f = cur.fetchone()
            if res_f:
                cur.execute("SELECT path FROM local_q.playlist_folder WHERE position < ? ORDER BY position DESC LIMIT 1", (res_f[0],))
                row = cur.fetchone()
                return {"path": row[0] if row else None}
            return {"path": None}

        # --- 2. MODE ALBUM ---
        cur.execute("SELECT position FROM local_q.playlist_album WHERE track_id = ?", (current_id,))
        res_a = cur.fetchone()
        if res_a:
            cur.execute("SELECT track_id FROM local_q.playlist_album WHERE position < ? ORDER BY position DESC LIMIT 1", (res_a[0],))
            row = cur.fetchone()
            return {"id": row[0] if row else None}

        # --- 3. GESTION DU SHUFFLE (Initialisation si nécessaire) ---
        if s.shuffle_mode:
            cur.execute("SELECT COUNT(*) FROM local_q.shuffled_playlist")
            if cur.fetchone()[0] == 0:
                cur.execute("SELECT track_id FROM local_q.playlist")
                ids = [r[0] for r in cur.fetchall()]
                if ids:
                    random.shuffle(ids)
                    for i, tid in enumerate(ids):
                        cur.execute("INSERT INTO local_q.shuffled_playlist (track_id, position) VALUES (?, ?)", (tid, i))
                    conn.commit()

        # --- 4. LOGIQUE PLAYLIST (Normal ou Shuffle) ---
        table = "local_q.shuffled_playlist" if s.shuffle_mode else "local_q.playlist"

        if not current_id or current_id == 0:
            cur.execute(f"SELECT track_id FROM {table} ORDER BY position ASC LIMIT 1")
            row = cur.fetchone()
            return {"id": row[0] if row else None}

        cur.execute(f"SELECT position FROM {table} WHERE track_id = ?", (current_id,))
        res_p = cur.fetchone()

        if res_p:
            cur.execute(f"SELECT track_id FROM {table} WHERE position < ? ORDER BY position DESC LIMIT 1", (res_p[0],))
            row = cur.fetchone()
            return {"id": row[0] if row else None}
        else:
            cur.execute(f"SELECT track_id FROM {table} ORDER BY position ASC LIMIT 1")
            row = cur.fetchone()
            return {"id": row[0] if row else None}

    except Exception as e:
        print(f"!!! Erreur handle_previous: {e}")
        return {"id": None}
    finally:
        conn.close()


def handle_next(current_id):
    s = get_session()
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    
    try:
        # --- 1. MODE FOLDER ---
        if s.current_mode == "folder":
            cur.execute("SELECT position FROM local_q.playlist_folder WHERE path = ?", (str(current_id),))
            res_f = cur.fetchone()
            if res_f:
                cur.execute("SELECT path FROM local_q.playlist_folder WHERE position > ? ORDER BY position ASC LIMIT 1", (res_f[0],))
                row = cur.fetchone()
                return {"path": row[0] if row else None}
            return {"path": None}

        # --- 2. MODE ALBUM ---
        cur.execute("SELECT position FROM local_q.playlist_album WHERE track_id = ?", (current_id,))
        res_a = cur.fetchone()
        if res_a:
            cur.execute("SELECT track_id FROM local_q.playlist_album WHERE position > ? ORDER BY position ASC LIMIT 1", (res_a[0],))
            row = cur.fetchone()
            if row:
                return {"id": row[0]}
            elif s.repeat_mode == "all":
                cur.execute("SELECT track_id FROM local_q.playlist_album ORDER BY position ASC LIMIT 1")
                first_a = cur.fetchone()
                return {"id": first_a[0] if first_a else None}
            else:
                cur.execute("DELETE FROM local_q.playlist_album")
                conn.commit()
                return {"id": None}

        # --- 3. GESTION DU SHUFFLE ---
        if s.shuffle_mode:
            cur.execute("SELECT COUNT(*) FROM local_q.shuffled_playlist")
            if cur.fetchone()[0] == 0:
                cur.execute("SELECT track_id FROM local_q.playlist")
                ids = [r[0] for r in cur.fetchall()]
                if ids:
                    random.shuffle(ids)
                    for i, tid in enumerate(ids):
                        cur.execute("INSERT INTO local_q.shuffled_playlist (track_id, position) VALUES (?, ?)", (tid, i))
                    conn.commit()

        # --- 4. LOGIQUE PLAYLIST (Normal ou Shuffle) ---
        table = "local_q.shuffled_playlist" if s.shuffle_mode else "local_q.playlist"

        cur.execute(f"SELECT position FROM {table} WHERE track_id = ?", (current_id,))
        res_p = cur.fetchone()

        if res_p:
            cur.execute(f"SELECT track_id FROM {table} WHERE position > ? ORDER BY position ASC LIMIT 1", (res_p[0],))
        else:
            cur.execute(f"SELECT track_id FROM {table} ORDER BY position ASC LIMIT 1")
        
        row = cur.fetchone()
        if not row and s.repeat_mode == "all":
            cur.execute(f"SELECT track_id FROM {table} ORDER BY position ASC LIMIT 1")
            row = cur.fetchone()
        return {"id": row[0] if row else None}

    except Exception as e:
        print(f"!!! Erreur handle_next: {e}")
        return {"id": None}
    finally:
        conn.close()


def play_song_by_path(path):
    s = get_session()
    print(">>> MODE SET TO FOLDER via play_song_by_path", path)
    try:
        s.current_track_path = path
        s.current_playing_id = path
        s.current_mode = "folder"
        s.current_source = "folder_show"
        s.virtual_player.start(path)
    except Exception as e:
        print(f"Erreur play_song_by_path: {e}")


def _auto_advance_session(sess: UserPlayerSession):
    tok = _current_user_ctx.set({"id": sess.user_id, "username": "", "role": "user", "session_id": sess.session_id})
    try:
        get_next(sess.current_playing_id)
    finally:
        _current_user_ctx.reset(tok)


async def monitor_sleep_loop():
    print("--- Surveillance Stream-Only & Auto-Next Active (Multi-User) ---")
    while True:
        try:
            for sess in session_manager.all_sessions():
                active, pos, duration, paused = sess.virtual_player.get_state()
                if active and not paused and duration > 0 and pos >= duration and sess.current_playing_id is not None:
                    print(f">>> AUTO-NEXT TRIGGERED (User: {sess.user_id}, Mode: {sess.current_mode})")
                    await asyncio.to_thread(_auto_advance_session, sess)
        except Exception as e:
            print(f"!!! Erreur moniteur: {e}")
        await asyncio.sleep(1)


# --- ROUTES ---

@app.get("/")
def read_index():
    return FileResponse(os.path.join(STATIC_PATH, "index.html"))
    
def normalize_search_text(text: str) -> str:
    """Normalise un texte pour une recherche insensible à la casse, aux accents et aux ligatures (œ/æ)."""
    if not text:
        return ""
    decomposed = unicodedata.normalize("NFKD", str(text))
    stripped = "".join(ch for ch in decomposed if not unicodedata.combining(ch))
    return stripped.replace("œ", "oe").replace("Œ", "oe").replace("æ", "ae").replace("Æ", "ae").casefold()


# Moteur de recherche principal - Version "Full Only"
@app.get("/search")
def search_songs(q: str = "", mode: str = "title"):
    conn = get_db_conn(readonly=True)
    conn.create_function("NORM", 1, normalize_search_text)
    cur = conn.cursor()
    norm_q = normalize_search_text(q)
    has_query = bool(norm_q)
    term = f"%{norm_q}%"
    
    # On applique 'full = 1' strictement sur tous les modes
    # Cela garantit : Tags complets + Cover présente (si tu as mis à jour l'indexeur)
    
    if mode == "artist":
        # On groupe par album : un artiste peut avoir plusieurs albums "full"
        if has_query:
            query = """SELECT MIN(id), album, artist, album 
                       FROM tracks 
                       WHERE NORM(artist) LIKE ? AND full = 1
                       GROUP BY album 
                       ORDER BY album ASC"""
            cur.execute(query, (term,))
        else:
            query = """SELECT MIN(id), album, artist, album 
                       FROM tracks 
                       WHERE full = 1
                       GROUP BY album 
                       ORDER BY album ASC"""
            cur.execute(query)
        
    elif mode == "album":
        # On n'affiche que les disques dont l'indexation est parfaite
        if has_query:
            query = """SELECT MIN(id), album, artist, album 
                       FROM tracks 
                       WHERE NORM(album) LIKE ? AND full = 1
                       GROUP BY album, artist 
                       ORDER BY album ASC"""
            cur.execute(query, (term,))
        else:
            query = """SELECT MIN(id), album, artist, album 
                       FROM tracks 
                       WHERE full = 1
                       GROUP BY album, artist 
                       ORDER BY album ASC"""
            cur.execute(query)
        
    else:
        # Mode titre : évite de polluer les résultats avec des noms de fichiers bruts
        # On ajoute 'path' pour permettre le tri "Album -> Piste"
        if has_query:
            query = """SELECT id, title, artist, album, path 
                       FROM tracks 
                       WHERE (NORM(title) LIKE ? OR NORM(artist) LIKE ?) AND full = 1
                       ORDER BY album ASC, title ASC"""
            cur.execute(query, (term, term))
        else:
            query = """SELECT id, title, artist, album, path 
                       FROM tracks 
                       WHERE full = 1
                       ORDER BY album ASC, title ASC"""
            cur.execute(query)

    songs = cur.fetchall()
    conn.close()
    
    # Si on est en mode "else" (Titre/Artiste), on a récupéré le path (index 4)
    if mode not in ["artist", "album"]:
        # On recrée la liste avec le path pour le tri
        temp_list = [
            {"id": s[0], "title": s[1], "artist": s[2], "album": s[3], "path": s[4]} 
            for s in songs
        ]
        # Tri : 1. Par Album, 2. Par Nom de fichier (naturel)
        temp_list.sort(key=lambda x: (x['album'], natural_key(os.path.basename(x['path']))))
        
        # On remet au format attendu
        song_list = [
            {"id": s['id'], "title": s['title'], "artist": s['artist'], "album": s['album']} 
            for s in temp_list
        ]
    else:
        # Cas standard (Artist/Album)
        # Pour Artist, on veut aussi voir les vrais noms de fichiers si disponibles via le path
        # Mais le fetchall ne renvoie pas le path dans ce bloc...
        # Le bloc 'else' (Title/Artist) renvoie le path en index 4.
        
        # NOTE: Si on veut appliquer ça partout, il faut modifier la requête SQL des blocs if/elif au-dessus
        # ou accepter que ce correctif ne s'applique qu'à la recherche texte
        song_list = [
            {"id": s[0], "title": s[1], "artist": s[2], "album": s[3]} 
            for s in songs
        ]

    return {
        "songs": song_list
    }

# On applique la même rigueur au déploiement de l'album
@app.get("/album_tracks")
def get_album_tracks(album: str, artist: str):
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    # Ici aussi, on ne liste que les pistes 'full = 1' pour éviter les morceaux "fantômes"
    # sans tags au milieu d'un album propre.
    query = """SELECT id, title, artist, album, path 
               FROM tracks 
               WHERE album = ? AND artist = ? AND full = 1
               ORDER BY path ASC"""
    cur.execute(query, (album, artist))
    tracks = cur.fetchall()
    conn.close()
    
    # Conversion en dictionnaire pour manipulation facile
    track_list = [
        {"id": t[0], "title": t[1], "artist": t[2], "album": t[3], "path": t[4]} 
        for t in tracks
    ]
    
    # Tri naturel sur le NOM DE FICHIER (pour respecter l'ordre 01, 02... du disque)
    # On utilise os.path.basename pour ne trier que sur le nom du fichier, pas le dossier parent
    track_list.sort(key=lambda x: natural_key(os.path.basename(x['path'])))

    return {"tracks": track_list}


@app.post("/api/album/add_to_playlist")
async def add_album_to_playlist_batch(data: dict):
    """Ajoute toutes les pistes d'un album en une seule transaction SQLite."""
    s = get_session()
    album = data.get("album")
    artist = data.get("artist")
    if not album or artist is None:
        return {"status": "error", "message": "Paramètres album/artist manquants"}

    conn = get_db_conn(readonly=False)
    cur = conn.cursor()
    try:
        cur.execute(
            """SELECT id, path FROM tracks
               WHERE album = ? AND artist = ? AND full = 1
               ORDER BY path ASC""",
            (album, artist),
        )
        rows = cur.fetchall()
        rows.sort(key=lambda r: natural_key(os.path.basename(r[1])))
        track_ids = [r[0] for r in rows]

        if not track_ids:
            return {"status": "error", "message": "Aucun morceau trouvé"}

        cur.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM local_q.playlist")
        pos_p = cur.fetchone()[0]

        playlist_id = None
        if not s.is_temporary_playlist:
            cur.execute(
                "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
                (s.current_playlist_name, s.user_id),
            )
            row = cur.fetchone()
            playlist_id = row[0] if row else None

        for tid in track_ids:
            cur.execute("INSERT INTO local_q.playlist (track_id, position) VALUES (?, ?)", (tid, pos_p))
            if playlist_id:
                cur.execute(
                    "INSERT INTO saved_playlists_content (playlist_id, track_id, position) VALUES (?, ?, ?)",
                    (playlist_id, tid, pos_p),
                )
            pos_p += 1

        conn.commit()
        bump_playlist_library_version()
        bump_playlist_active_version()
        return {"status": "success", "count": len(track_ids)}
    except Exception as e:
        print(f"Erreur Album Batch Add: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()
@app.get("/audio-devices")
def get_audio_devices():
    """En mode Docker Stream-Only, seule la lecture cliente est proposee."""
    return {"devices": ["Stream Only (Docker)"]}


@app.post("/set-device")
def set_device(device: str):
    """Permet au client de définir le périphérique de sortie global (Stream-Only)."""
    global DEVICE_ID
    DEVICE_ID = device
    return {"status": "ok", "device": DEVICE_ID}


def force_kill_mpv():
    """No-op en mode Docker Stream-Only."""
    get_session().virtual_player.stop()


@app.get("/play/{song_id}")
def play_song(song_id: int, device: str = None):
    """Route principale de lecture unitaire (Recherche ou Explorateur)"""
    s = get_session()
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    cur.execute("SELECT path FROM tracks WHERE id = ?", (song_id,))
    res = cur.fetchone()
    conn.close()

    if res:
        target_dev = None
        if device == "Stream Only (No Sound)":
            target_dev = device
        return universal_player(res[0], s.current_mode, song_id, device=target_dev) 
    return {"status": "error", "message": "Song not found"}




@app.get("/volume/{level}")
def set_volume(level: int):
    s = get_session()
    s.current_volume = int(level)
    run_mpv_command(["set_property", "volume", s.current_volume])
    return {"volume": s.current_volume}

@app.get("/stop")
def stop():
    get_session().virtual_player.stop()
    return {"status": "stopped"}

@app.get("/pause")
def toggle_pause():
    get_session().virtual_player.toggle_pause()
    return {"status": "toggled"}

@app.get("/seek/{seconds}")
def seek_time(seconds: int):
    get_session().virtual_player.seek(seconds)
    return {"status": "moved"}

@app.get("/setpos/{position}")
def set_position(position: int):
    get_session().virtual_player.set_pos(position)
    return {"status": "set"}

@app.get("/status")
def get_status():
    s = get_session()
    active, pos, duration, paused = s.virtual_player.get_state()
    
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()

    track_info = None

    # 1. LECTURE DEPUIS TRACKS (Base de données classique)
    if s.current_source == "tracks" and s.current_playing_id:
        cur.execute("""
            SELECT id, title, artist, album, cover_path
            FROM tracks
            WHERE id = ?
        """, (s.current_playing_id,))
        row = cur.fetchone()
        if row:
            track_info = {
                "id": row[0],
                "title": row[1],
                "artist": row[2],
                "album": row[3],
                "cover_path": f"/cover/{row[0]}"
            }

    # 2. LECTURE DEPUIS PLAYLIST_FOLDER
    elif s.current_source == "playlist_folder":
        if s.current_folder_index is not None:
            cur.execute("""
                SELECT title, artist, album, path, cover_path
                FROM local_q.playlist_folder
                WHERE position = ?
            """, (s.current_folder_index,))
            row = cur.fetchone()
            
            if row:
                track_info = {
                    "id": f"folder_{s.current_folder_index}",
                    "title": row[0],
                    "artist": row[1],
                    "album": row[2],
                    "path": row[3],
                    "cover_path": f"/cover_folder/{s.current_folder_index}"
                }

    # 3. RÉCUPÉRATION DES PLAYLISTS (personnelles + partagées)
    cur.execute("""
        SELECT info.id, info.name, COUNT(content.id), info.created_at,
               COALESCE(info.play_count, 0), info.owner_id, COALESCE(info.is_shared, 0),
               COALESCE(u.username, '')
        FROM saved_playlists_info info
        LEFT JOIN saved_playlists_content content ON info.id = content.playlist_id
        LEFT JOIN users u ON u.id = info.owner_id
        WHERE info.owner_id = ? OR COALESCE(info.is_shared, 0) = 1
        GROUP BY info.id
        ORDER BY info.created_at DESC
    """, (s.user_id,))
    playlists_data = [
        {
            "id": r[0],
            "name": r[1],
            "count": r[2],
            "date": r[3],
            "play_count": r[4],
            "owner_id": r[5],
            "is_shared": bool(r[6]),
            "owner_name": r[7],
            "is_owner": r[5] == s.user_id,
        }
        for r in cur.fetchall()
    ]
    conn.close()

    scan_info = {"status": "idle", "current": 0, "total": 0}
    if os.path.exists(SCAN_STATUS_PATH):
        try:
            with open(SCAN_STATUS_PATH, "r") as f:
                content = json.load(f)
                if content: scan_info = content
        except:
            pass

    return {
        "pos": pos,
        "duration": duration,
        "paused": paused,
        "track": track_info,
        "volume": s.current_volume,
        "playlist_name": s.current_playlist_name,
        "is_temporary_playlist": s.is_temporary_playlist,
        "library": playlists_data,
        "shuffle": s.shuffle_mode,
        "repeat": s.repeat_mode,
        "scan": scan_info
    }


# --- LIRE un ALBUM en entier ---
# Version FastAPI (à utiliser si tu as "from fastapi import ...")
@app.post("/api/play_album_now")
async def play_album_now(data: dict): # data: dict est nécessaire pour FastAPI
    album = data.get('album')
    artist = data.get('artist')

    conn = get_db_conn(readonly=True) 
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    try:
        c.execute("DELETE FROM local_q.playlist_album")
        
        # On récupère les morceaux depuis la table 'tracks'
        tracks = c.execute(
            "SELECT id, path FROM tracks WHERE album = ? AND artist = ? ORDER BY path", 
            (album, artist)
        ).fetchall()

        if not tracks:
            return {"error": "Album non trouvé"}

        # Conversion en dictionnaires pour le tri
        track_list = [dict(t) for t in tracks]
        # Tri Naturel Python sur le NOM DE FICHIER (basename)
        track_list.sort(key=lambda x: natural_key(os.path.basename(x['path'])))

        for index, track in enumerate(track_list):
            c.execute("INSERT INTO local_q.playlist_album (track_id, position) VALUES (?, ?)", 
                      (track['id'], index))

        conn.commit()
        return {
            "status": "success", 
            "first_id": tracks[0]['id'],
            "count": len(tracks)
        }
    except Exception as e:
        return {"error": str(e)}
    finally:
        conn.close()


# Fonction pour incrémenter la version de la bibliothèque de playlists
# Elle va permettre de forcer le rafraîchissement côté client
def bump_playlist_library_version():
    global playlist_library_version
    playlist_library_version += 1
    db_config.invalidate_read_cache()

@app.get("/api/playlists/version")
def get_playlist_library_version():
    db_mtime = 0
    try:
        if os.path.exists(DB_NAME):
            db_mtime = int(os.path.getmtime(DB_NAME) * 10)
    except OSError:
        pass
    return {"version": playlist_library_version + db_mtime}


def bump_playlist_active_version():
    s = get_session()
    s.playlist_active_version += 1

@app.get("/api/playlist/version")
def get_playlist_active_version():
    return {"version": get_session().playlist_active_version}


# --- PLAYLIST ---
@app.post("/playlist/add/{track_id}")
def add_to_playlist(track_id: int):
    s = get_session()
    conn = get_db_conn()
    cur = conn.cursor()

    cur.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM local_q.playlist")
    pos = cur.fetchone()[0]

    cur.execute("INSERT INTO local_q.playlist (track_id, position) VALUES (?, ?)", (track_id, pos))

    if not s.is_temporary_playlist:
        cur.execute(
            "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
            (s.current_playlist_name, s.user_id),
        )
        row = cur.fetchone()
        if row:
            playlist_id = row[0]
            cur.execute("""
                INSERT INTO saved_playlists_content (playlist_id, track_id, position)
                VALUES (?, ?, ?)
            """, (playlist_id, track_id, pos))

    conn.commit()
    conn.close()

    bump_playlist_library_version()
    bump_playlist_active_version()

    return {"status": "added"}



@app.get("/playlist")
def get_playlist():
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()

    cur.execute("""
        SELECT p.track_id, tracks.title, tracks.artist
        FROM local_q.playlist p
        JOIN tracks ON p.track_id = tracks.id
        ORDER BY p.position ASC
    """)

    songs = cur.fetchall()
    conn.close()

    return {"songs": [{"id": s[0], "title": s[1], "artist": s[2]} for s in songs]}

# --- VIDER la PLAYLIST ---
@app.delete("/playlist/clear")
def clear_playlist():
    s = get_session()
    conn = get_db_conn()
    cur = conn.cursor()
    
    cur.execute("DELETE FROM local_q.playlist")
    
    if not s.is_temporary_playlist and s.current_playlist_name and s.current_playlist_name != "Playlist":
        try:
            cur.execute(
                "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
                (s.current_playlist_name, s.user_id),
            )
            row = cur.fetchone()
            if row:
                playlist_id = row[0]
                cur.execute("DELETE FROM saved_playlists_content WHERE playlist_id = ?", (playlist_id,))
        except Exception as e:
            print(f"Erreur lors du vidage de la sauvegarde : {e}")

    conn.commit()
    conn.close()

    bump_playlist_library_version()
    bump_playlist_active_version()

    return {"status": "cleared", "playlist_name": s.current_playlist_name}



# --- GESTION DES PLAYLISTS SAUVEGARDÉES ---
@app.post("/api/playlists/create")
async def create_new_playlist_db(request: Request):
    s = get_session()
    data = await request.json()
    name = (data.get('name') or '').strip()
    
    if not name:
        return {"error": "Nom manquant"}

    conn = get_db_conn()
    c = conn.cursor()
    try:
        c.execute(
            "INSERT OR IGNORE INTO saved_playlists_info (name, owner_id, is_shared) VALUES (?, ?, 0)",
            (name, s.user_id),
        )
        c.execute(
            "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
            (name, s.user_id),
        )
        playlist_id = c.fetchone()[0]

        c.execute("DELETE FROM local_q.playlist")

        s.current_playlist_name = name
        s.is_temporary_playlist = False
        
        conn.commit()

        bump_playlist_library_version()
        bump_playlist_active_version()

        return {"status": "success", "id": playlist_id, "name": name}
    except Exception as e:
        return {"error": str(e)}
    finally:
        conn.close()


@app.post('/api/playlists/save')
async def save_playlist(request: Request):
    s = get_session()
    data = await request.json()
    name = (data.get('name') or '').strip()
    activate = bool(data.get('activate', False))
    
    if not name:
        return {"error": "Nom manquant"}

    conn = get_db_conn()
    c = conn.cursor()
    try:
        c.execute(
            "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
            (name, s.user_id),
        )
        row = c.fetchone()

        if row:
            playlist_id = row[0]
            c.execute("DELETE FROM saved_playlists_content WHERE playlist_id = ?", (playlist_id,))
        else:
            c.execute(
                "INSERT INTO saved_playlists_info (name, owner_id, is_shared) VALUES (?, ?, 0)",
                (name, s.user_id),
            )
            playlist_id = c.lastrowid

        c.execute("SELECT track_id, position FROM local_q.playlist ORDER BY position")
        current_tracks = c.fetchall()

        for idx, track in enumerate(current_tracks, start=1):
            c.execute("""
                INSERT INTO saved_playlists_content (playlist_id, track_id, position)
                VALUES (?, ?, ?)
            """, (playlist_id, track[0], idx))

        if activate:
            s.current_playlist_name = name
            s.is_temporary_playlist = False

        conn.commit()

        bump_playlist_library_version()
        if activate:
            bump_playlist_active_version()

        return {"status": "success", "message": "Playlist enregistrée", "playlist_name": s.current_playlist_name, "is_temporary_playlist": s.is_temporary_playlist}

    except Exception as e:
        print(f"Erreur SQL: {e}")
        return {"error": str(e)}
    finally:
        conn.close()


@app.get("/api/playlists")
def list_saved_playlists():
    """Renvoie la liste des playlists de l'utilisateur et des playlists partagées."""
    uid = get_current_user_id()
    conn = get_db_conn(readonly=True)
    c = conn.cursor()
    c.execute("""
        SELECT info.id, info.name, info.created_at, COUNT(content.id),
               COALESCE(info.play_count, 0), info.owner_id, COALESCE(info.is_shared, 0),
               COALESCE(u.username, '')
        FROM saved_playlists_info info
        LEFT JOIN saved_playlists_content content ON info.id = content.playlist_id
        LEFT JOIN users u ON u.id = info.owner_id
        WHERE info.owner_id = ? OR COALESCE(info.is_shared, 0) = 1
        GROUP BY info.id
        ORDER BY info.created_at DESC
    """, (uid,))
    rows = c.fetchall()
    conn.close()
    return {
        "playlists": [
            {
                "id": r[0],
                "name": r[1],
                "date": r[2],
                "count": r[3],
                "play_count": r[4],
                "owner_id": r[5],
                "is_shared": bool(r[6]),
                "owner_name": r[7],
                "is_owner": r[5] == uid,
            }
            for r in rows
        ]
    }

def _increment_playlist_play_count(playlist_id: int):
    try:
        wconn = get_db_conn(readonly=False, attach_local_queue=False)
        try:
            wconn.execute(
                "UPDATE saved_playlists_info SET play_count = COALESCE(play_count, 0) + 1 WHERE id = ?",
                (playlist_id,),
            )
            wconn.commit()
        finally:
            wconn.close()
        db_config.invalidate_read_cache()
    except Exception as e:
        print(f">>> Warn play_count increment: {e}")

@app.post("/api/playlists/load")
async def load_saved_playlist(data: dict):
    s = get_session()
    playlist_id = data.get("id")
    if not playlist_id:
        return {"error": "ID de playlist manquant"}

    conn = get_db_conn(readonly=False)
    c = conn.cursor()
    try:
        c.execute(
            "SELECT name, owner_id FROM saved_playlists_info WHERE id = ? AND (owner_id = ? OR COALESCE(is_shared, 0) = 1)",
            (playlist_id, s.user_id),
        )
        res_name = c.fetchone()
        if not res_name:
            return {"error": "Playlist introuvable ou accès refusé"}

        s.current_playlist_name = res_name[0]
        # Si on charge une playlist partagée d'un autre user, on passe en mode lecture seule (temporaire) pour ne pas écraser sa playlist
        s.is_temporary_playlist = (res_name[1] != s.user_id)

        c.execute("DELETE FROM local_q.playlist")
        c.execute("DELETE FROM local_q.shuffled_playlist")
        c.execute("DELETE FROM local_q.playlist_album")
        
        s.shuffle_mode = False

        c.execute("""
            INSERT INTO local_q.playlist (track_id, position)
            SELECT track_id, position 
            FROM saved_playlists_content 
            WHERE playlist_id = ?
            ORDER BY position ASC
        """, (playlist_id,))

        conn.commit()
        bump_playlist_active_version()
        bump_playlist_library_version()
        threading.Thread(target=_increment_playlist_play_count, args=(playlist_id,), daemon=True).start()
        return {"status": "success"}
    except Exception as e:
        bump_playlist_active_version()
        return {"error": str(e)}
    finally:
        conn.close()


@app.post("/api/playlists/append")
async def append_saved_playlist(data: dict):
    """Ajoute une playlist à la suite de la file locale et bascule en mode mix temporaire verrouillé."""
    s = get_session()
    playlist_id = data.get("id")
    if not playlist_id:
        return {"error": "ID de playlist manquant"}

    conn = get_db_conn(readonly=False)
    c = conn.cursor()
    try:
        c.execute(
            "SELECT name FROM saved_playlists_info WHERE id = ? AND (owner_id = ? OR COALESCE(is_shared, 0) = 1)",
            (playlist_id, s.user_id),
        )
        res_name = c.fetchone()
        if not res_name:
            return {"error": "Playlist introuvable"}
        added_name = res_name[0]

        c.execute(
            "SELECT track_id FROM saved_playlists_content WHERE playlist_id = ? ORDER BY position ASC",
            (playlist_id,),
        )
        tracks_to_add = [r[0] for r in c.fetchall()]

        c.execute("SELECT COALESCE(MAX(position), 0) FROM local_q.playlist")
        max_pos = c.fetchone()[0] or 0

        for offset, tid in enumerate(tracks_to_add, start=1):
            c.execute(
                "INSERT INTO local_q.playlist (track_id, position) VALUES (?, ?)",
                (tid, max_pos + offset),
            )

        if s.shuffle_mode and tracks_to_add:
            c.execute("SELECT COALESCE(MAX(position), 0) FROM local_q.shuffled_playlist")
            shuf_max = c.fetchone()[0] or 0
            shuffled_new = list(tracks_to_add)
            random.shuffle(shuffled_new)
            for offset, tid in enumerate(shuffled_new, start=1):
                c.execute(
                    "INSERT INTO local_q.shuffled_playlist (track_id, position) VALUES (?, ?)",
                    (tid, shuf_max + offset),
                )

        if not s.current_playlist_name or s.current_playlist_name == "Playlist":
            s.current_playlist_name = f"Mix : {added_name}"
        elif s.current_playlist_name.startswith("Mix : "):
            s.current_playlist_name = f"{s.current_playlist_name} + {added_name}"
        else:
            s.current_playlist_name = f"Mix : {s.current_playlist_name} + {added_name}"

        s.is_temporary_playlist = True
        conn.commit()
        bump_playlist_active_version()
        bump_playlist_library_version()
        threading.Thread(target=_increment_playlist_play_count, args=(playlist_id,), daemon=True).start()
        return {
            "status": "success",
            "playlist_name": s.current_playlist_name,
            "is_temporary_playlist": True,
            "added": len(tracks_to_add),
        }
    except Exception as e:
        return {"error": str(e)}
    finally:
        conn.close()


@app.post("/api/playlists/share")
def toggle_share_playlist(data: dict):
    """Active ou désactive le partage d'une playlist (propriétaire ou admin)."""
    u = get_current_user()
    playlist_id = data.get("id")
    is_shared = 1 if data.get("is_shared") else 0
    if not playlist_id:
        raise HTTPException(status_code=400, detail="ID de playlist manquant")

    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        row = conn.execute("SELECT owner_id FROM saved_playlists_info WHERE id = ?", (playlist_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Playlist introuvable")
        if row[0] != u["id"] and u["role"] != "admin":
            raise HTTPException(status_code=403, detail="Action réservée au propriétaire")

        conn.execute("UPDATE saved_playlists_info SET is_shared = ? WHERE id = ?", (is_shared, playlist_id))
        conn.commit()
        bump_playlist_library_version()
        return {"status": "success", "is_shared": bool(is_shared)}
    finally:
        conn.close()


@app.delete("/api/playlists/{playlist_id}")
def delete_saved_playlist(playlist_id: int):
    """Supprime définitivement une playlist du catalogue (propriétaire ou admin)."""
    u = get_current_user()
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        c = conn.cursor()
        row = c.execute("SELECT owner_id FROM saved_playlists_info WHERE id = ?", (playlist_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Playlist introuvable")
        if row[0] != u["id"] and u["role"] != "admin":
            raise HTTPException(status_code=403, detail="Action réservée au propriétaire")

        c.execute("DELETE FROM saved_playlists_info WHERE id = ?", (playlist_id,))
        conn.commit()
        bump_playlist_library_version()
        return {"status": "deleted"}
    finally:
        conn.close()

@app.post("/api/playlists/rename")
def rename_saved_playlist(data: dict):
    u = get_current_user()
    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        playlist_id = data.get("id")
        new_name = (data.get("name") or "").strip()
        
        if not playlist_id or not new_name:
            return {"error": "Paramètres manquants"}

        c = conn.cursor()
        row = c.execute("SELECT owner_id FROM saved_playlists_info WHERE id = ?", (playlist_id,)).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="Playlist introuvable")
        if row[0] != u["id"] and u["role"] != "admin":
            raise HTTPException(status_code=403, detail="Action réservée au propriétaire")

        c.execute("UPDATE saved_playlists_info SET name = ? WHERE id = ?", (new_name, playlist_id))
        conn.commit()

        bump_playlist_library_version()
        return {"status": "success"}

    except HTTPException:
        raise
    except Exception as e:
        print(f"Erreur Rename: {e}")
        return {"error": str(e)}
    finally:
        conn.close()


def _to_relative_music_path(full_path: str) -> str:
    """Convertit un chemin piste absolu (Windows UNC ou Linux /music) en chemin relatif normalisé '/'."""
    p = (full_path or "").replace("\\", "/").strip()
    music_base = (MUSIC_FOLDER or "").replace("\\", "/").rstrip("/") + "/"
    candidates = [music_base, "//192.168.0.3/music/", "/music/"]
    p_low = p.lower()
    for prefix in candidates:
        if prefix and prefix != "/" and p_low.startswith(prefix.lower()):
            return p[len(prefix):].lstrip("/")
    return p.lstrip("/")


@app.get("/api/playlists/export")
def export_saved_playlists(playlist_id: int = None):
    """Exporte les playlists au format JSON portable (rel_path + hash)."""
    uid = get_current_user_id()
    conn = get_db_conn(readonly=True, attach_local_queue=False)
    try:
        c = conn.cursor()
        if playlist_id is not None:
            c.execute(
                """SELECT id, name, created_at, COALESCE(play_count, 0), COALESCE(is_shared, 0)
                   FROM saved_playlists_info
                   WHERE id = ? AND (owner_id = ? OR COALESCE(is_shared, 0) = 1)""",
                (playlist_id, uid),
            )
        else:
            c.execute(
                """SELECT id, name, created_at, COALESCE(play_count, 0), COALESCE(is_shared, 0)
                   FROM saved_playlists_info
                   WHERE owner_id = ?
                   ORDER BY id ASC""",
                (uid,),
            )
        pl_rows = c.fetchall()

        exported = []
        for pid, name, created_at, play_count, is_shared in pl_rows:
            t_rows = c.execute(
                """SELECT t.path, COALESCE(t.hash, ''), COALESCE(t.title, ''), COALESCE(t.artist, ''), COALESCE(t.album, '')
                   FROM saved_playlists_content spc
                   JOIN tracks t ON t.id = spc.track_id
                   WHERE spc.playlist_id = ?
                   ORDER BY spc.position ASC""",
                (pid,),
            ).fetchall()
            exported.append({
                "name": name,
                "created_at": created_at,
                "play_count": int(play_count or 0),
                "is_shared": bool(is_shared),
                "tracks": [
                    {
                        "rel_path": _to_relative_music_path(r[0]),
                        "hash": r[1],
                        "title": r[2],
                        "artist": r[3],
                        "album": r[4],
                    }
                    for r in t_rows
                ],
            })

        return {"version": 1, "playlists": exported}
    finally:
        conn.close()


@app.post("/api/playlists/import")
def import_saved_playlists(data: dict):
    """Importe des playlists au format JSON portable en résolvant rel_path puis hash."""
    uid = get_current_user_id()
    playlists = data.get("playlists")
    if not isinstance(playlists, list):
        raise HTTPException(status_code=400, detail="Format invalide : 'playlists' attendu")
    mode = data.get("mode", "overwrite")  # "overwrite" | "skip"
    force_shared = data.get("is_shared")

    conn = get_db_conn(readonly=False, attach_local_queue=False)
    try:
        c = conn.cursor()
        by_rel = {}
        by_hash = {}
        for tid, path, h in c.execute("SELECT id, path, hash FROM tracks"):
            rel = _to_relative_music_path(path).casefold()
            if rel and rel not in by_rel:
                by_rel[rel] = tid
            if h and h not in by_hash:
                by_hash[h] = tid

        imported_count = 0
        skipped_count = 0
        matched_tracks = 0
        missing_tracks = 0
        missing_samples = []

        for pl in playlists:
            name = (pl.get("name") or "").strip()
            if not name:
                continue
            is_shared = int(bool(force_shared if force_shared is not None else pl.get("is_shared", 0)))
            play_count = int(pl.get("play_count") or 0)

            existing = c.execute(
                "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
                (name, uid),
            ).fetchone()

            if existing and mode == "skip":
                skipped_count += 1
                continue

            if existing:
                pid = existing[0]
                c.execute("DELETE FROM saved_playlists_content WHERE playlist_id = ?", (pid,))
                c.execute(
                    "UPDATE saved_playlists_info SET is_shared = ?, play_count = MAX(COALESCE(play_count, 0), ?) WHERE id = ?",
                    (is_shared, play_count, pid),
                )
            else:
                c.execute(
                    "INSERT INTO saved_playlists_info (name, play_count, owner_id, is_shared) VALUES (?, ?, ?, ?)",
                    (name, play_count, uid, is_shared),
                )
                pid = c.lastrowid

            pos = 1
            for item in pl.get("tracks", []):
                rel = (item.get("rel_path") or "").replace("\\", "/").lstrip("/").casefold()
                h = item.get("hash") or ""
                tid = by_rel.get(rel) or (by_hash.get(h) if h else None)
                if tid is not None:
                    c.execute(
                        "INSERT INTO saved_playlists_content (playlist_id, track_id, position) VALUES (?, ?, ?)",
                        (pid, tid, pos),
                    )
                    pos += 1
                    matched_tracks += 1
                else:
                    missing_tracks += 1
                    if len(missing_samples) < 10:
                        missing_samples.append(item.get("rel_path") or item.get("title") or "?")

            imported_count += 1

        conn.commit()
        bump_playlist_library_version()
        return {
            "status": "success",
            "playlists_imported": imported_count,
            "playlists_skipped": skipped_count,
            "tracks_matched": matched_tracks,
            "tracks_missing": missing_tracks,
            "missing_samples": missing_samples,
        }
    finally:
        conn.close()



@app.delete("/playlist/remove/{track_id}")
def remove_from_playlist(track_id: int):
    s = get_session()
    conn = get_db_conn()
    cur = conn.cursor()

    cur.execute("DELETE FROM local_q.playlist WHERE track_id = ?", (track_id,))

    if not s.is_temporary_playlist:
        cur.execute(
            "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
            (s.current_playlist_name, s.user_id),
        )
        row = cur.fetchone()
        if row:
            playlist_id = row[0]
            cur.execute("DELETE FROM saved_playlists_content WHERE playlist_id = ? AND track_id = ?", (playlist_id, track_id))

    conn.commit()
    conn.close()

    bump_playlist_library_version()
    bump_playlist_active_version()

    return {"status": "removed"}



# --- SHUFFLE ---
@app.post("/shuffle/enable")
def enable_shuffle():
    s = get_session()
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()

    cur.execute("SELECT track_id FROM local_q.playlist ORDER BY position ASC")
    rows = cur.fetchall()
    track_ids = [r[0] for r in rows]

    cur.execute("DELETE FROM local_q.shuffled_playlist")

    if track_ids:
        random.shuffle(track_ids)
        for idx, tid in enumerate(track_ids, start=1):
            cur.execute(
                "INSERT INTO local_q.shuffled_playlist (track_id, position) VALUES (?, ?)",
                (tid, idx),
            )

    conn.commit()
    conn.close()

    s.shuffle_mode = True
    return {"status": "enabled", "count": len(track_ids)}

@app.post("/shuffle/disable")
def disable_shuffle():
    s = get_session()
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    cur.execute("DELETE FROM local_q.shuffled_playlist")
    conn.commit()
    conn.close()

    s.shuffle_mode = False
    return {"status": "disabled"}

@app.get("/shuffle/status")
def shuffle_status():
    return {"shuffle": get_session().shuffle_mode}


# --- REPEAT ---
@app.post("/repeat/cycle")
def cycle_repeat():
    s = get_session()
    order = ["off", "all", "one"]
    idx = order.index(s.repeat_mode) if s.repeat_mode in order else 0
    s.repeat_mode = order[(idx + 1) % len(order)]
    return {"repeat": s.repeat_mode}


@app.get("/repeat/status")
def repeat_status():
    return {"repeat": get_session().repeat_mode}


# Route pour obtenir la prochaine chanson
from fastapi import Query
from typing import Union

@app.get("/next")
def get_next(current_id: str = Query(None)):
    s = get_session()
    
    target_id = current_id
    if current_id in [None, "undefined", "", "null"]:
        target_id = s.current_playing_id

    print(f">>> ROUTE /next (User {s.user_id}): Cible actuelle = {target_id} | repeat={s.repeat_mode}")

    # --- CAS REPEAT ONE ---
    if s.repeat_mode == "one" and target_id not in [None, "undefined", "", "null"]:
        if s.current_source == "playlist_folder" or str(target_id).startswith("folder_"):
            try:
                idx_actuel = int(str(target_id).split("_")[1]) if "folder_" in str(target_id) else (s.current_folder_index or 0)
                return play_folder_track_pos(idx_actuel)
            except Exception:
                pass
        elif s.current_mode == "folder":
            play_song_by_path(str(target_id))
            return {"status": "playing", "mode": "folder", "id": target_id}
        else:
            conn = get_db_conn(readonly=True)
            res = conn.execute("SELECT path FROM tracks WHERE id=?", (target_id,)).fetchone()
            conn.close()
            if res:
                return universal_player(res[0], s.current_mode, int(target_id))

    # --- CAS MODE FOLDER ---
    if s.current_source == "playlist_folder" or (target_id and str(target_id).startswith("folder_")):
        try:
            if target_id and "folder_" in str(target_id):
                idx_actuel = int(str(target_id).split("_")[1])
            else:
                idx_actuel = s.current_folder_index if s.current_folder_index is not None else 0
            
            new_index = idx_actuel + 1
            conn = get_db_conn(readonly=True)
            cur = conn.cursor()
            cur.execute("SELECT position FROM local_q.playlist_folder WHERE position = ?", (new_index,))
            exists = cur.fetchone()
            conn.close()
            
            if exists:
                return play_folder_track_pos(new_index)
            else:
                return play_folder_track_pos(0)
        except Exception as e:
            print(f"Erreur calcul Next Folder: {e}")
            return play_folder_track_pos(0)

    # --- CAS CLASSIQUE ---
    next_data = handle_next(target_id)
    if next_data and "id" in next_data:
        conn = get_db_conn(readonly=True)
        res = conn.execute("SELECT path FROM tracks WHERE id=?", (next_data["id"],)).fetchone()
        conn.close()
        if res:
            return universal_player(res[0], s.current_mode, next_data["id"])

    return {"status": "end"}

@app.get("/previous")
def get_previous(current_id: str = Query(None)):
    s = get_session()
    
    target_id = current_id
    if target_id in [None, "undefined", "", "null"]:
        target_id = str(s.current_playing_id)

    # --- CAS LOGIQUE DOSSIER ---
    if "folder_" in str(target_id):
        try:
            idx_actuel = int(str(target_id).split("_")[1])
            new_index = max(0, idx_actuel - 1)
            return play_folder_track_pos(new_index)
        except Exception as e:
            print(f">>> Erreur Prev Folder : {e}")
            return play_folder_track_pos(0)

    # --- CAS LOGIQUE BDD CLASSIQUE ---
    prev_data = handle_previous(target_id)
    if prev_data and "id" in prev_data:
        conn = get_db_conn(readonly=True)
        res = conn.execute("SELECT path FROM tracks WHERE id=?", (prev_data["id"],)).fetchone()
        conn.close()
        if res:
            return universal_player(res[0], s.current_mode, prev_data["id"])

    return {"status": "start", "message": "Début de liste"}

# VIDER la TABLE ALBUM (avant d'en charger un nouveau)
@app.post("/api/clear_album_table")
def clear_album_table():
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    cur.execute("DELETE FROM local_q.playlist_album")
    conn.commit()
    conn.close()
    return {"status": "cleared"}

#récupérer les covers
@app.get("/cover/{track_id}")
async def get_cover(track_id: int):
    conn = get_db_conn(readonly=True)
    cursor = conn.cursor()
    # On récupère le chemin de la pochette pour ce morceau
    cursor.execute("SELECT cover_path FROM tracks WHERE id = ?", (track_id,))
    row = cursor.fetchone()
    conn.close()

    if row and row[0]:
        cover_path = row[0]
        if os.path.exists(cover_path):
            return FileResponse(cover_path)
    
    # Si pas d'image, on envoie une image par défaut
    default_cover = os.path.join(STATIC_PATH, "default_cover.png")
    if os.path.exists(default_cover):
        return FileResponse(default_cover)
    raise HTTPException(status_code=404, detail="Cover not found")

# --- STREAMING AUDIO POUR LE NAVIGATEUR (RELAY) ---

@app.get("/stream/track/{track_id}")
async def stream_track(track_id: int):
    conn = get_db_conn(readonly=True)
    cursor = conn.cursor()
    cursor.execute("SELECT path FROM tracks WHERE id = ?", (track_id,))
    row = cursor.fetchone()
    conn.close()
    if row and row[0] and os.path.exists(row[0]):
        return FileResponse(row[0])
    raise HTTPException(status_code=404, detail="Track not found")

@app.get("/stream/folder/{position}")
async def stream_folder(position: int):
    conn = get_db_conn(readonly=True)
    cursor = conn.cursor()
    cursor.execute("SELECT path FROM local_q.playlist_folder WHERE position = ?", (position,))
    row = cursor.fetchone()
    conn.close()
    if row and row[0] and os.path.exists(row[0]):
        return FileResponse(row[0])
    raise HTTPException(status_code=404, detail="Folder track not found")

# Montage des fichiers statiques
app.mount("/static", StaticFiles(directory=STATIC_PATH), name="static")


# --- INFOS SUR LA LECTURE EN COURS ---

@app.get("/current_playing")
def get_current_playing():
    s = get_session()

    if s.current_source is None or s.current_source == "none":
        return {"source": "none"}

    if s.current_source == "tracks" and s.current_playing_id is not None:
        conn = get_db_conn(readonly=True)
        cur = conn.cursor()
        cur.execute("""
            SELECT title, artist, album, cover_path
            FROM tracks
            WHERE id = ?
        """, (s.current_playing_id,))
        row = cur.fetchone()
        conn.close()

        if row:
            title, artist, album, cover_path = row
            return {
                "source": "tracks",
                "id": s.current_playing_id,
                "title": title,
                "artist": artist,
                "album": album,
                "cover_path": cover_path
            }

        return {"source": "tracks", "error": "Track not found"}

    if s.current_source == "folder_show" and s.current_folder_index >= 0:
        conn = get_db_conn(readonly=True)
        cur = conn.cursor()
        cur.execute("""
            SELECT title, artist, album, cover_url
            FROM folder_show
            WHERE position = ?
        """, (s.current_folder_index,))
        row = cur.fetchone()
        conn.close()

        if row:
            title, artist, album, cover_url = row
            return {
                "source": "folder_show",
                "position": s.current_folder_index,
                "title": title,
                "artist": artist,
                "album": album,
                "cover_url": cover_url
            }

        return {"source": "folder_show", "error": "Track not found"}

    return {"source": "none"}


# **************************************************************** EXPLORATION FICHIERS **********************************************************************

def natural_key(text):
    """
    Clé de tri pour un tri naturel (Ex: 1, 2, 10 au lieu de 1, 10, 2).
    Sépare le texte en liste de chaînes et d'entiers.
    """
    return [int(c) if c.isdigit() else c.lower() for c in re.split('([0-9]+)', str(text))]


def _build_folder_prefix(rel_path: str = "") -> str:
    """Construit un préfixe dossier natif (os.sep) sous MUSIC_FOLDER."""
    clean_rel = (rel_path or "").replace("\\", "/").strip("/")
    base = os.path.normpath(MUSIC_FOLDER)
    prefix = os.path.join(base, *clean_rel.split("/")) if clean_rel else base
    if not prefix.endswith(os.sep):
        prefix += os.sep
    return prefix


@app.get("/api/files/browse")
def browse_files(path: str = ""):
    sep = os.sep
    search_prefix = _build_folder_prefix(path)

    items = []
    try:
        conn = get_db_conn(readonly=True)
        cur = conn.cursor()

        cur.execute("SELECT path, full FROM tracks WHERE full != 1")
        error_map = {row[0]: row[1] for row in cur.fetchall()}

        # --- 1. DOSSIERS ---
        query_dirs = """
            SELECT DISTINCT 
                SUBSTR(path, LENGTH(?) + 1, INSTR(SUBSTR(path, LENGTH(?) + 1), ?) - 1) as subfolder
            FROM tracks 
            WHERE path LIKE ? || '%' || ? || '%'
        """
        cur.execute(query_dirs, (search_prefix, search_prefix, sep, search_prefix, sep))
        
        for row in cur.fetchall():
            folder_name = row[0]
            if folder_name:
                full_folder_path = os.path.join(search_prefix, folder_name)
                relevant_errors = [status for p, status in error_map.items() if p.startswith(full_folder_path)]
                folder_status = min(relevant_errors) if relevant_errors else 1

                rel_joined = "/".join(p for p in [path.replace("\\", "/").strip("/"), folder_name] if p)
                items.append({
                    "name": folder_name, 
                    "type": "directory",
                    "path": rel_joined,
                    "status": int(folder_status) 
                })

        # --- 2. FICHIERS ---
        query_files = """
            SELECT id, path, artist, full 
            FROM tracks 
            WHERE path LIKE ? || '%' 
            AND SUBSTR(path, LENGTH(?) + 1) NOT LIKE '%' || ? || '%'
        """
        cur.execute(query_files, (search_prefix, search_prefix, sep))
        
        for row in cur.fetchall():
            items.append({
                "id": row[0],
                "name": os.path.basename(row[1]),
                "type": "file",
                "path": row[1],
                "artist": row[2],
                "status": row[3]
            })

        conn.close()
        items.sort(key=lambda x: (x['type'] != 'directory', natural_key(x['name'])))
        p_path = "/".join(path.replace("\\", "/").strip("/").split("/")[:-1])
        
        return {"items": items, "parent_path": p_path}
    except Exception as e:
        print(f"Erreur browse_files: {e}")
        return {"error": str(e)}


# *********************************************** Lecture en mode FOLDER  ******************************************************
# --- NOUVELLE ROUTE POUR LE MODE DOSSIER ---
@app.get("/play_folder")
def play_folder_track(path: str, device: str = None):
    """Force le mode folder et joue un fichier par son chemin."""
    s = get_session()
    s.current_mode = "folder"
    s.current_source = "playlist_folder"
    s.current_playing_id = path
    play_song_by_path(path)
    return {"status": "playing_folder", "path": path}


@app.get("/folder_show/play/{position}")
def play_folder_track_pos(position: int, device: str = None):
    s = get_session()
    print(f">>> FOLDER PLAY (User {s.user_id}): Position {position}")
    
    conn = get_db_conn(readonly=True)
    cur = conn.cursor()

    try:
        cur.execute("DELETE FROM local_q.playlist_folder")
        cur.execute("""
            INSERT INTO local_q.playlist_folder (position, title, artist, album, path, cover_path)
            SELECT 
                ROW_NUMBER() OVER (ORDER BY id) - 1 AS position,
                title, artist, album, path, cover_path
            FROM folder_show
            ORDER BY id ASC
        """)
        conn.commit()

        cur.execute("SELECT path FROM local_q.playlist_folder WHERE position = ?", (position,))
        row = cur.fetchone()
        
        if row:
            file_path = row[0]
            s.current_folder_index = position
            s.current_source = "playlist_folder"
            return universal_player(file_path, "folder", position, device)
            
        return {"status": "error", "message": "Position non trouvée"}

    except Exception as e:
        print(f"Erreur dans play_folder_track_pos: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()

# *********************************************** Lire toutl'album en mode FOLDER  ******************************************************
@app.post("/api/play_folder_now")
async def play_folder_now(data: dict):
    folder_path = data.get("path")
    if not folder_path:
        return {"error": "Path manquant"}

    search_path = _build_folder_prefix(folder_path)

    conn = get_db_conn(readonly=True)
    cur = conn.cursor()

    try:
        cur.execute("""
            SELECT id, path FROM tracks 
            WHERE path LIKE ? || '%' 
            ORDER BY path ASC
        """, (search_path,))
        rows = cur.fetchall()

        if not rows:
            return {"error": "Dossier vide ou introuvable"}

        # Conversion et Tri Naturel sur le chemin (path)
        # rows est une liste de tuples (id, path)
        track_list = [{"id": r[0], "path": r[1]} for r in rows]
        track_list.sort(key=lambda x: natural_key(os.path.basename(x['path'])))

        # On vide la table
        cur.execute("DELETE FROM local_q.playlist_album")
        
        # INSERTION AVEC POSITION
        # On utilise enumerate pour générer l'index (0, 1, 2...)
        for index, track in enumerate(track_list):
            cur.execute("""
                INSERT INTO local_q.playlist_album (track_id, position) 
                VALUES (?, ?)
            """, (track['id'], index))
        
        conn.commit()

        # On retourne le premier ID pour lancer la lecture
        return {"first_id": track_list[0]['id']}

    except Exception as e:
        print(f"Erreur play_folder_now: {e}")
        return {"error": str(e)}
    finally:
        conn.close()

#Mettre la liste ci-dessous dans la playlist 
@app.get("/api/folder/get_all_ids")
def get_folder_ids(path: str):
    search_path = _build_folder_prefix(path)

    conn = get_db_conn(readonly=True)
    cur = conn.cursor()
    cur.execute("SELECT id FROM tracks WHERE path LIKE ? || '%' ORDER BY path ASC", (search_path,))
    ids = [row[0] for row in cur.fetchall()]
    conn.close()
    
    return {"ids": ids}

#Ajouter la liste du repertoire dans la playlist
@app.post("/api/folder/add_to_playlist")
async def add_folder_to_playlist_db(data: dict):
    s = get_session()
    path = data.get("path")
    
    if not path:
        return {"status": "error", "message": "Chemin manquant"}

    conn = get_db_conn()
    cur = conn.cursor()

    try:
        search_path = _build_folder_prefix(path)
        
        cur.execute("SELECT id FROM tracks WHERE path LIKE ? || '%' ORDER BY path ASC", (search_path,))
        track_ids = [row[0] for row in cur.fetchall()]

        if not track_ids:
            return {"status": "error", "message": "Aucun morceau trouvé"}

        cur.execute("SELECT COALESCE(MAX(position), 0) + 1 FROM local_q.playlist")
        pos_p = cur.fetchone()[0]

        playlist_id = None
        if not s.is_temporary_playlist:
            cur.execute(
                "SELECT id FROM saved_playlists_info WHERE name = ? AND owner_id = ?",
                (s.current_playlist_name, s.user_id),
            )
            row = cur.fetchone()
            playlist_id = row[0] if row else None

        for t_id in track_ids:
            cur.execute("INSERT INTO local_q.playlist (track_id, position) VALUES (?, ?)", (t_id, pos_p))
            if playlist_id:
                cur.execute("""
                    INSERT INTO saved_playlists_content (playlist_id, track_id, position)
                    VALUES (?, ?, ?)
                """, (playlist_id, t_id, pos_p))
            pos_p += 1
        
        conn.commit()
        bump_playlist_library_version()
        bump_playlist_active_version()
        
        return {"status": "success", "count": len(track_ids)}

    except Exception as e:
        print(f"Erreur Folder Add: {e}")
        return {"status": "error", "message": str(e)}
    finally:
        conn.close()


def universal_player(file_path, mode, identifier, device=None):
    s = get_session()
    print(f">>> PLAYER STREAM-ONLY (User {s.user_id}): Mode={mode} | Identifier={identifier}")
    
    s.current_mode = mode
    
    if mode == "folder":
        s.current_source = "playlist_folder"
        s.current_playing_id = f"folder_{identifier}"
        s.current_folder_index = identifier
    else:
        s.current_source = "tracks"
        s.current_playing_id = identifier
        s.current_folder_index = None

    track_info = {"title": "---", "artist": "---", "album": "---", "cover_path": ""}
    duration_hint = 0.0
    try:
        conn = get_db_conn(readonly=True)
        cur = conn.cursor()
        if mode == "folder":
            cur.execute("SELECT title, artist, album FROM local_q.playlist_folder WHERE position = ?", (identifier,))
            res = cur.fetchone()
        else:
            cur.execute("SELECT title, artist, album, duration FROM tracks WHERE id = ?", (identifier,))
            res = cur.fetchone()
            if res and len(res) > 3 and res[3]:
                duration_hint = float(res[3])
        
        if res:
            c_url = f"/cover_folder/{identifier}" if mode == "folder" else f"/cover/{identifier}"
            track_info = {
                "title": res[0], 
                "artist": res[1], 
                "album": res[2], 
                "cover_path": c_url
            }
        conn.close()
    except Exception as e:
        print(f"Erreur SQL Metadata: {e}")

    s.virtual_player.start(file_path, duration_hint=duration_hint)

    return {
        "status": "playing", 
        "mode": mode, 
        "id": s.current_playing_id,
        "title": track_info["title"],
        "artist": track_info["artist"],
        "album": track_info["album"],
        "cover_path": track_info["cover_path"]
    }


# MODAL INFO : infopipeline.py
from fastapi import HTTPException
from pydantic import BaseModel
import os

# Importation de tes fonctions depuis infopipeline.py
from infopipeline import get_acoustid_data, preparer_affiche_album

# Structure de la requête attendue
class InfoRequest(BaseModel):
    path: str

@app.post("/api/analyze_folder_info")
async def analyze_folder_info(request_data: InfoRequest):
    file_path = request_data.path
    
    # Fallback par défaut
    fallback = {
        "id_found": False,
        "nom_album": "Inconnu",
        "nom_artiste": "Artiste Inconnu",
        "annee": "N/A",
        "pochette": "/static/default_cover.png",
        "pochette_fallback": "/static/default_cover.png",
        "mbid_album": "N/A",
        "confiance": 0,
        "liens": {}
    }

    try:
        if not file_path or not os.path.exists(file_path):
            return {**fallback, "error": "Fichier introuvable"}

        print(f"🔍 Analyse acoustique lancée : {file_path}")

        # 1. Calcul de l'empreinte via AcoustID
        acoustid_res = get_acoustid_data(file_path)
        if not acoustid_res:
            return {**fallback, "error": "Empreinte non générée"}

        # 2. Enrichissement via MusicBrainz
        affiche = preparer_affiche_album(acoustid_res)
        if not affiche:
            return {**fallback, "error": "Non identifié sur MusicBrainz"}

        # Succès
        return {**affiche, "id_found": True}

    except Exception as e:
        print(f"❌ Erreur Pipeline : {str(e)}")
        return {**fallback, "error": str(e)}

# Route pour télécharger une meilleure cover (Syntaxe FastAPI pure)
@app.post("/download_cover") # On utilise .post au lieu de .route
async def download_cover(request: Request):
    require_admin()
    try:
        # On attend la réception du JSON
        data = await request.json()
        img_url = data.get('url')
        file_path = data.get('file_path')
        
        if not img_url or not file_path:
            return {"status": "error", "message": "Données manquantes (URL ou Chemin)"}

        # Nettoyage du chemin : on gère les éventuels // de réseau ou antislashs
        # os.path.dirname récupère le dossier du fichier mp3
        folder_path = os.path.dirname(file_path)
        
        # On définit la cible : cover.jpg
        target_path = os.path.join(folder_path, "cover.jpg")
        
        print(f"📥 Tentative de téléchargement vers : {target_path}")

        # Téléchargement de l'image (via requests)
        import requests # Assure-toi qu'il est importé
        response = requests.get(img_url, timeout=15)
        
        if response.status_code == 200:
            with open(target_path, 'wb') as f:
                f.write(response.content)
            print(f"✅ Succès ! Image enregistrée.")
            return {"status": "success", "message": "cover.jpg a été remplacé !"}
        
        return {"status": "error", "message": f"Erreur serveur image (Code {response.status_code})"}
        
    except Exception as e:
        print(f"❌ Erreur critique download_cover : {str(e)}")
        return {"status": "error", "message": str(e)}
    

######################################## ROUTE LANCER LA FULL RÉ-INDEXATION ########################################

import threading
import unicodedata
from fastapi.responses import StreamingResponse
import indexMusicinDB
import fastReIndex

@app.get("/api/run_reindex")
async def run_reindex(request: Request):
    require_admin()
    global active_scan_process
    
    # Re-attachement
    if active_scan_process and active_scan_process.is_alive():
        print("[SCAN] Re-attachement au scan Deep en cours...")
        async def reattach_stream():
            last_content = ""
            while active_scan_process and active_scan_process.is_alive():
                if await request.is_disconnected():
                    print("[SCAN] Client déconnecté (Reattach)")
                    break
                if os.path.exists(SCAN_STATUS_PATH):
                    try:
                        with open(SCAN_STATUS_PATH, "r") as f:
                            content = f.read().strip()
                            if content and content != last_content:
                                yield f"data: {content}\n\n"
                                last_content = content
                    except: pass
                await asyncio.sleep(1)
            yield "data: {\"done\": true}\n\n"
        return StreamingResponse(reattach_stream(), media_type="text/event-stream")

    def run_scan_thread():
        try:
            indexMusicinDB.run_scan()
        finally:
            db_config.release_scan_lock(DB_NAME)
            db_config.invalidate_read_cache()

    ok_lock, lock_info = db_config.acquire_scan_lock("deep", DB_NAME)
    if not ok_lock:
        host = lock_info.get("host", "un autre poste") if lock_info else "un autre poste"
        scan_t = lock_info.get("type", "scan") if lock_info else "scan"
        async def locked_stream():
            err_msg = json.dumps({"status": "error", "error": f"Indexation ({scan_t}) déjà en cours sur {host}."})
            yield f"data: {err_msg}\n\n"
            yield "data: {\"done\": true}\n\n"
        return StreamingResponse(locked_stream(), media_type="text/event-stream")

    async def generate_progress():
        global active_scan_process
        print("[SCAN] Lancement d'un nouveau scan Deep (Thread)...")
        
        if os.path.exists(SCAN_STATUS_PATH):
            try: os.remove(SCAN_STATUS_PATH)
            except: pass

        active_scan_process = threading.Thread(target=run_scan_thread)
        active_scan_process.start()
        
        last_content = ""
        while active_scan_process.is_alive():
            if await request.is_disconnected():
                print("[SCAN] Client déconnecté (Deep Scan)")
                break

            if os.path.exists(SCAN_STATUS_PATH):
                try:
                    with open(SCAN_STATUS_PATH, "r") as f:
                        content = f.read().strip()
                        if content and content != last_content:
                            yield f"data: {content}\n\n"
                            last_content = content
                except: pass
            await asyncio.sleep(1) 
        
        # Dernier check
        if os.path.exists(SCAN_STATUS_PATH) and not await request.is_disconnected():
            try:
                with open(SCAN_STATUS_PATH, "r") as f:
                     content = f.read().strip()
                     if content and content != last_content:
                        yield f"data: {content}\n\n"
            except: pass

        yield "data: {\"done\": true}\n\n"

    return StreamingResponse(generate_progress(), media_type="text/event-stream")

@app.get("/api/run_fast_reindex")
async def run_fast_reindex(request: Request):
    require_admin()
    global active_scan_process
    
    if active_scan_process and active_scan_process.is_alive():
        print("[SCAN] Re-attachement au scan Fast en cours...")
        async def reattach_stream():
            last_content = ""
            while active_scan_process and active_scan_process.is_alive():
                if await request.is_disconnected():
                    print("[SCAN] Client déconnecté (Reattach Fast)")
                    break
                if os.path.exists(FAST_SCAN_STATUS_PATH):
                    try:
                        with open(FAST_SCAN_STATUS_PATH, "r") as f:
                            content = f.read().strip()
                            if content and content != last_content:
                                yield f"data: {content}\n\n"
                                last_content = content
                    except: pass
                await asyncio.sleep(0.5)
            yield "data: {\"done\": true}\n\n"
        return StreamingResponse(reattach_stream(), media_type="text/event-stream")

    def run_fast_thread():
        try:
            fastReIndex.run_fast_scan()
        finally:
            db_config.release_scan_lock(DB_NAME)
            db_config.invalidate_read_cache()

    ok_lock, lock_info = db_config.acquire_scan_lock("fast", DB_NAME)
    if not ok_lock:
        host = lock_info.get("host", "un autre poste") if lock_info else "un autre poste"
        scan_t = lock_info.get("type", "scan") if lock_info else "scan"
        async def locked_fast_stream():
            err_msg = json.dumps({"status": "error", "error": f"Indexation ({scan_t}) déjà en cours sur {host}."})
            yield f"data: {err_msg}\n\n"
            yield "data: {\"done\": true}\n\n"
        return StreamingResponse(locked_fast_stream(), media_type="text/event-stream")

    async def generate_progress():
        global active_scan_process
        print("[SCAN] Lancement d'un nouveau scan Fast (Thread)...")
        
        if os.path.exists(FAST_SCAN_STATUS_PATH):
            try: os.remove(FAST_SCAN_STATUS_PATH)
            except: pass

        active_scan_process = threading.Thread(target=run_fast_thread)
        active_scan_process.start()
        
        last_content = ""
        while active_scan_process.is_alive():
            if await request.is_disconnected():
                print("[SCAN] Client déconnecté (Fast Scan)")
                break

            if os.path.exists(FAST_SCAN_STATUS_PATH):
                try:
                    with open(FAST_SCAN_STATUS_PATH, "r") as f:
                        content = f.read().strip()
                        if content and content != last_content:
                            yield f"data: {content}\n\n"
                            last_content = content
                except: pass
            await asyncio.sleep(0.5)
        
        if os.path.exists(FAST_SCAN_STATUS_PATH) and not await request.is_disconnected():
            try:
                with open(FAST_SCAN_STATUS_PATH, "r") as f:
                        content = f.read().strip()
                        if content and content != last_content:
                            yield f"data: {content}\n\n"
            except: pass

        yield "data: {\"done\": true}\n\n"

    return StreamingResponse(generate_progress(), media_type="text/event-stream")

# LA STATUS DE LA FULL

from fastapi import Request
import json
import os

@app.post("/api/get_tag_suggestions")
async def get_tag_suggestions(data: dict):
    print("\n[DEBUG] Route /api/get_tag_suggestions appelee")
    filepath = data.get("path")
    mbid = data.get("mbid")
    discogs_id = data.get("discogs_id")
    force_path = data.get("force_path", False)
    
    if not filepath:
        print("[DEBUG] Erreur: Path manquant")
        return {"error": "Chemin du fichier manquant"}

    try:
        t_start = time.time()
        # 1. Récupérer la liste des fichiers locaux du dossier
        print(f"[DEBUG] Appel suggestions pour: {filepath} (ForcePath: {force_path})")
        local_files = tag.get_local_files_from_dir(filepath)
        print(f"[DEBUG] {len(local_files)} fichiers locaux trouvés")
        
        # 2. Récupérer les suggestions via le moteur
        print("[DEBUG] Etape 2: poc_engine en cours...")
        remote_tracks = tag.poc_engine(filepath, manual_discogs_id=discogs_id, target_track_count=len(local_files), mbid_album=mbid, force_path_fallback=force_path)
        
        # 3. MATCHING INTELLIGENT (Duree + Fuzzy)
        print("[DEBUG] Etape 3: Matching Intelligent...")
        folder_dir = os.path.dirname(filepath)
        local_files_full_paths = [os.path.join(folder_dir, f) for f in local_files]
        
        # Si on n'a pas de suggestions (echec web), on fait une liste vide
        if not remote_tracks:
            remote_tracks = []
            
        matched_pairs = tag.match_files_to_tracks(local_files_full_paths, remote_tracks)
        
        duration = time.time() - t_start
        print(f"[DEBUG] Suggestions terminées en {duration:.2f}s ({len(matched_pairs)} paires)")
        
        return {
            "matched_pairs": matched_pairs,
            "mbid_album": mbid
        }
    except Exception as e:
        print(f"[DEBUG] ERREUR CRITIQUE API: {e}")
        return {"error": str(e)}

@app.post("/api/apply_tags")
async def apply_tags(data: dict):
    require_admin()
    print("\n[DEBUG] Route /api/apply_tags appelee")
    folder_path = data.get("folder_path")
    mappings = data.get("mappings") # Liste de {file: "filename", metadata: {...}}
    rename_files = data.get("rename_files", False) # Nouveau flag
    
    if not mappings:
        return {"error": "Aucune modification à appliquer"}

    results = []
    success_count = 0
    
    for item in mappings:
        filename = item.get("file")
        metadata = item.get("metadata")
        track_number = item.get("track_number") # Récupéré depuis l'input utilisateur

        # On reconstruit le chemin complet
        full_path = os.path.join(os.path.dirname(folder_path), filename)
        
        # 1. APPLICATION DES TAGS (Sur le fichier d'origine)
        ok, msg = tag.apply_metadata_to_file(full_path, metadata)
        
        current_path = full_path
        
        # 2. RENOMMAGE (Optionnel et si tag OK)
        if ok and rename_files and track_number and metadata.get("title"):
             try:
                # Format: 01 - Titre.mp3
                # Extension d'origine
                _, ext = os.path.splitext(filename)
                
                # Nettoyage du titre pour être un nom de fichier valide
                import re
                safe_title = re.sub(r'[\\/*?:"<>|]', "", metadata["title"])
                
                new_filename = f"{int(track_number):02d} - {safe_title}{ext}"
                new_full_path = os.path.join(os.path.dirname(folder_path), new_filename)
                
                # On renomme seulement si le nom change
                if new_full_path != current_path:
                    os.rename(current_path, new_full_path)
                    print(f"[RENAME] {filename} -> {new_filename}")
                    msg += f" + Renommé en {new_filename}"
             except Exception as e:
                print(f"[RENAME ERROR] {e}")
                msg += f" (Erreur renommage: {e})"

        if ok:
            success_count += 1
        results.append({"file": filename, "status": "ok" if ok else "error", "message": msg})
    
    if success_count > 0:
        try:
            target_dir = folder_path if os.path.isdir(folder_path) else os.path.dirname(folder_path)
            if os.name == "nt":
                ps_target = target_dir.replace('/', '\\')
                ps_cmd = f'(Get-Item -LiteralPath "{ps_target}").LastWriteTime = Get-Date'
                subprocess.run(["powershell", "-Command", ps_cmd], capture_output=True, text=True, check=False)
            else:
                os.utime(target_dir, None)
        except Exception as e:
            print(f"[DEBUG] Erreur lors du refresh mtime : {e}")

    return {
        "status": "success" if success_count > 0 else "error",
        "message": f"{success_count} fichiers mis à jour sur {len(mappings)}",
        "details": results
    }

@app.get("/scan_status")
async def get_scan_status(request: Request):
    global active_scan_process
    status_file = SCAN_STATUS_PATH
    
    # On vérifie si le process est réellement actif dans l'OS
    is_running_now = active_scan_process is not None and active_scan_process.is_alive()
    
    if os.path.exists(status_file):
        try:
            with open(status_file, "r") as f:
                data = json.load(f)
                data["is_active"] = is_running_now
                return data
        except:
            pass
            
    return {"status": "idle", "current": 0, "total": 0, "is_active": is_running_now}

@app.get("/api/fast_scan_status")
async def get_fast_scan_status():
    global active_scan_process
    status_file = FAST_SCAN_STATUS_PATH
    is_running_now = active_scan_process is not None and active_scan_process.is_alive()
    
    if os.path.exists(status_file):
        try:
            with open(status_file, "r") as f:
                data = json.load(f)
                data["is_active"] = is_running_now
                return data
        except:
            pass
    return {"status": "idle", "current": 0, "total": 0, "is_active": is_running_now}


# --- API SETTINGS (CONFIGURATION) ---
@app.get("/api/settings")
async def get_settings():
    """Renvoie la configuration actuelle (env ou défaut)"""
    return {
        "music_folder": os.getenv("MUSIC_FOLDER", r"\\192.168.0.3\music"),
        "db_path": os.getenv("DB_PATH", ""),
        "resolved_db_path": DB_NAME,
        "musicbrainz_email": os.getenv("MUSICBRAINZ_EMAIL", "ddrtsdr@yahoo.fr"),
        "acoustid_api_key": os.getenv("ACOUSTID_API_KEY", "hLiR6XeAeq")
    }

@app.get("/api/browse")
async def get_browse(path: str = "", include_files: str = ""):
    """
    Parcourt les dossiers (et optionnellement les fichiers filtrés par extension) du serveur.
    - Si path vide : liste instantanément les lecteurs sous Windows via GetLogicalDrives().
    - Sinon : retourne les sous-dossiers et fichiers correspondants.
    """
    folders = []
    files = []
    current = (path or "").strip()
    parent = ""

    try:
        # 1. Racine (Liste des lecteurs sans toucher le réseau)
        if not current:
            if os.name == 'nt':
                mask = ctypes.windll.kernel32.GetLogicalDrives()
                current = ""
                for i in range(26):
                    if mask & (1 << i):
                        d = f"{chr(65 + i)}:\\"
                        dtype = ctypes.windll.kernel32.GetDriveTypeW(d)
                        folders.append({
                            "name": d,
                            "path": d,
                            "is_drive": True,
                            "is_remote": (dtype == 4)
                        })
            else:
                current = "/"
                if os.path.isdir("/music"):
                    folders.append({"name": "music (/music)", "path": "/music", "is_drive": True, "is_remote": False})
                if os.path.isdir("/data"):
                    folders.append({"name": "data (/data)", "path": "/data", "is_drive": True, "is_remote": False})
                folders.append({"name": "Root (/)", "path": "/", "is_drive": True, "is_remote": False})

        # 2. Exploration d'un dossier
        else:
            if os.name == 'nt' and len(current) == 2 and current[1] == ':' and current[0].isalpha():
                current = current + "\\"

            safe_path = os.path.normpath(current)
            if os.path.isfile(safe_path):
                safe_path = os.path.dirname(safe_path)

            if not os.path.isdir(safe_path):
                return {
                    "error": f"Chemin introuvable ou inaccessible : {safe_path}",
                    "current": safe_path,
                    "parent": "",
                    "folders": [],
                    "files": []
                }

            current = safe_path
            parent = os.path.dirname(safe_path)

            # Racine de lecteur (D:\) ou racine UNC (\\host\share) -> remonte à la liste des lecteurs
            if parent == safe_path or len(parent) == len(safe_path):
                parent = ""

            allowed_exts = [e.strip().lower() for e in include_files.split(",") if e.strip()]

            with os.scandir(safe_path) as it:
                for entry in it:
                    try:
                        if entry.is_dir():
                            folders.append({
                                "name": entry.name,
                                "path": entry.path,
                                "is_drive": False
                            })
                        elif allowed_exts and entry.is_file():
                            if any(entry.name.lower().endswith(ext) for ext in allowed_exts):
                                files.append({
                                    "name": entry.name,
                                    "path": entry.path
                                })
                    except OSError:
                        continue

            folders.sort(key=lambda x: x['name'].lower())
            files.sort(key=lambda x: x['name'].lower())

    except Exception as e:
        print(f"Erreur Browse: {e}")
        return {"error": str(e), "current": current, "parent": parent, "folders": [], "files": []}

    return {
        "current": current,
        "parent": parent,
        "folders": folders,
        "files": files
    }

class SettingsUpdate(BaseModel):
    music_folder: str
    db_path: str = ""
    musicbrainz_email: str
    acoustid_api_key: str

@app.post("/api/settings")
async def update_settings(settings: SettingsUpdate):
    """Met à jour le fichier .env et recharge les variables"""
    require_admin()
    try:
        # 1. Nettoyage et Normalisation
        # On convertit tout en slashs (/) pour éviter les problèmes d'échappement dans le .env
        clean_path = settings.music_folder.strip().replace('\\', '/')
        clean_db_path = (settings.db_path or "").strip().replace('\\', '/')

        resolved_db = db_config.resolve_db_path(clean_db_path)
        if clean_db_path:
            parent_dir = os.path.dirname(resolved_db)
            if not os.path.isdir(parent_dir):
                raise HTTPException(status_code=400, detail=f"Dossier BDD inaccessible : {parent_dir}")
        db_existed = os.path.exists(resolved_db)
        
        # 2. Réécriture COMPLÈTE du fichier .env (Pas de set_key qui append bêtement)
        new_content = f"MUSIC_FOLDER='{clean_path}'\n"
        new_content += f"DB_PATH='{clean_db_path}'\n"
        new_content += f"MUSICBRAINZ_EMAIL='{settings.musicbrainz_email}'\n"
        new_content += f"ACOUSTID_API_KEY='{settings.acoustid_api_key}'\n"
        
        with open(ENV_PATH, 'w', encoding='utf-8') as f:
            f.write(new_content)
        
        # 3. Rechargement immédiat
        os.environ["MUSIC_FOLDER"] = clean_path
        os.environ["DB_PATH"] = clean_db_path
        os.environ["MUSICBRAINZ_EMAIL"] = settings.musicbrainz_email
        os.environ["ACOUSTID_API_KEY"] = settings.acoustid_api_key
        
        # Mise à jour des variables globales
        global MUSIC_FOLDER, DB_NAME
        MUSIC_FOLDER = os.path.normpath(clean_path)
        DB_NAME = resolved_db
        init_db()
        
        # 4. Rechargement des modules dépendants
        import indexMusicinDB
        import fastReIndex
        import infopipeline
        tag.reload_config()
        indexMusicinDB.reload_config()
        fastReIndex.reload_config()
        infopipeline.reload_config()

        bump_playlist_library_version()
        bump_playlist_active_version()

        msg = "Configuration sauvegardée"
        if clean_db_path:
            msg += " (BDD partagée connectée)" if db_existed else " (Nouvelle BDD créée)"
        return {"status": "ok", "message": msg, "db_path": DB_NAME, "db_existed": db_existed}
    except HTTPException:
        raise
    except Exception as e:
        print(f"ERREUR SETTINGS: {e}")
        raise HTTPException(status_code=500, detail=str(e))


if __name__ == "__main__":
    uvicorn.run(app, host="0.0.0.0", port=8000, loop="asyncio")
