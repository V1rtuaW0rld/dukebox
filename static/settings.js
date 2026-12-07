/**
 * ---------------------------------------------------------
 *  GESTION DES PARAMÈTRES (SETTINGS)
 * ---------------------------------------------------------
 */
async function loadSettings() {
    try {
        const res = await fetch("/api/settings");
        const data = await res.json();

        const musicFolder = document.getElementById("conf_music_folder");
        const dbPath = document.getElementById("conf_db_path");
        const mbEmail = document.getElementById("conf_mb_email");
        const acoustidKey = document.getElementById("conf_acoustid_key");

        if (musicFolder) musicFolder.value = data.music_folder || "";
        if (dbPath) {
            dbPath.value = data.db_path || "";
            if (data.resolved_db_path) dbPath.title = `BDD active : ${data.resolved_db_path}`;
        }
        if (mbEmail) mbEmail.value = data.musicbrainz_email || "";
        if (acoustidKey) acoustidKey.value = data.acoustid_api_key || "";

    } catch (e) {
        console.error("Erreur chargement settings:", e);
    }
}

async function saveSettings(event) {
    if (event) event.preventDefault();
    const msgDiv = document.getElementById("settingsMsg");
    if (msgDiv) {
        msgDiv.style.color = "#1db954";
        msgDiv.innerText = "Saving...";
    }

    const dbPathEl = document.getElementById("conf_db_path");
    const settings = {
        music_folder: document.getElementById("conf_music_folder").value,
        db_path: dbPathEl ? dbPathEl.value : "",
        musicbrainz_email: document.getElementById("conf_mb_email").value,
        acoustid_api_key: document.getElementById("conf_acoustid_key").value
    };

    try {
        const res = await fetch("/api/settings", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(settings)
        });

        if (res.ok) {
            const result = await res.json();
            if (msgDiv) {
                msgDiv.style.color = "#1db954";
                msgDiv.innerText = result.message || "Settings saved! (Server updated)";
            }
            if (typeof loadPlaylistFromServer === "function") loadPlaylistFromServer();
        } else {
            let errText = "Error saving settings.";
            try {
                const errJson = await res.json();
                if (errJson && errJson.detail) errText = errJson.detail;
            } catch (_) {
                errText = await res.text();
            }
            console.error("Erreur save settings:", errText);
            if (msgDiv) {
                msgDiv.style.color = "#ff5252";
                msgDiv.innerText = errText;
            }
        }
    } catch (e) {
        console.error("Erreur sauvegarde:", e);
        if (msgDiv) {
            msgDiv.style.color = "red";
            msgDiv.innerText = "Network error.";
        }
    }
}

function openSettings() {
    const modal = document.getElementById("settingsModal");
    if (modal) {
        modal.style.display = "flex";
        loadSettings(); // Load data on open
    }
}

function closeSettings() {
    const modal = document.getElementById("settingsModal");
    if (modal) modal.style.display = "none";
}

// Expose globally
window.openSettings = openSettings;
window.closeSettings = closeSettings;
window.saveSettings = saveSettings;

// --- FOLDER PICKER ---

let fpCurrentPath = "";
let fpTargetInputId = "conf_music_folder";

function openFolderPicker(targetInputId = "conf_music_folder") {
    fpTargetInputId = targetInputId || "conf_music_folder";
    const modal = document.getElementById("folderPickerModal");
    if (modal) modal.style.display = "flex";

    // Si un chemin est déjà saisi, on tente de l'ouvrir, sinon racine
    const targetEl = document.getElementById(fpTargetInputId);
    let currentInput = targetEl ? targetEl.value.trim() : "";
    if (fpTargetInputId === "conf_db_path" && /\.(db|sqlite|sqlite3)$/i.test(currentInput)) {
        currentInput = currentInput.replace(/[\\/][^\\/]+$/, "");
        if (/^[A-Za-z]:$/.test(currentInput)) {
            currentInput += "\\";
        }
    }
    loadFolderList(currentInput || "");
}

function closeFolderPicker() {
    const modal = document.getElementById("folderPickerModal");
    if (modal) modal.style.display = "none";
}

function setPickerInputValue(value) {
    const input = document.getElementById(fpTargetInputId);
    if (input) {
        input.value = value;
        input.style.borderColor = "#1DB954";
        setTimeout(() => input.style.borderColor = "rgba(255,255,255,0.1)", 1000);
    }
    closeFolderPicker();
}

function fpNavigateInput() {
    const pathInput = document.getElementById("fpPathInput");
    const val = pathInput ? pathInput.value.trim() : "";
    if (fpTargetInputId === "conf_db_path" && /\.(db|sqlite|sqlite3)$/i.test(val)) {
        setPickerInputValue(val);
        return;
    }
    loadFolderList(val);
}

