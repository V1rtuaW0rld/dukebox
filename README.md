# 🎵 JukeBoxDocker (Stream-Only pour Synology, Linux & Docker Desktop)

Version conteneurisée **100 % Stream-Only** de WinJukeBox, pensée pour remplacer DS Audio sur Synology NAS, Linux ou Docker Desktop sans dépendance Windows ni `mpv.exe`.

## 🚀 Démarrage rapide

1. Dans `docker-compose.yml`, remplacez `./music:/music:ro` par votre dossier musique (ex: `/volume1/music:/music:ro` sur Synology).
   *(Mettez en `:rw` si vous utilisez le tagger intégré pour écrire les tags/pochettes dans vos fichiers).*
2. Lancez le conteneur :
   ```bash
   docker compose up -d --build
   ```
3. Ouvrez `http://<IP-DU-SERVEUR>:8000` dans votre navigateur (ou connectez l'APK Android).
4. Cliquez sur ⚙️ **Paramètres** et lancez un **Full Reindex** (ou **Fast Update**) pour indexer `/music`.

## 💾 Persistance (`/data`)

Le volume `/data` conserve automatiquement :
- `jukebox.db` (catalogue, pochettes, playlists sauvegardées, `play_count`)
- `local_queue.db` (file d'attente active)
- `.env` (paramètres modifiés depuis l'interface)
