# 🎵 DukeBox — Votre serveur musical auto-hébergé, remplaçant de DS Audio

**DukeBox** (*Docker + Jukebox*) est un serveur de streaming musical **100 % conteneurisé**, rapide et léger, conçu pour remplacer **Synology DS Audio** et son application mobile.  
Grâce à **Docker** et **Docker Compose**, DukeBox s'installe en quelques secondes sur **n'importe quel environnement** : **Synology NAS (Container Manager)**, **Debian / Ubuntu / Raspberry Pi**, **Proxmox**, **Windows** ou **macOS (Docker Desktop)**.

---

## ✨ Fonctionnalités clés

### 🎧 Expérience multi-utilisateurs & multi-sessions (façon DS Audio)
- **Premier démarrage sécurisé** : le premier visiteur crée son compte administrateur directement depuis l'interface web.
- **Gestion des utilisateurs intégrée** : créez des comptes pour votre famille ou vos amis, réinitialisez les mots de passe ou ajustez les rôles depuis ⚙️ **Paramètres → Gérer les utilisateurs**.
- **Sessions de lecture 100 % indépendantes** : connecté avec le même compte sur votre PC, votre navigateur au bureau et votre téléphone, chacun possède son propre lecteur, sa propre file d'attente, son propre volume et ses propres modes Shuffle/Repeat, sans jamais se couper ni créer d'écho.

### 📱 Application Android dédiée (`DukeBox.apk`)
- **Lecture en arrière-plan & écran verrouillé** : service natif Android avec pochette, titre/artiste et contrôles (Play/Pause, Suivant, Précédent) dans la barre de notification et sur le lockscreen.
- **Volume dédié à l'application** : réglez le volume de DukeBox indépendamment du volume système.
- **Changement de serveur à la volée** : renseignez ou modifiez l'adresse de votre serveur (`http://IP:8069`) directement depuis l'écran de connexion (pratique pour basculer entre un serveur de test et votre NAS).

### 📂 Bibliothèque, Recherche & Playlists
- **Recherche instantanée intelligente** : insensible à la casse, aux accents et aux ligatures (`œ`, `æ`), par **Titre**, **Artiste**, **Album** ou **Explorateur de dossiers**.
- **Playlists personnelles & partagées** : gardez vos playlists privées ou partagez-les en un clic (`👥`) avec les autres utilisateurs.
- **Modes de lecture complets** : Shuffle, Repeat (`Off` / `All` / `One`), mode **Mix temporaire** (`+`), suivi automatique du morceau en cours dans le volet playlist, tri multi-critères (`A → Z`, `Récentes`, `Titres`, `Plus lues`), lightbox pochette plein écran.
- **Tagger MusicBrainz / AcoustID intégré** : complétez vos métadonnées et pochettes directement depuis l'interface.

---

## 🚀 Déploiement rapide (Production : Synology NAS, Linux, Docker Desktop)

Prérequis uniquement : **Docker** et **Docker Compose** (aucune dépendance Python, locale ou Windows).

### 1. Créez votre `docker-compose.yml` (sans build local)

```yaml
services:
  dukebox:
    image: virtuaworld/dukebox:latest
    container_name: dukebox-docker
    restart: unless-stopped
    ports:
      - "8069:8000"
    environment:
      - MUSIC_FOLDER=/music
      - DB_PATH=/data/jukebox.db
      - DATA_DIR=/data
      # Optionnel pour le tagger MusicBrainz / AcoustID :
      # - MUSICBRAINZ_EMAIL=email@example.com
      # - ACOUSTID_API_KEY=your_api_key
    volumes:
      # Adaptez le chemin gauche à votre dossier musique (ex: /volume1/music sur Synology)
      # Passez :ro en :rw si vous utilisez le tagger pour modifier vos fichiers
      - /volume1/music:/music:ro
      - ./data:/data
```

*(Ce fichier est déjà prêt dans [`docker-compose.prod.yml`](docker-compose.prod.yml).)*

### 2. Lancez le conteneur

```bash
docker compose up -d
```

### 3. Initialisez votre Jukebox

1. Ouvrez `http://<IP-DU-SERVEUR>:8069` dans votre navigateur (ou connectez l'APK **DukeBox**).
2. Créez votre premier compte **administrateur**.
3. Ouvrez ⚙️ **Paramètres** et lancez un **Full Reindex** pour scanner `/music` (les morceaux déjà indexés sont écoutables immédiatement pendant la progression du scan).

---

## 🛠️ Développement local (avec build)

Si vous souhaitez modifier le code source et rebuilder l'image localement :

```bash
git clone https://github.com/V1rtuaW0rld/dukebox.git
cd dukebox
docker compose up -d --build
```

---

## 💾 Persistance (`/data`)

Tout l'état persistant est centralisé dans le volume `/data` :
- `jukebox.db` : catalogue musical, utilisateurs, sessions, playlists sauvegardées et compteurs d'écoute
- `queues/session_<id>.db` : files d'attente isolées par session client
- `.env`, `scan_status.json`, `fast_scan_status.json` : configuration et progression des scans

---

## ⚙️ Variables d'environnement

| Variable | Défaut | Description |
| :--- | :--- | :--- |
| `MUSIC_FOLDER` | `/music` | Dossier racine de votre bibliothèque audio dans le conteneur |
| `DB_PATH` | `/data/jukebox.db` | Chemin de la base SQLite principale |
| `DATA_DIR` | `/data` | Répertoire de stockage persistant |
| `MUSICBRAINZ_EMAIL` | — | *(Optionnel)* Email requis par l'API MusicBrainz pour le tagger |
| `ACOUSTID_API_KEY` | — | *(Optionnel)* Clé API AcoustID pour l'empreinte acoustique |