async function loadFolderList(path, bannerWarning = "") {
    const list = document.getElementById("fpFolderList");
    if (list) {
        list.innerHTML = `<div style="padding: 20px; text-align: center; color: #888;">Chargement...</div>`;
    }

    try {
        const encodedPath = encodeURIComponent(path || "");
        const includeFiles = fpTargetInputId === "conf_db_path" ? "&include_files=.db,.sqlite,.sqlite3" : "";
        const res = await fetch(`/api/browse?path=${encodedPath}${includeFiles}`);
        const data = await res.json();

        if (data.error) {
            console.warn("FolderPicker Error:", data.error);
            if (path && path !== "") {
                return loadFolderList("", data.error);
            }
            if (list) {
                list.innerHTML = `<div style="padding: 20px; text-align: center; color: #ff6b6b;">${data.error}</div>`;
            }
            return;
        }

        fpCurrentPath = data.current || "";
        const pathInput = document.getElementById("fpPathInput");
        if (pathInput) {
            pathInput.value = fpCurrentPath;
        }

        // Gestion bouton Parent
        const btnUp = document.getElementById("btnFpUp");
        if (btnUp) {
            btnUp.disabled = !fpCurrentPath;
            btnUp.onclick = () => loadFolderList(data.parent || "");
        }

        if (list) {
            list.innerHTML = "";

            if (bannerWarning) {
                const warn = document.createElement("div");
                warn.style.cssText = "padding: 8px 12px; margin-bottom: 8px; background: rgba(255, 165, 0, 0.15); border: 1px solid #ffa500; border-radius: 6px; color: #ffd280; font-size: 0.85em;";
                warn.innerText = bannerWarning;
                list.appendChild(warn);
            }

            const folders = data.folders || [];
            const files = data.files || [];

            folders.forEach(folder => {
                const div = document.createElement("div");
                div.style.padding = "10px 12px";
                div.style.cursor = "pointer";
                div.style.borderBottom = "1px solid #333";
                div.style.color = "#eee";
                div.style.display = "flex";
                div.style.alignItems = "center";
                div.style.gap = "12px";
                div.style.borderRadius = "4px";
                div.style.transition = "background 0.2s";

                const icon = folder.is_remote ? "🌐" : (folder.is_drive ? "💾" : "📁");

                div.innerHTML = `
                    <span style="font-size: 1.2em;">${icon}</span> 
                    <span style="font-weight: 500;">${folder.name}</span>
                `;

                div.onmouseover = () => div.style.background = "#333";
                div.onmouseout = () => div.style.background = "transparent";
                div.onclick = () => loadFolderList(folder.path);

                list.appendChild(div);
            });

            files.forEach(file => {
                const div = document.createElement("div");
                div.style.padding = "10px 12px";
                div.style.cursor = "pointer";
                div.style.borderBottom = "1px solid #333";
                div.style.color = "#1db954";
                div.style.display = "flex";
                div.style.alignItems = "center";
                div.style.gap = "12px";
                div.style.borderRadius = "4px";
                div.style.transition = "background 0.2s";

                div.innerHTML = `
                    <span style="font-size: 1.2em;">🗄️</span>
                    <span style="font-weight: 600;">${file.name}</span>
                `;

                div.onmouseover = () => div.style.background = "rgba(29, 185, 84, 0.15)";
                div.onmouseout = () => div.style.background = "transparent";
                div.onclick = () => setPickerInputValue(file.path);

                list.appendChild(div);
            });

            if (folders.length === 0 && files.length === 0) {
                const empty = document.createElement("div");
                empty.style.cssText = "padding: 20px; text-align: center; color: #666; font-style: italic;";
                empty.innerText = "Dossier vide";
                list.appendChild(empty);
            }
        }

    } catch (e) {
        console.error("Erreur FolderPicker:", e);
        if (list) {
            list.innerHTML = `<div style="padding: 20px; text-align: center; color: #ff6b6b;">Erreur réseau lors du chargement.</div>`;
        }
    }
}

function fpGoUp() {
    // Attaché dynamiquement dans loadFolderList
}

function selectCurrentFolder() {
    const pathInput = document.getElementById("fpPathInput");
    const chosen = fpCurrentPath || (pathInput ? pathInput.value.trim() : "");
    if (chosen) {
        if (fpTargetInputId === "conf_db_path") {
            if (/\.(db|sqlite|sqlite3)$/i.test(chosen)) {
                setPickerInputValue(chosen);
                return;
            }
            const cleanFolder = chosen.replace(/[\\/]+$/, "");
            const sep = chosen.includes("\\") ? "\\" : "/";
            setPickerInputValue(`${cleanFolder}${sep}jukebox.db`);
        } else {
            setPickerInputValue(chosen);
        }
    }
}

// Expose Folder Picker globally
window.openFolderPicker = openFolderPicker;
window.closeFolderPicker = closeFolderPicker;
window.selectCurrentFolder = selectCurrentFolder;
window.fpNavigateInput = fpNavigateInput;
window.fpGoUp = fpGoUp;
