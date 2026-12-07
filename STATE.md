# STATE.md — Note de passation & contexte `JukeBoxDocker`

## 1. Origine du projet
`JukeBoxDocker` est issu d'un fork propre de **`WinJukeBox`** (`d:\Applications\WinJukeBox`, commit `cf7b2a3` sur `https://github.com/V1rtuaW0rld/Jukebox.git`).

- **Pourquoi deux projets séparés ?**
  - `WinJukeBox` reste dédié au PC Windows du salon qui pilote directement `mpv.exe` (via pipe nommé `\\.\pipe\mpv-juke` et sortie audio WASAPI locale) tout en étant pilotable par l'APK Android.
  - `JukeBoxDocker` est la déclinaison **100 % Stream-Only (headless)** conçue pour tourner dans Docker sur **Debian Linux**, **Synology NAS (Container Manager)** et **Docker Desktop**, afin de remplacer DS Audio sans dépendance Windows ni `mpv.exe`.

---

## 2. Ce qui a déjà été fait et vérifié dans `JukeBoxDocker`

### Backend Python (`server.py`, `db_config.py`)
- **Lecteur virtuel `VirtualPlayer` ([server.py](server.py))** :
  - Remplace `mpv.exe`, les pipes nommés `IPC_PIPE` et `taskkill`.
  - Maintient une horloge virtuelle thread-safe (`active`, `duration`, `paused`, `paused_pos`, `started_at`) alimentée par `tracks.duration` en BDD (avec fallback `mutagen.File` si `duration == 0`).
  - Pilote `/status`, `/pause`, `/stop`, `/seek/{seconds}`, `/setpos/{position}`, `play_song_by_path()` et `universal_player()`.
  - `monitor_sleep_loop()` déclenche automatiquement `get_next()` quand `pos >= duration`.
- **Suppression des dépendances Windows** :
  - `/audio-devices` renvoie `["Stream Only (Docker)"]` (plus d'appel PowerShell `Get-PnpDevice`).
  - Le rafraîchissement du `mtime` après taggage utilise `os.utime(target_dir, None)` hors Windows (plus de PowerShell).
  - `set_keep_awake()` est un no-op hors Windows (`sys.platform != "win32"`).
  - `/api/browse` expose `/music`, `/data` et `/` sous Linux.
  - `db_config.py` protège `ctypes.windll` derrière `os.name == "nt"`.
- **Stockage persistant dans `/data` (`DATA_DIR`)** :
  - `db_config.DATA_DIR` pointe vers `/data` dans Docker (sinon `BASE_DIR`) et centralise `jukebox.db`, `local_queue.db`, `local_cache_0.db`, `local_cache_1.db`, `.env`, `scan_status.json` et `fast_scan_status.json`.
- **Fonctionnalités héritées de `WinJukeBox` déjà incluses** :
  - Recherche insensible aux accents, majuscules accentuées et ligatures (`œ`/`æ`) via `normalize_search_text()` / `NORM()` dans `/search`.
  - Scans optimisés (`fastReIndex.py` et `indexMusicinDB.py`) avec préchargement en mémoire et commits groupés.
  - Ajout d'album en batch (`POST /api/album/add_to_playlist`).
  - Compteur caché `play_count` sur `saved_playlists_info` + mode mix temporaire verrouillé (`POST /api/playlists/append` + `is_temporary_playlist` + sauvegarde 💾).

### Frontend Web (`static/`)
- `static/app.js` passe `isLocalAudioEnabled = true` par défaut pour que tout navigateur stream immédiatement l'audio via `<audio id="remote-audio-relay">` sans avoir à chercher le bouton 📱.
- Inclut la lightbox pochette plein écran responsive (`#coverLightboxModal`), le tri réversible 4 critères sur 1 ligne mobile (`A → Z`, `🕒 Récentes`, `🎵 Titres`, `🔥 Plus lues`), la barre d'avancement interactive sur la ligne en cours, la suppression optimiste en rafale dans la playlist, et `pointer-events: none` sur `#jukeboxToast`.

### Packaging Docker
- `Dockerfile` (`python:3.13-slim`, port `8000`, `VOLUME ["/music", "/data"]`, `uvicorn server:app --host 0.0.0.0 --port 8000`).
- `docker-compose.yml`, `requirements.txt` (sans `python-mpv-jsonipc`), `.dockerignore`, `.env.example`, `README.md`.

### Vérifications effectuées avant passation
- `py_compile` passé (`code 0`) sur `server.py`, `db_config.py`, `fastReIndex.py`, `indexMusicinDB.py`, `tag.py`, `infopipeline.py`.
- `node --check` passé (`code 0`) sur `static/app.js`.
- **Non encore testé** : le build et l'exécution réels du conteneur (`docker compose up -d --build`) sous Debian Linux / Synology.

---

## 3. Points d'attention & prochaines étapes sur Debian / Synology

1. **Premier test Docker sous Debian** :
   - Monter un vrai dossier musique dans `docker-compose.yml` (`- /chemin/musique:/music:ro`, ou `:rw` si utilisation du tagger MusicBrainz/AcoustID).
   - Lancer `docker compose up -d --build` puis vérifier `docker logs -f jukebox-docker`.
   - Ouvrir `http://<IP-DEBIAN>:8000`, lancer un **Full Reindex** dans ⚙️ Paramètres et tester la lecture navigateur + APK Android.
2. **Compatibilité APK Android (`APKsec` dans `WinJukeBox`)** :
   - L'APK actuel (`JukeBoxService` natif) est 100 % compatible avec `JukeBoxDocker` : il suffit de pointer l'URL serveur vers `http://<IP-DEBIAN>:8000` et d'activer 📱.
3. **Évolution future possible (multi-utilisateurs)** :
   - Actuellement, `VirtualPlayer` + `local_queue.db` forme une session de lecture partagée (ce qui garantit la compatibilité immédiate avec l'APK sans le modifier).
   - Si le projet devient multi-utilisateurs façon DS Audio (plusieurs téléphones/navigateurs écoutant des titres différents en même temps), il faudra isoler la file d'attente et l'état de lecture par identifiant client/session.
4. **Nom du projet & dépôt Git** :
   - Initialiser un repo Git dédié une fois le nom définitif choisi (attention à ne jamais commiter `.env`, `data/`, ni `*.db`).
