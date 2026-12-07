// Gestion de l'authentification, du setup initial (1er admin) et de la modale Admin Utilisateurs

(function () {
    const TOKEN_KEY = 'jukebox_auth_token';
    window.currentUser = null;
    let isSetupMode = false;

    window.getAuthToken = function () {
        return localStorage.getItem(TOKEN_KEY) || '';
    };

    function setAuthToken(tok) {
        if (tok) {
            localStorage.setItem(TOKEN_KEY, tok);
        } else {
            localStorage.removeItem(TOKEN_KEY);
        }
        try {
            const jb = window.Capacitor && window.Capacitor.Plugins && window.Capacitor.Plugins.JukeBox;
            if (jb && typeof jb.setAuthToken === 'function') {
                jb.setAuthToken({ token: tok || '' }).catch(() => {});
            }
        } catch (e) { }
    }

    // Intercepteur global fetch pour ajouter Bearer token et détecter les 401
    const origFetch = window.fetch.bind(window);
    window.fetch = async function (...args) {
        const tok = localStorage.getItem(TOKEN_KEY);
        if (tok) {
            const init = (args[1] && typeof args[1] === 'object') ? { ...args[1] } : {};
            const headers = new Headers(init.headers || {});
            if (!headers.has('Authorization')) {
                headers.set('Authorization', 'Bearer ' + tok);
            }
            init.headers = headers;
            args = [args[0], init];
        }
        const res = await origFetch(...args);
        const url = typeof args[0] === 'string' ? args[0] : (args[0] && args[0].url) || '';
        if (res.status === 401 && !url.includes('/api/auth/')) {
            window.currentUser = null;
            setAuthToken('');
            const modal = document.getElementById('authModal');
            if (!modal || modal.style.display !== 'flex') {
                checkAuthStatus();
            }
        }
        return res;
    };

    function applyUserUI(user) {
        window.currentUser = user;
        const settingsBtn = document.getElementById('settings-btn');
        const adminUsersBtn = document.getElementById('openAdminUsersBtn');
        const accountInfo = document.getElementById('settingsAccountInfo');
        const settingsForm = document.getElementById('settingsForm');
        const reindexCards = document.querySelectorAll('#settingsModal .settings-card');

        if (user) {
            const isAdmin = user.role === 'admin';
            if (settingsBtn) settingsBtn.style.display = 'inline-block';
            if (adminUsersBtn) adminUsersBtn.style.display = isAdmin ? 'block' : 'none';
            if (settingsForm) settingsForm.style.display = isAdmin ? 'flex' : 'none';
            // Masquer les cartes de réindexation pour les non-admins
            reindexCards.forEach((card, idx) => {
                if (idx > 0) card.style.display = isAdmin ? '' : 'none';
            });
            if (accountInfo) {
                accountInfo.textContent = `Connecté : ${user.username} (${user.role})`;
            }
        } else {
            if (settingsBtn) settingsBtn.style.display = 'none';
            if (adminUsersBtn) adminUsersBtn.style.display = 'none';
            if (accountInfo) accountInfo.textContent = '';
        }
    }

    function openAuthModal(setupMode) {
        isSetupMode = !!setupMode;
        const modal = document.getElementById('authModal');
        const title = document.getElementById('authModalTitle');
        const subtitle = document.getElementById('authModalSubtitle');
        const confirmGroup = document.getElementById('authConfirmGroup');
        const confirmInput = document.getElementById('authPasswordConfirm');
        const serverGroup = document.getElementById('authServerGroup');
        const serverInput = document.getElementById('authServerUrl');
        const submitBtn = document.getElementById('authSubmitBtn');
        const errBox = document.getElementById('authErrorMsg');

        if (!modal) return;
        if (errBox) errBox.textContent = '';

        if (serverGroup && serverInput && typeof window.setServerUrl === 'function') {
            serverGroup.style.display = 'flex';
            serverInput.required = true;
            if (!serverInput.value || !modal.style.display || modal.style.display !== 'flex') {
                serverInput.value = window.API_BASE_URL || '';
            }
        } else if (serverGroup && serverInput) {
            serverGroup.style.display = 'none';
            serverInput.required = false;
        }

        if (isSetupMode) {
            title.textContent = 'Créer le compte administrateur';
            subtitle.textContent = 'Premier lancement : créez votre identifiant administrateur.';
            confirmGroup.style.display = 'flex';
            confirmInput.required = true;
            submitBtn.textContent = 'Créer et démarrer';
        } else {
            title.textContent = 'Connexion Jukebox';
            subtitle.textContent = 'Connectez-vous pour accéder à votre lecteur personnel.';
            confirmGroup.style.display = 'none';
            confirmInput.required = false;
            confirmInput.value = '';
            submitBtn.textContent = 'Se connecter';
        }

        const wasOpen = modal.style.display === 'flex';
        modal.style.display = 'flex';
        if (!wasOpen) {
            const userInput = document.getElementById('authUsername');
            if (userInput) setTimeout(() => userInput.focus(), 50);
        }
    }

    function closeAuthModal() {
        const modal = document.getElementById('authModal');
        if (modal) modal.style.display = 'none';
    }

    async function checkAuthStatus() {
        try {
            const res = await window.fetch('/api/auth/status');
            const data = await res.json();
            if (data.needs_setup) {
                setAuthToken('');
                applyUserUI(null);
                openAuthModal(true);
                return false;
            }
            if (!data.authenticated || !data.user) {
                setAuthToken('');
                applyUserUI(null);
                openAuthModal(false);
                return false;
            }
            applyUserUI(data.user);
            closeAuthModal();
            return true;
        } catch (e) {
            console.error('Auth check failed:', e);
            return false;
        }
    }

    async function handleServerUrlChange() {
        const serverInput = document.getElementById('authServerUrl');
        if (!serverInput || typeof window.setServerUrl !== 'function') return;
        const normalized = window.setServerUrl(serverInput.value);
        if (normalized) {
            serverInput.value = normalized;
            await checkAuthStatus();
        }
    }

    async function handleAuthSubmit(event) {
        event.preventDefault();
        const serverInput = document.getElementById('authServerUrl');
        if (serverInput && typeof window.setServerUrl === 'function') {
            const normalized = window.setServerUrl(serverInput.value);
            if (!normalized) {
                document.getElementById('authErrorMsg').textContent = 'Adresse serveur requise.';
                return;
            }
            serverInput.value = normalized;
        }
        const username = (document.getElementById('authUsername').value || '').trim();
        const password = document.getElementById('authPassword').value || '';
        const confirm = document.getElementById('authPasswordConfirm').value || '';
        const errBox = document.getElementById('authErrorMsg');

        errBox.textContent = '';

        if (isSetupMode && password !== confirm) {
            errBox.textContent = 'Les mots de passe ne correspondent pas.';
            return;
        }

        const endpoint = isSetupMode ? '/api/auth/setup' : '/api/auth/login';
        try {
            const res = await origFetch(endpoint, {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username, password }),
            });
            const data = await res.json();
            if (!res.ok) {
                errBox.textContent = data.detail || 'Erreur de connexion';
                return;
            }
            if (data.token) setAuthToken(data.token);
            applyUserUI(data.user);
            closeAuthModal();
            document.getElementById('authPassword').value = '';
            document.getElementById('authPasswordConfirm').value = '';
            // Recharger l'état complet pour cet utilisateur
            if (typeof window.fetchStatus === 'function') window.fetchStatus();
            if (typeof window.refreshPlaylist === 'function') window.refreshPlaylist();
            if (typeof window.showLibrary === 'function') window.showLibrary();
        } catch (e) {
            errBox.textContent = 'Erreur réseau avec le serveur.';
        }
    }

    async function logoutUser() {
        try {
            await window.fetch('/api/auth/logout', { method: 'POST' });
        } catch (e) { }
        setAuthToken('');
        const audio = document.getElementById('remote-audio-relay');
        if (audio) {
            audio.pause();
            audio.removeAttribute('src');
        }
        applyUserUI(null);
        checkAuthStatus();
    }

    // --- ADMIN UTILISATEURS ---
    async function openAdminUsersModal() {
        const modal = document.getElementById('adminUsersModal');
        if (!modal) return;
        modal.style.display = 'flex';
        await loadAdminUsers();
    }

    function closeAdminUsersModal() {
        const modal = document.getElementById('adminUsersModal');
        if (modal) modal.style.display = 'none';
    }

    async function loadAdminUsers() {
        const listEl = document.getElementById('adminUsersList');
        const msgEl = document.getElementById('adminUsersMsg');
        if (msgEl) msgEl.textContent = '';
        if (!listEl) return;
        listEl.innerHTML = '<div style="color:#888; padding:10px;">Chargement...</div>';

        try {
            const res = await fetch('/api/admin/users');
            const data = await res.json();
            if (!res.ok) {
                listEl.innerHTML = `<div style="color:#ff5555;">${data.detail || 'Erreur'}</div>`;
                return;
            }
            const users = data.users || [];
            if (users.length === 0) {
                listEl.innerHTML = '<div style="color:#888;">Aucun utilisateur.</div>';
                return;
            }
            listEl.innerHTML = users.map(u => {
                const isMe = window.currentUser && window.currentUser.id === u.id;
                const roleBadge = u.role === 'admin'
                    ? '<span style="background:#1db954; color:#000; padding:2px 8px; border-radius:10px; font-size:0.75em; font-weight:bold;">admin</span>'
                    : '<span style="background:#333; color:#ccc; padding:2px 8px; border-radius:10px; font-size:0.75em;">user</span>';
                const nextRole = u.role === 'admin' ? 'user' : 'admin';
                return `
                    <div style="display:flex; align-items:center; justify-content:space-between; gap:10px; padding:10px; background:rgba(255,255,255,0.04); border:1px solid #2c2c2c; border-radius:8px;">
                        <div style="display:flex; align-items:center; gap:10px; min-width:0;">
                            <strong style="color:#fff; overflow:hidden; text-overflow:ellipsis;">${escapeHtml(u.username)}</strong>
                            ${roleBadge}
                            ${isMe ? '<span style="color:#888; font-size:0.75em;">(vous)</span>' : ''}
                        </div>
                        <div style="display:flex; gap:6px; flex-shrink:0;">
                            <button type="button" onclick="adminResetPassword(${u.id}, '${escapeJs(u.username)}')" title="Changer mot de passe" style="background:#2b2b2b; border:1px solid #444; color:#ddd; padding:4px 8px; border-radius:6px; cursor:pointer; font-size:0.8em;">🔑</button>
                            ${!isMe ? `<button type="button" onclick="adminToggleRole(${u.id}, '${nextRole}')" title="Basculer rôle (${nextRole})" style="background:#2b2b2b; border:1px solid #444; color:#ddd; padding:4px 8px; border-radius:6px; cursor:pointer; font-size:0.8em;">👑</button>` : ''}
                            ${!isMe ? `<button type="button" onclick="adminDeleteUser(${u.id}, '${escapeJs(u.username)}')" title="Supprimer" style="background:#3a1818; border:1px solid #ff5555; color:#ff7777; padding:4px 8px; border-radius:6px; cursor:pointer; font-size:0.8em;">🗑️</button>` : ''}
                        </div>
                    </div>
                `;
            }).join('');
        } catch (e) {
            listEl.innerHTML = '<div style="color:#ff5555;">Erreur réseau.</div>';
        }
    }

    async function adminCreateUser(event) {
        event.preventDefault();
        const username = (document.getElementById('newUserName').value || '').trim();
        const password = document.getElementById('newUserPass').value || '';
        const role = document.getElementById('newUserRole').value || 'user';
        const msgEl = document.getElementById('adminUsersMsg');

        try {
            const res = await fetch('/api/admin/users', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ username, password, role }),
            });
            const data = await res.json();
            if (!res.ok) {
                msgEl.style.color = '#ff5555';
                msgEl.textContent = data.detail || 'Erreur création';
                return;
            }
            document.getElementById('newUserName').value = '';
            document.getElementById('newUserPass').value = '';
            msgEl.style.color = '#1db954';
            msgEl.textContent = `Utilisateur "${username}" créé.`;
            await loadAdminUsers();
        } catch (e) {
            msgEl.style.color = '#ff5555';
            msgEl.textContent = 'Erreur réseau.';
        }
    }

    async function adminResetPassword(userId, username) {
        const pwd = prompt(`Nouveau mot de passe pour "${username}" (min 4 caractères) :`);
        if (!pwd) return;
        const msgEl = document.getElementById('adminUsersMsg');
        const res = await fetch(`/api/admin/users/${userId}/password`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ password: pwd }),
        });
        const data = await res.json();
        if (res.ok) {
            msgEl.style.color = '#1db954';
            msgEl.textContent = `Mot de passe mis à jour pour "${username}".`;
        } else {
            msgEl.style.color = '#ff5555';
            msgEl.textContent = data.detail || 'Erreur';
        }
    }

    async function adminToggleRole(userId, newRole) {
        const res = await fetch(`/api/admin/users/${userId}/role`, {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ role: newRole }),
        });
        if (res.ok) await loadAdminUsers();
    }

    async function adminDeleteUser(userId, username) {
        if (!confirm(`Supprimer l'utilisateur "${username}" ?`)) return;
        const res = await fetch(`/api/admin/users/${userId}`, { method: 'DELETE' });
        if (res.ok) await loadAdminUsers();
    }

    function escapeHtml(str) {
        return String(str).replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;').replace(/"/g, '&quot;');
    }

    function escapeJs(str) {
        return String(str).replace(/\\/g, '\\\\').replace(/'/g, "\\'");
    }

    window.checkAuthStatus = checkAuthStatus;
    window.handleServerUrlChange = handleServerUrlChange;
    window.handleAuthSubmit = handleAuthSubmit;
    window.logoutUser = logoutUser;
    window.openAdminUsersModal = openAdminUsersModal;
    window.closeAdminUsersModal = closeAdminUsersModal;
    window.adminCreateUser = adminCreateUser;
    window.adminResetPassword = adminResetPassword;
    window.adminToggleRole = adminToggleRole;
    window.adminDeleteUser = adminDeleteUser;

    document.addEventListener('DOMContentLoaded', () => {
        // Sur APK, si l'URL serveur n'est pas encore configurée, mobile_bridge.js affiche d'abord son setup
        if (typeof window.API_BASE_URL === 'string' && !window.API_BASE_URL) {
            return;
        }
        checkAuthStatus();
    });
})();
