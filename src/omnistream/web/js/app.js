/**
 * OmniStream — Web Client Application (Phase 3)
 *
 * Handles room management, WebSocket connection, UI state management,
 * and coordinates the audio player + sync engine.
 *
 * Screen flow:
 *   home → host-setup → host-dashboard → player
 *   home → join → waiting → player
 *   home → (direct connect) → player
 */

(function () {
    'use strict';

    // ==================== DOM Elements ====================
    const $ = (sel) => document.querySelector(sel);
    const $$ = (sel) => document.querySelectorAll(sel);

    const screens = {
        home: $('#screen-home'),
        hostSetup: $('#screen-host-setup'),
        join: $('#screen-join'),
        waiting: $('#screen-waiting'),
        hostDashboard: $('#screen-host-dashboard'),
        player: $('#screen-player'),
    };

    const els = {
        // Home
        btnHost: $('#btn-host'),
        btnJoin: $('#btn-join'),

        // Direct connect
        serverUrl: $('#server-url'),
        btnConnect: $('#btn-connect'),
        btnConnectText: $('#btn-connect .btn-text'),
        btnConnectLoader: $('#btn-connect .btn-loader'),
        connectStatus: $('#connect-status'),

        // Host setup
        hostName: $('#host-name'),
        visibilityOptions: $('#visibility-options'),
        btnCreateRoom: $('#btn-create-room'),
        btnBackHomeHost: $('#btn-back-home-host'),

        // Join
        joinName: $('#join-name'),
        roomCode: $('#room-code'),
        btnJoinRoom: $('#btn-join-room'),
        joinStatus: $('#join-status'),
        btnBackHomeJoin: $('#btn-back-home-join'),

        // Waiting room
        waitingRoomCode: $('#waiting-room-code'),
        waitingHostName: $('#waiting-host-name'),
        waitingStatus: $('#waiting-status'),
        btnCancelJoin: $('#btn-cancel-join'),

        // Host dashboard
        hostRoomCode: $('#host-room-code'),
        btnCopyCode: $('#btn-copy-code'),
        pendingPanel: $('#pending-panel'),
        pendingList: $('#pending-list'),
        pendingEmpty: $('#pending-empty'),
        userCount: $('#user-count'),
        usersList: $('#users-list'),
        btnHostConnectStream: $('#btn-host-connect-stream'),
        btnCloseRoom: $('#btn-close-room'),

        // System audio panel
        btnSystemAudio: $('#btn-system-audio'),
        systemAudioStatus: $('#system-audio-status'),
        systemAudioSetup: $('#system-audio-setup'),
        setupStepsText: $('#setup-steps-text'),

        // Player
        btnDisconnect: $('#btn-disconnect'),
        btnBackDashboard: $('#btn-back-dashboard'),
        connectionIndicator: $('#connection-indicator'),
        connDot: $('#connection-indicator .conn-dot'),
        connLabel: $('#connection-indicator .conn-label'),
        playerRoomCode: $('#player-room-code'),

        npStatus: $('#np-status'),
        npStatusIcon: $('#np-status .np-status-icon'),
        npStatusText: $('#np-status .np-status-text'),
        npTitle: $('#np-title'),
        npSource: $('#np-source'),

        volumeSlider: $('#volume-slider'),
        volumeFill: $('#volume-fill'),
        volumeValue: $('#volume-value'),
        btnMute: $('#btn-mute'),
        iconVolume: $('#icon-volume'),
        iconMuted: $('#icon-muted'),

        canvas: $('#audio-visualizer'),

        statPackets: $('#stat-packets'),
        statLatency: $('#stat-latency'),
        statBuffer: $('#stat-buffer'),
        statDropped: $('#stat-dropped'),
        statOffset: $('#stat-offset'),
        statJitter: $('#stat-jitter'),
        statSync: $('#stat-sync'),
        statDelay: $('#stat-delay'),
        headphoneDelay: $('#headphone-delay'),
        headphoneDelayValue: $('#headphone-delay-value'),
    };

    // ==================== State ====================
    let ws = null;
    let player = null;
    let syncClient = null;
    let clientId = null;
    let isMuted = false;
    let lastVolume = 80;
    let statsInterval = null;
    let wakeLock = null;
    let _audioUnlockCheckInterval = null;  // polls for suspended AudioContext on mobile
    let latencyReportInterval = null;
    let playStartTimer = null;
    const HEADPHONE_DELAY_KEY = 'omnistream.headphoneDelayMs';
    const HOSTED_ROOM_KEY = 'omnistream.hostedRoom';
    const deviceMemory = openStorage('localStorage');
    const tabMemory = openStorage('sessionStorage');  // survives a page reload, not closing the tab
    let headphoneDelayMs = Number(deviceMemory.getItem(HEADPHONE_DELAY_KEY)) || 0;

    // Room state
    let currentRoom = null;      // Room info object
    let hostSecret = null;       // Only set if we're the host
    let userId = null;           // Our user ID in the room system
    let inviteToken = null;      // Only for invite-only rooms we host
    let selectedVisibility = 'public';
    let dashboardPollInterval = null;
    let baseUrl = '';            // e.g. http://192.168.1.42:8000
    let shareBase = '';          // Address that works on other devices (baseUrl may be localhost)

    // Reconnection
    let _reconnectAttempt = 0;
    let _reconnectTimer = null;
    let _isIntentionalDisconnect = false;

    // ==================== Screen Management ====================
    function showScreen(name) {
        Object.values(screens).forEach(s => s.classList.remove('active'));
        if (screens[name]) {
            screens[name].classList.add('active');
        }
        // Auto-check system audio when host dashboard opens
        if (name === 'hostDashboard') {
            checkSystemAudio();
            offerToStopFile();
        }
        // The host listens on the same player screen as everyone else, but
        // needs a way back to the room controls (stop, approvals, close room).
        // Leaving is done from the dashboard with "Close room".
        if (name === 'player') {
            const isHost = Boolean(hostSecret);
            els.btnBackDashboard.hidden = !isHost;
            els.btnDisconnect.hidden = isHost;
        }
    }

    // ==================== Status Updates ====================
    function setConnectStatus(text, type = 'info') {
        els.connectStatus.hidden = false;
        els.connectStatus.querySelector('.status-text').textContent = text;
        const dot = els.connectStatus.querySelector('.status-dot');
        dot.className = 'status-dot';
        if (type === 'success') dot.classList.add('success');
        else if (type === 'error') dot.classList.add('error');
        else if (type === 'warning') dot.classList.add('warning');
    }

    function hideConnectStatus() {
        els.connectStatus.hidden = true;
    }

    // ==================== System Audio ====================
    async function checkSystemAudio() {
        if (!els.systemAudioStatus) return;
        try {
            const resp = await fetch(`${baseUrl}/api/system-audio/check`);
            if (!resp.ok) throw new Error('not available');
            const data = await resp.json();

            els.systemAudioStatus.style.display = 'none';

            if (data.supported) {
                // Ready to capture
                els.btnSystemAudio.style.display = 'flex';
                if (els.systemAudioSetup) els.systemAudioSetup.style.display = 'none';
                // Already capturing (page reloaded, or started elsewhere)?
                const state = await fetch(`${baseUrl}/api/media/state`).then((r) => r.json()).catch(() => null);
                if (state && state.is_playing && state.mode === 'system') {
                    const btnText = els.btnSystemAudio.querySelector('.btn-text');
                    if (btnText) btnText.textContent = 'Live: stop capturing';
                    els.btnSystemAudio.classList.add('is-live');
                    els.btnSystemAudio.dataset.live = 'true';
                    watchSystemAudio('');
                }
            } else {
                // Show setup instructions
                if (els.systemAudioSetup) {
                    els.systemAudioSetup.style.display = 'block';
                    if (els.setupStepsText) els.setupStepsText.textContent = data.instructions || 'System audio not available.';
                }
                els.btnSystemAudio.style.display = 'none';
            }
        } catch (e) {
            if (els.systemAudioStatus) {
                els.systemAudioStatus.className = 'system-audio-notice';
                els.systemAudioStatus.textContent = 'Could not check system audio. Is the server running?';
            }
        }
    }

    let systemAudioWatch = null;

    function setSystemAudioNote(text, kind = '') {
        const note = $('#system-audio-note');
        if (!note) return;
        note.hidden = !text;
        note.textContent = text || '';
        note.className = `upload-status${kind ? ' ' + kind : ''}`;
    }

    /** While capturing, warn if the server hears only silence. */
    function watchSystemAudio(routeMessage) {
        clearInterval(systemAudioWatch);
        let warned = false;
        systemAudioWatch = setInterval(async () => {
            try {
                const state = await fetch(`${baseUrl}/api/media/state`).then((r) => r.json());
                if (!state.is_playing || state.mode !== 'system') {
                    clearInterval(systemAudioWatch);
                    resetSystemAudioButton();
                    return;
                }
                if (typeof state.capture_rate === 'number' && state.capture_rate < 0.97) {
                    warned = true;
                    setSystemAudioNote(
                        `This Mac is capturing audio slower than real time (${Math.round(state.capture_rate * 100)}%), ` +
                        'so listeners will hear breaks. ' + (state.backend === 'native'
                            ? 'Close other heavy apps, or restart OmniStream.'
                            : 'Allow Screen & System Audio Recording for the app running OmniStream ' +
                              '(System Settings → Privacy & Security) so it can capture without BlackHole, then restart it.'),
                        'is-warning',
                    );
                } else if (state.capture_silent && !warned) {
                    warned = true;
                    setSystemAudioNote(
                        "OmniStream isn't hearing anything. Play something on this Mac" +
                        (state.backend === 'native'
                            ? ' and check its volume is up.'
                            : ', and check that its sound output (Control Centre → Sound) is the Multi-Output Device.'),
                        'is-warning',
                    );
                } else if (!state.capture_silent && warned) {
                    warned = false;
                    setSystemAudioNote(routeMessage || '');
                }
            } catch (_) { /* server restarting; try again next tick */ }
        }, 2000);
    }

    function resetSystemAudioButton() {
        const btnText = els.btnSystemAudio.querySelector('.btn-text');
        if (btnText) btnText.textContent = 'Capture system audio';
        els.btnSystemAudio.classList.remove('is-live');
        els.btnSystemAudio.dataset.live = '';
        els.btnSystemAudio.disabled = false;
    }

    async function toggleSystemAudio() {
        if (!els.btnSystemAudio) return;
        if (els.btnSystemAudio.dataset.live) {
            setLoading(els.btnSystemAudio, true);
            try { await fetch(`${baseUrl}/api/media/stop`, { method: 'POST' }); } catch (_) {}
            setLoading(els.btnSystemAudio, false);
            clearInterval(systemAudioWatch);
            resetSystemAudioButton();
            setSystemAudioNote('Stopped.');
            return;
        }
        await startSystemAudio();
    }

    async function startSystemAudio() {
        if (!els.btnSystemAudio) return;
        const btnText = els.btnSystemAudio.querySelector('.btn-text');
        setLoading(els.btnSystemAudio, true);
        setSystemAudioNote('');

        try {
            const resp = await fetch(`${baseUrl}/api/media/load?source=system`, { method: 'POST' });
            const data = await resp.json();
            if (data.error) throw new Error(data.error);

            setLoading(els.btnSystemAudio, false);
            if (btnText) btnText.textContent = 'Live: stop capturing';
            els.btnSystemAudio.classList.add('is-live');
            els.btnSystemAudio.dataset.live = 'true';

            // macOS: the server may have switched the sound output so it can
            // hear the Mac. Say what happened, or what the host must do.
            const route = data.output_route;
            const routeMessage = route ? route.message : '';
            if (route && !route.ok) setSystemAudioNote(route.message, 'is-warning');
            else setSystemAudioNote(routeMessage);
            watchSystemAudio(route && route.ok ? routeMessage : '');

            if (els.npTitle) els.npTitle.textContent = 'System Audio';
            if (els.npSource) els.npSource.textContent = 'Capturing whatever is playing on this device';

        } catch (e) {
            setLoading(els.btnSystemAudio, false);
            resetSystemAudioButton();
            if (els.systemAudioSetup) {
                els.systemAudioSetup.style.display = 'block';
                if (els.setupStepsText) els.setupStepsText.textContent = e.message;
            }
        }
    }

    function setJoinStatus(text, type = 'info') {
        els.joinStatus.hidden = false;
        els.joinStatus.querySelector('.status-text').textContent = text;
        const dot = els.joinStatus.querySelector('.status-dot');
        dot.className = 'status-dot';
        if (type === 'success') dot.classList.add('success');
        else if (type === 'error') dot.classList.add('error');
        else if (type === 'warning') dot.classList.add('warning');
    }

    function setLoading(btn, loading) {
        btn.disabled = loading;
        const text = btn.querySelector('.btn-text');
        const loader = btn.querySelector('.btn-loader');
        if (text) text.hidden = loading;
        if (loader) loader.hidden = !loading;
    }

    // ==================== API Helpers ====================
    function getBaseUrl() {
        // Use current page host (server serves the web client)
        const host = window.location.host;
        return `${window.location.protocol}//${host}`;
    }

    async function apiCall(endpoint, params = {}) {
        const url = new URL(endpoint, baseUrl);
        Object.entries(params).forEach(([k, v]) => {
            if (v !== null && v !== undefined) url.searchParams.set(k, v);
        });

        const resp = await fetch(url.toString(), { method: endpoint.includes('list') || endpoint.includes('info') || endpoint.includes('pending') ? 'GET' : 'POST' });
        let data;
        try {
            data = await resp.json();
        } catch (_) {
            throw new Error(`Server returned ${resp.status} ${resp.statusText}`);
        }
        if (!resp.ok) {
            throw new Error(data.error || data.message || `Server returned ${resp.status}`);
        }
        return data;
    }

    /** Browser storage, or a stand-in that forgets on reload if the browser blocks it. */
    function openStorage(name) {
        try {
            window[name].getItem('');  // throws if the user blocks all cookies
            return window[name];
        } catch (_) {
            const values = new Map();
            return {
                getItem: (key) => values.get(key) ?? null,
                setItem: (key, value) => values.set(key, value),
                removeItem: (key) => values.delete(key),
            };
        }
    }

    /** Link that opens the current room on another device. */
    function roomLink() {
        const params = new URLSearchParams({ room: currentRoom.room_code });
        if (inviteToken) params.set('invite', inviteToken);
        return `${shareBase || baseUrl}/?${params}`;
    }

    /** Copy text, then show `done` on the button for a moment. */
    async function copyText(text, button, done) {
        const original = button.textContent;
        try {
            await navigator.clipboard.writeText(text);
        } catch (_) {
            // Browsers only offer navigator.clipboard on HTTPS and localhost,
            // not when the page is open at http://<this computer's address>.
            const field = document.createElement('textarea');
            field.value = text;
            field.style.position = 'fixed';
            field.style.opacity = '0';
            document.body.appendChild(field);
            field.select();
            const copied = document.execCommand('copy');
            field.remove();
            if (!copied) {
                prompt('Copy this:', text);
                return;
            }
        }
        button.textContent = done;
        setTimeout(() => { button.textContent = original; }, 2000);
    }

    // ==================== Room: Host Flow ====================
    async function createRoom() {
        const name = els.hostName.value.trim();
        if (!name) {
            els.hostName.classList.add('shake');
            setTimeout(() => els.hostName.classList.remove('shake'), 400);
            return;
        }

        setLoading(els.btnCreateRoom, true);

        try {
            const room = await apiCall('/api/rooms/create', {
                host_name: name,
                visibility: selectedVisibility,
            });
            if (room.visibility === 'invite') {
                // One link for everyone the host sends it to.
                const invite = await apiCall('/api/rooms/invite', {
                    room_code: room.room_code,
                    host_secret: room.host_secret,
                    max_uses: room.max_users,
                });
                room.invites = { [invite.token]: invite };
            }
            openDashboard(room);
        } catch (err) {
            alert('Error creating room: ' + err.message);
        } finally {
            setLoading(els.btnCreateRoom, false);
        }
    }

    /** Show the controls for a room we host. `room` is the server's host-level info. */
    function openDashboard(room) {
        currentRoom = room;
        hostSecret = room.host_secret;
        userId = room.host_id;
        inviteToken = Object.keys(room.invites)[0] || null;
        tabMemory.setItem(HOSTED_ROOM_KEY, JSON.stringify({
            room_code: room.room_code,
            host_secret: room.host_secret,
        }));

        els.hostRoomCode.textContent = room.room_code;
        els.pendingPanel.hidden = room.visibility !== 'private';
        updateDashboardUsers(room);
        showScreen('hostDashboard');

        clearInterval(dashboardPollInterval);
        dashboardPollInterval = setInterval(() => {
            refreshDashboard();
            if (currentRoom && currentRoom.visibility === 'private') pollPendingRequests();
        }, 2000);
    }

    /** After a page reload, return to the room we were hosting. False if there isn't one. */
    async function resumeHosting() {
        const saved = tabMemory.getItem(HOSTED_ROOM_KEY);
        if (!saved) return false;
        try {
            openDashboard(await apiCall('/api/rooms/info', JSON.parse(saved)));
            return true;
        } catch (_) {
            tabMemory.removeItem(HOSTED_ROOM_KEY);  // closed, or the server restarted
            return false;
        }
    }

    async function pollPendingRequests() {
        if (!currentRoom || !hostSecret) return;

        try {
            const result = await apiCall('/api/rooms/pending', {
                room_code: currentRoom.room_code,
                host_secret: hostSecret,
            });

            renderPendingRequests(result.pending || {});
        } catch (err) {
            // Silent — network blip
        }
    }

    function renderPendingRequests(pending) {
        els.pendingList.innerHTML = '';
        const entries = Object.entries(pending);

        if (entries.length === 0) {
            els.pendingEmpty.hidden = false;
            return;
        }

        els.pendingEmpty.hidden = true;

        entries.forEach(([uid, info]) => {
            const item = document.createElement('div');
            item.className = 'pending-item';
            const name = document.createElement('span');
            name.className = 'pending-name';
            name.textContent = info.display_name;
            const actions = document.createElement('div');
            actions.className = 'pending-actions';
            const approve = document.createElement('button');
            approve.className = 'btn-approve';
            approve.textContent = 'Approve';
            const reject = document.createElement('button');
            reject.className = 'btn-reject';
            reject.textContent = 'Decline';
            actions.append(approve, reject);
            item.append(name, actions);

            approve.addEventListener('click', () => approveUser(uid));
            reject.addEventListener('click', () => rejectUser(uid));

            els.pendingList.appendChild(item);
        });
    }

    async function approveUser(uid) {
        try {
            await apiCall('/api/rooms/approve', {
                room_code: currentRoom.room_code,
                user_id: uid,
                host_secret: hostSecret,
            });
            pollPendingRequests();
            refreshDashboard();
        } catch (err) {
            console.error('Failed to approve:', err);
        }
    }

    async function rejectUser(uid) {
        try {
            await apiCall('/api/rooms/reject', {
                room_code: currentRoom.room_code,
                user_id: uid,
                host_secret: hostSecret,
            });
            pollPendingRequests();
        } catch (err) {
            console.error('Failed to reject:', err);
        }
    }

    async function refreshDashboard() {
        if (!currentRoom || !hostSecret) return;
        try {
            const info = await apiCall('/api/rooms/info', {
                room_code: currentRoom.room_code,
                host_secret: hostSecret,   // Include secret so server returns full user list
            });
            updateDashboardUsers(info);
        } catch (err) {
            // Silent
        }
    }

    function updateDashboardUsers(roomInfo) {
        // Someone who closes the page stays in the room so they can come back,
        // but only show who is here now.
        const present = Object.entries(roomInfo.users || {})
            .filter(([uid, u]) => u.connected || uid === userId);
        els.userCount.textContent = present.length;

        els.usersList.innerHTML = '';
        if (present.length) {
            present.forEach(([uid, u]) => {
                const item = document.createElement('div');
                item.className = 'user-item';
                const name = document.createElement('span');
                name.className = 'user-name';
                name.textContent = u.display_name;
                item.appendChild(name);
                if (uid === userId) {
                    const badge = document.createElement('span');
                    badge.className = 'user-badge-host';
                    badge.textContent = 'Host';
                    item.appendChild(badge);
                }
                els.usersList.appendChild(item);
            });
        }
    }

    async function closeRoom() {
        if (!currentRoom || !hostSecret) return;
        if (!confirm('Close this room? All listeners will be disconnected.')) return;

        try {
            await apiCall('/api/rooms/close', {
                room_code: currentRoom.room_code,
                host_secret: hostSecret,
            });
        } catch (err) {
            // Room might already be gone
        }

        disconnect();
        currentRoom = null;
        hostSecret = null;
    }

    // ==================== Room: Join Flow ====================
    async function joinRoom() {
        const name = els.joinName.value.trim();
        const code = els.roomCode.value.trim().toUpperCase();

        if (!name) {
            els.joinName.classList.add('shake');
            setTimeout(() => els.joinName.classList.remove('shake'), 400);
            return;
        }
        if (!code || code.length < 4) {
            els.roomCode.classList.add('shake');
            setTimeout(() => els.roomCode.classList.remove('shake'), 400);
            setJoinStatus('Enter a valid room code', 'error');
            return;
        }

        setLoading(els.btnJoinRoom, true);

        try {
            const result = await apiCall('/api/rooms/join', {
                room_code: code,
                display_name: name,
                invite_token: window._pendingInviteToken || undefined,
            });
            // Clear pending invite token after use
            window._pendingInviteToken = null;

            userId = result.user_id;

            if (result.status === 'approved') {
                // Auto-joined (public room or already approved)
                currentRoom = result.room;
                setJoinStatus('Joined! Connecting to audio...', 'success');
                connectToStream();
            } else if (result.status === 'pending') {
                // Private room — show waiting room.
                // We open the WebSocket NOW (in waiting state) so the server can push
                // the room_approved event directly without polling.
                currentRoom = result.room;
                els.waitingRoomCode.textContent = code;
                els.waitingHostName.textContent = result.room.host_name || '—';
                els.waitingStatus.textContent = 'Waiting for the host…';
                showScreen('waiting');

                // Connect to audio WS while waiting — server will push room_approved/rejected
                connectToStream({ waitingForApproval: true });
            } else if (result.status === 'rejected') {
                setJoinStatus(result.message || 'Join request rejected', 'error');
            } else {
                setJoinStatus(result.message || 'Failed to join', 'error');
            }
        } catch (err) {
            setJoinStatus('Error: ' + err.message, 'error');
        } finally {
            setLoading(els.btnJoinRoom, false);
        }
    }

    // ==================== WebSocket Connection ====================
    /**
     * Get the audio player ready for a new connection. Reuses the same one when
     * reconnecting: phones keep a new AudioContext silent until the next tap.
     */
    async function preparePlayer() {
        if (player) player.stop();
        else player = new OmniAudioPlayer();
        await player.init();
    }

    /**
     * Open the audio connection, and keep it open.
     * @param {string} [server] - address typed in by the listener, like
     *   "192.168.1.42:8000" or "http://192.168.1.42:8000". This page's own
     *   server if left out.
     */
    async function connectToStream({ waitingForApproval = false, server = '' } = {}) {
        // Browsers only allow wss:// from an HTTPS page (a Cloudflare Tunnel is always HTTPS).
        const secure = window.location.protocol === 'https:' || /^(https|wss):/i.test(server);
        const host = server.replace(/^[a-z]+:\/\//i, '').replace(/\/.*$/, '') || window.location.host;
        // user_id links this connection to the room, so the server can push us its events.
        const wsParams = userId && !server ? `?user_id=${encodeURIComponent(userId)}` : '';
        const wsUrl = `${secure ? 'wss:' : 'ws:'}//${host}/ws/audio${wsParams}`;
        let hasOpened = false;
        _isIntentionalDisconnect = false;

        // Avoid replacing a healthy socket when the host taps Connect twice or
        // a reconnect timer fires after the socket has already recovered.
        if (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING)) {
            return;
        }

        try {
            await preparePlayer();

            const socket = new WebSocket(wsUrl);
            ws = socket;
            socket.binaryType = 'arraybuffer';

            socket.onopen = () => {
                console.log('[App] WebSocket connected');
                hasOpened = true;
                _reconnectAttempt = 0;
                if (_reconnectTimer) { clearTimeout(_reconnectTimer); _reconnectTimer = null; }
            };

            socket.onmessage = handleMessage;

            socket.onclose = (event) => {
                if (ws !== socket) return;
                console.log('[App] WebSocket closed:', event.code, event.reason);
                if (server && !hasOpened && _reconnectAttempt === 0) {
                    // Nothing answered at the address they typed. Trying again won't help.
                    handleDisconnect({ intentional: true });
                    setConnectStatus(`Couldn't reach ${host}. Check the address, and that OmniStream is running there.`, 'error');
                    return;
                }
                handleDisconnect({ wasWaiting: waitingForApproval, server });
            };

            socket.onerror = (error) => {
                if (ws !== socket) return;
                console.error('[App] WebSocket error:', error);
                setConnectStatus('Connection failed', 'error');
            };
        } catch (err) {
            console.error('[App] Connection error:', err);
            setLoading(els.btnConnect, false);
            setConnectStatus(server ? `"${server}" isn't a server address.` : `Error: ${err.message}`, 'error');
        }
    }

    /** Listen by server address instead of a room code. */
    async function directConnect() {
        const server = els.serverUrl.value.trim();
        if (!server) {
            els.serverUrl.classList.add('shake');
            setTimeout(() => els.serverUrl.classList.remove('shake'), 400);
            setConnectStatus('Enter a server address', 'error');
            return;
        }
        setLoading(els.btnConnect, true);
        setConnectStatus('Connecting...', 'warning');
        _reconnectAttempt = 0;
        await connectToStream({ server });
    }

    function disconnect() {
        // Keep server-side room membership in sync with the UI.  Without this,
        // listeners who leave still consume a room slot until the host closes it.
        if (userId) {
            apiCall('/api/rooms/leave', { user_id: userId }).catch(() => {});
        }
        endSession();
    }

    /** Close the connection for good and go back to the home screen. */
    function endSession() {
        _isIntentionalDisconnect = true;
        if (_reconnectTimer) { clearTimeout(_reconnectTimer); _reconnectTimer = null; }
        if (ws) {
            ws.close();
            ws = null;
        }
        handleDisconnect({ intentional: true });
    }

    function handleDisconnect({ intentional = false, wasWaiting = false, server = '' } = {}) {
        if (player) {
            player.stop();
        }
        if (syncClient) {
            syncClient.stop();
            syncClient = null;
        }
        releaseWakeLock();
        clearInterval(statsInterval);
        clearInterval(latencyReportInterval);
        latencyReportInterval = null;
        clearInterval(_audioUnlockCheckInterval);
        _audioUnlockCheckInterval = null;
        statsInterval = null;

        setLoading(els.btnConnect, false);

        if (intentional || _isIntentionalDisconnect) {
            // User chose to leave — always go home
            showScreen('home');
            setConnectStatus('Disconnected', 'warning');
            clearInterval(dashboardPollInterval);
            tabMemory.removeItem(HOSTED_ROOM_KEY);
            currentRoom = null;
            hostSecret = null;
            userId = null;
        } else if (wasWaiting) {
            // Unexpected drop while in waiting room — stay on waiting screen and reconnect
            // so the server can still push room_approved/rejected via WebSocket
            if (els.waitingStatus) {
                els.waitingStatus.textContent = 'Connection lost, reconnecting…';
            }
            _scheduleReconnect({ waitingForApproval: true });
        } else {
            // Unexpected drop while listening — try to reconnect to resume audio
            _scheduleReconnect({ server });
        }

        ws = null;
        clientId = null;
    }

    function _scheduleReconnect({ waitingForApproval = false, server = '' } = {}) {
        if (_isIntentionalDisconnect) return;
        _reconnectAttempt++;
        const delay = Math.min(1000 * Math.pow(1.5, _reconnectAttempt), 15000);
        console.log(`[App] Reconnecting in ${Math.round(delay)}ms (attempt ${_reconnectAttempt})`);
        setConnectStatus(`Reconnecting… (attempt ${_reconnectAttempt})`, 'warning');

        _reconnectTimer = setTimeout(async () => {
            if (_isIntentionalDisconnect) return;
            console.log('[App] Attempting reconnect...');
            await connectToStream({ waitingForApproval, server });
        }, delay);
    }

    // ==================== Mobile Audio Unlock ====================
    /**
     * On iOS/Android, AudioContext stays suspended until a user gesture.
     * Poll every second and show a "Tap to Enable Audio" banner if suspended.
     * Once the user taps or the context resumes automatically, hide the banner.
     */
    function _startAudioUnlockCheck() {
        if (_audioUnlockCheckInterval) return;

        const banner = document.getElementById('audio-unlock-banner');

        // Expose unlock function for the banner's onclick
        window._unlockAudio = async () => {
            if (player) {
                await player.resumeIfSuspended();
                // Also try creating a silent buffer to truly unlock WebKit
                try {
                    if (player.audioContext) {
                        const buf = player.audioContext.createBuffer(1, 1, 22050);
                        const src = player.audioContext.createBufferSource();
                        src.buffer = buf;
                        src.connect(player.audioContext.destination);
                        src.start(0);
                    }
                } catch (e) { /* ignore */ }
            }
            if (banner) banner.style.display = 'none';
        };

        _audioUnlockCheckInterval = setInterval(() => {
            if (!player || !player.audioContext) return;
            if (player.audioContext.state === 'suspended') {
                if (banner) banner.style.display = 'block';
            } else {
                if (banner) banner.style.display = 'none';
                // Stop polling once unlocked
                clearInterval(_audioUnlockCheckInterval);
                _audioUnlockCheckInterval = null;
            }
        }, 1000);
    }

    // ==================== Wake Lock ====================
    async function acquireWakeLock() {
        if (!('wakeLock' in navigator)) return;
        try {
            wakeLock = await navigator.wakeLock.request('screen');
            console.log('[WakeLock] Acquired');
            wakeLock.addEventListener('release', () => console.log('[WakeLock] Released'));
        } catch (err) {
            console.warn('[WakeLock] Failed:', err.message);
        }
    }

    function releaseWakeLock() {
        if (wakeLock) {
            wakeLock.release();
            wakeLock = null;
        }
    }

    // ==================== Message Handling ====================
    function handleMessage(event) {
        if (event.data instanceof ArrayBuffer) {
            if (player) player.processPacket(event.data);
            return;
        }

        try {
            const msg = JSON.parse(event.data);
            handleControlMessage(msg);
        } catch (err) {
            console.warn('[App] Failed to parse message:', err);
        }
    }

    function handleControlMessage(msg) {
        // Heartbeats carry the room-wide playout delay; read it before the
        // sync client consumes the message.
        if (player && typeof msg.playout_delay_ms === 'number') {
            player.setRoomDelay(msg.playout_delay_ms);
        }
        if (syncClient && syncClient.handleMessage(msg)) return;

        switch (msg.type) {
            case 'connected':
                handleConnected(msg);
                break;
            case 'pong':
                break;
            case 'subscribed':
                console.log('[App] Subscribed to channel:', msg.channel_id);
                break;
            case 'room_approved':
                handleRoomApproved(msg);
                break;
            case 'room_rejected':
                handleRoomRejected(msg);
                break;
            case 'room_closed':
                endSession();
                setConnectStatus(msg.message || 'The host closed the room.', 'warning');
                break;
            case 'play_start':
                handlePlayStart(msg);
                break;
            case 'play_stop':
                handlePlayStop();
                break;
            default:
                console.log('[App] Unknown message:', msg.type);
        }
    }

    function showNowPlaying(title) {
        const host = currentRoom && currentRoom.host_name;
        els.npTitle.textContent = title || 'Audio stream';
        els.npSource.textContent = host ? `From ${host}` : 'Live stream';
    }

    function handlePlayStart(msg) {
        // Server broadcasts this when host clicks "Stream This".
        // play_at_ms is server wall-clock time (Date.now() equivalent on server).
        // syncClient.offset = server_time - client_Date.now(), so:
        //   client_Date.now_at_play = play_at_ms - offset
        // Converted to performance.now() space to time the "Playing" label.
        const playAtServerMs = msg.play_at_ms;
        const offsetMs = syncClient ? syncClient.offset : 0;
        // When server time = play_at_ms, client Date.now() = play_at_ms - offset
        const clientDateAtPlay = playAtServerMs - offsetMs;
        // Convert to performance.now() space: perf ≈ Date.now() - pageLoadDate + pageLoadPerf
        const nowDate = Date.now();
        const nowPerf = performance.now();
        const playAtPerfMs = nowPerf + (clientDateAtPlay - nowDate);
        const delayMs = Math.max(0, playAtPerfMs - nowPerf);

        console.log(`[App] play_start — server_play_at=${playAtServerMs}, offset=${offsetMs.toFixed(1)}ms, delay=${delayMs.toFixed(0)}ms`);

        // Update now-playing UI immediately
        showNowPlaying(msg.source);
        if (els.npStatusIcon) els.npStatusIcon.textContent = '';
        if (els.npStatusText) els.npStatusText.textContent = 'Buffering…';

        // Frames carry their own play time; just drop the previous stream's tail.
        if (player) {
            player.newStream();
        }

        // The host's Mac already plays system audio itself. Playing the stream
        // here too would double it and feed back into the capture.
        if (player) {
            const echo = Boolean(hostSecret) && msg.mode === 'system';
            player.setEchoMute(echo);
            if (echo && els.npSource) {
                els.npSource.textContent = 'Muted on this computer: it already plays the sound.';
            }
        }

        // After delay, update UI to playing
        clearTimeout(playStartTimer);
        playStartTimer = setTimeout(() => {
            if (els.npStatusIcon) els.npStatusIcon.textContent = '';
            if (els.npStatusText) els.npStatusText.textContent = 'Playing';
            if (els.npStatus) els.npStatus.classList.add('playing');
            if (player) player.startVisualizer(els.canvas);
        }, delayMs);
    }

    /** The song ended, or the host stopped it. */
    function handlePlayStop() {
        clearTimeout(playStartTimer);
        if (player) player.lastPacketTime = 0;  // or updateStats() shows "Streaming" again
        els.npStatus.classList.remove('playing');
        els.npStatusText.textContent = 'Waiting for audio';
        els.npTitle.textContent = 'Nothing playing';
        els.npSource.textContent = 'Stay on this page. Sound starts by itself.';
        showFileStopped();
    }

    function handleRoomApproved(msg) {
        console.log('[App] Room approved by host!');
        if (msg.room) currentRoom = msg.room;

        // Update waiting screen briefly, then jump to player
        if (els.waitingStatus) {
            els.waitingStatus.textContent = 'Approved. Starting audio…';
            els.waitingStatus.style.color = 'var(--success)';
        }

        // The WS connection is already open — just transition to player screen
        setTimeout(() => {
            // Fake a connected event to trigger player screen transition
            if (ws && ws.readyState === WebSocket.OPEN) {
                showScreen('player');
                if (currentRoom && currentRoom.room_code) {
                    els.playerRoomCode.textContent = currentRoom.room_code;
                    els.playerRoomCode.hidden = false;
                }
                if (player) player.startEngine();
                statsInterval = setInterval(updateStats, 500);
                acquireWakeLock();
                _startAudioUnlockCheck();  // Mobile AudioContext unlock monitor
                if (player && !player.isPlaying) {
                    player.startVisualizer(els.canvas);
                }
            }
        }, 600);
    }

    function handleRoomRejected(msg) {
        console.log('[App] Room join rejected.');
        endSession();
        showScreen('join');
        setJoinStatus(msg.message || 'Your request was rejected by the host.', 'error');
    }

    function handleConnected(msg) {
        clientId = msg.client_id;
        console.log('[App] Registered as:', clientId);

        if (msg.audio_config && player) {
            player.configure(msg.audio_config);
        }

        syncClient = new SyncClient();
        syncClient.start(ws, msg.sync_config || {});

        if (player) {
            player.setClock(() => ({
                offset: syncClient ? syncClient.offset : 0,
                ready: Boolean(syncClient && syncClient.isSynced),
            }));
            player.setHeadphoneDelay(headphoneDelayMs);
            if (typeof msg.playout_delay_ms === 'number') player.setRoomDelay(msg.playout_delay_ms);
        }
        clearInterval(latencyReportInterval);
        latencyReportInterval = setInterval(sendLatencyReport, 1000);

        // ── Sync quality callback ────────────────────────────────────────
        syncClient.onSyncUpdate = (isSynced, offset, rtt, quality) => {
            _applySyncQualityBadge(quality);
        };

        // ── Hard resync callback ─────────────────────────────────────────
        // Called when the clock offset jumps by more than maxDriftMs.
        syncClient.onHardResync = (driftMs, serverPositionMs) => {
            console.warn(`[App] Hard resync — drift=${driftMs.toFixed(1)}ms, flushing audio buffers`);

            // The playout engine re-aligns on its own once the clock offset
            // is corrected, so there is nothing to flush here.

            // Show a brief visual indicator
            const badge = _getSyncBadgeEl();
            if (badge) {
                badge.textContent = 'Resyncing';
                badge.style.color = 'var(--warning)';
            }
        };

        setLoading(els.btnConnect, false);

        // Only navigate to player if we're NOT in waiting-for-approval mode.
        // If we're waiting, room_approved event will trigger the navigation.
        // (Unless the host approved while this phone was offline.)
        const waitingForApproval = screens.waiting.classList.contains('active') && !msg.audio_authorized;
        if (!waitingForApproval) {
            showScreen('player');
        }

        // Show room code badge if in a room
        if (currentRoom && currentRoom.room_code && !waitingForApproval) {
            els.playerRoomCode.textContent = currentRoom.room_code;
            els.playerRoomCode.hidden = false;
        } else if (!waitingForApproval) {
            els.playerRoomCode.hidden = true;
        }

        if (msg.is_playing) {
            els.npStatusIcon.textContent = '';
            els.npStatusText.textContent = 'Streaming';
            els.npStatus.classList.add('playing');
            showNowPlaying(msg.source);

            if (player) player.startVisualizer(els.canvas);
        } else {
            els.npStatusIcon.textContent = '';
            els.npStatusText.textContent = 'Waiting for audio';
            els.npTitle.textContent = 'Nothing playing yet';
            els.npSource.textContent = "The host hasn't started anything.";
        }

        if (!waitingForApproval) {
            if (player) player.startEngine();
            statsInterval = setInterval(updateStats, 500);
            acquireWakeLock();
            _startAudioUnlockCheck();  // Mobile AudioContext unlock monitor
        }

        if (player && !player.isPlaying && !waitingForApproval) {
            player.startVisualizer(els.canvas);
        }
    }

    // ==================== Stats ====================
    function updateStats() {
        if (!player) return;
        const stats = player.getStats();

        // How far this device's playback is from the room's shared timeline.
        els.statPackets.textContent = stats.isPlaying
            ? `${Math.abs(stats.syncErrorMs) < 0.05 ? '0.0' : stats.syncErrorMs.toFixed(1)}ms`
            : '—';
        els.statDropped.textContent = formatNumber(stats.gaps + stats.dropped);
        els.statBuffer.textContent = `${stats.bufferMs}ms`;

        if (syncClient) {
            const syncStats = syncClient.getStats();
            els.statLatency.textContent = syncStats.rtt > 0 ? `${Math.round(syncStats.rtt)}ms` : '—';

            if (syncStats.isSynced) {
                const off = syncStats.offset;
                const sign = off >= 0 ? '+' : '';
                els.statOffset.textContent = `${sign}${off.toFixed(1)}ms`;
                els.statOffset.style.color = Math.abs(off) < 50
                    ? 'var(--success)'
                    : Math.abs(off) < 200 ? 'var(--warning)' : 'var(--error)';
            } else {
                els.statOffset.textContent = 'Syncing…';
                els.statOffset.style.color = 'var(--text-tertiary)';
            }

            // Quality badge: Synced / Good / Fair / Poor / Unsynced
            _applySyncQualityBadge(syncStats.quality);
        }

        els.statJitter.textContent = stats.jitterMs > 0 ? `${stats.jitterMs}ms` : '—';
        els.statDelay.textContent = stats.roomDelayMs !== null ? `${stats.roomDelayMs}ms` : '—';

        const now = performance.now();
        if (stats.isPlaying && player.lastPacketTime > 0 && (now - player.lastPacketTime < 1000)) {
            if (els.npStatusText.textContent !== 'Streaming') {
                els.npStatusIcon.textContent = '';
                els.npStatusText.textContent = 'Streaming';
                els.npStatus.classList.add('playing');
            }
        }
    }

    /**
     * Tell the server how much delay this device needs to play without gaps.
     * The room delay becomes the largest need, so everyone stays in sync.
     */
    function sendLatencyReport() {
        if (!player || !ws || ws.readyState !== WebSocket.OPEN) return;
        const report = player.getLatencyNeed();
        if (report === null) return;
        ws.send(JSON.stringify({ type: 'latency_report', ...report }));
    }

    function renderHeadphoneDelay() {
        if (els.headphoneDelay) els.headphoneDelay.value = String(headphoneDelayMs);
        if (els.headphoneDelayValue) els.headphoneDelayValue.textContent = `${headphoneDelayMs} ms`;
        document.querySelectorAll('[data-headphone-delay]').forEach((b) => {
            b.classList.toggle('selected', Number(b.dataset.headphoneDelay) === headphoneDelayMs);
        });
    }

    function setHeadphoneDelay(ms) {
        headphoneDelayMs = Math.max(0, Math.min(500, Math.round(Number(ms) / 10) * 10 || 0));
        deviceMemory.setItem(HEADPHONE_DELAY_KEY, String(headphoneDelayMs));
        renderHeadphoneDelay();
        if (player) player.setHeadphoneDelay(headphoneDelayMs);
        sendLatencyReport();
    }

    function formatNumber(n) {
        if (n >= 1000000) return (n / 1000000).toFixed(1) + 'M';
        if (n >= 1000) return (n / 1000).toFixed(1) + 'K';
        return n.toString();
    }

    /** Get the stat-sync DOM element (the sync quality badge). */
    function _getSyncBadgeEl() {
        return els.statSync;
    }

    /**
     * Update the sync quality badge text and color.
     * @param {'synced'|'good'|'fair'|'poor'|'unsynced'} quality
     */
    function _applySyncQualityBadge(quality) {
        const el = _getSyncBadgeEl();
        if (!el) return;
        const MAP = {
            synced:  { label: 'Synced',  color: 'var(--success)' },
            good:    { label: 'Good',     color: 'var(--success)' },
            fair:    { label: 'Fair',     color: 'var(--warning)' },
            poor:    { label: 'Poor',     color: 'var(--error)'   },
            unsynced:{ label: 'Syncing…', color: 'var(--text-tertiary)' },
        };
        const entry = MAP[quality] || MAP.unsynced;
        el.textContent = entry.label;
        el.style.color = entry.color;
    }

    // ==================== Volume Control ====================
    function updateVolume(value) {
        if (player) player.setVolume(value / 100);
        els.volumeFill.style.width = value + '%';
        els.volumeValue.textContent = value + '%';

        if (value === 0) {
            els.iconVolume.hidden = true;
            els.iconMuted.hidden = false;
        } else {
            els.iconVolume.hidden = false;
            els.iconMuted.hidden = true;
        }
    }

    function toggleMute() {
        if (isMuted) {
            isMuted = false;
            els.volumeSlider.value = lastVolume;
            updateVolume(lastVolume);
        } else {
            isMuted = true;
            lastVolume = parseInt(els.volumeSlider.value) || 80;
            els.volumeSlider.value = 0;
            updateVolume(0);
        }
    }

    // ==================== Auto-detect ====================
    function autoDetectServer() {
        const pageHost = window.location.host;
        if (pageHost && pageHost !== '' && !pageHost.includes('localhost:')) {
            els.serverUrl.value = pageHost;
        } else if (pageHost.includes('localhost')) {
            els.serverUrl.value = `localhost:${window.location.port || '8000'}`;
        }
    }

    // ==================== Media Upload ====================
    async function uploadMedia(file) {
        const formData = new FormData();
        formData.append('file', file);

        const streamFileBtn = $('#btn-stream-file');
        const uploadStatus = $('#upload-status');

        if (streamFileBtn) streamFileBtn.style.display = 'none';
        if (uploadStatus) { uploadStatus.textContent = `Uploading ${file.name}...`; uploadStatus.hidden = false; }

        try {
            const resp = await fetch(`${baseUrl}/api/media/upload`, {
                method: 'POST',
                body: formData,
            });
            const result = await resp.json();

            if (result.status === 'ready') {
                if (uploadStatus) {
                    uploadStatus.textContent = `Loaded ${result.filename}`;
                    uploadStatus.style.color = 'var(--success)';
                }
                // Show the "Stream This" button with the file path stored
                if (streamFileBtn) {
                    streamFileBtn.dataset.filepath = result.path;
                    streamFileBtn.dataset.streaming = '';
                    streamFileBtn.querySelector('.btn-text').textContent = `Play “${result.filename}” for everyone`;
                    streamFileBtn.style.display = 'flex';
                }
            } else {
                const errMsg = result.error || 'Upload failed';
                if (uploadStatus) { uploadStatus.textContent = errMsg; uploadStatus.style.color = 'var(--error)'; }
            }
        } catch (err) {
            if (uploadStatus) { uploadStatus.textContent = `Upload failed: ${err.message}`; uploadStatus.style.color = 'var(--error)'; }
        }
    }

    /** Host dashboard: turn the file's "Stop" button back into "Play". */
    function showFileStopped() {
        const streamFileBtn = $('#btn-stream-file');
        const uploadStatus = $('#upload-status');
        if (!streamFileBtn.dataset.streaming) return;
        const name = streamFileBtn.dataset.filepath.split(/[\\/]/).pop();
        streamFileBtn.dataset.streaming = '';
        streamFileBtn.querySelector('.btn-text').textContent = `Play “${name}” for everyone`;
        uploadStatus.textContent = 'Stopped.';
        uploadStatus.style.color = '';
    }

    /** A file can already be playing: the page was reloaded, or it was started with --play. */
    async function offerToStopFile() {
        const streamFileBtn = $('#btn-stream-file');
        if (streamFileBtn.dataset.filepath) return;
        const state = await fetch(`${baseUrl}/api/media/state`).then((r) => r.json()).catch(() => ({}));
        if (!state.is_playing || state.mode !== 'file') return;
        streamFileBtn.dataset.filepath = state.path;
        streamFileBtn.dataset.streaming = 'true';
        streamFileBtn.querySelector('.btn-text').textContent = 'Stop';
        streamFileBtn.style.display = 'flex';
        const uploadStatus = $('#upload-status');
        uploadStatus.textContent = `Playing ${state.source} for everyone.`;
        uploadStatus.hidden = false;
    }

    async function stopStream() {
        const streamFileBtn = $('#btn-stream-file');
        const uploadStatus = $('#upload-status');
        setLoading(streamFileBtn, true);
        try {
            await fetch(`${baseUrl}/api/media/stop`, { method: 'POST' });
        } catch (err) {
            if (uploadStatus) { uploadStatus.textContent = `Could not stop: ${err.message}`; uploadStatus.style.color = 'var(--error)'; }
            return;
        } finally {
            setLoading(streamFileBtn, false);
        }
        showFileStopped();
    }

    async function streamFile(filePath) {
        const streamFileBtn = $('#btn-stream-file');
        const uploadStatus = $('#upload-status');

        if (streamFileBtn) setLoading(streamFileBtn, true);

        try {
            const resp = await fetch(`${baseUrl}/api/media/play?source=${encodeURIComponent(filePath)}`, {
                method: 'POST',
            });
            const result = await resp.json();

            if (result.status === 'streaming') {
                if (uploadStatus) {
                    uploadStatus.textContent = 'Playing for everyone.';
                    uploadStatus.style.color = 'var(--accent-primary)';
                }
                if (streamFileBtn) {
                    streamFileBtn.querySelector('.btn-text').textContent = 'Stop';
                    streamFileBtn.dataset.streaming = 'true';
                    setLoading(streamFileBtn, false);
                }

                // Auto-connect the HOST's own browser to hear the audio too.
                // The host gets the play_start event over WS just like all guests.
                if (!ws || ws.readyState !== WebSocket.OPEN) {
                    connectToStream();
                }
            } else {
                const errMsg = result.error || 'Failed to start stream';
                if (uploadStatus) { uploadStatus.textContent = errMsg; uploadStatus.style.color = 'var(--error)'; }
                if (streamFileBtn) setLoading(streamFileBtn, false);
            }
        } catch (err) {
            if (uploadStatus) { uploadStatus.textContent = `Upload failed: ${err.message}`; uploadStatus.style.color = 'var(--error)'; }
            if (streamFileBtn) setLoading(streamFileBtn, false);
        }
    }

    // ==================== Event Listeners ====================
    function initEventListeners() {
        // Home screen
        els.btnHost.addEventListener('click', () => showScreen('hostSetup'));
        els.btnJoin.addEventListener('click', () => showScreen('join'));

        // Direct connect
        els.btnConnect.addEventListener('click', directConnect);
        els.serverUrl.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') directConnect();
            hideConnectStatus();
        });

        // Host setup
        els.btnCreateRoom.addEventListener('click', createRoom);
        els.btnBackHomeHost.addEventListener('click', () => showScreen('home'));
        els.hostName.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') createRoom();
        });

        // Visibility radio group
        els.visibilityOptions.querySelectorAll('.radio-option').forEach(opt => {
            opt.addEventListener('click', () => {
                els.visibilityOptions.querySelectorAll('.radio-option').forEach(o => o.classList.remove('selected'));
                opt.classList.add('selected');
                selectedVisibility = opt.dataset.value;
            });
        });

        // Host dashboard
        els.btnCopyCode.addEventListener('click', () => {
            copyText(els.hostRoomCode.textContent, els.btnCopyCode, 'Copied');
        });

        // Share Link button — copies the full join URL (public if tunnel active, LAN otherwise)
        const btnShareLink = $('#btn-share-link');
        if (btnShareLink) {
            btnShareLink.addEventListener('click', () => {
                copyText(roomLink(), btnShareLink, 'Link copied');
            });
        }

        // QR Code toggle
        const btnShowQr = $('#btn-show-qr');
        const qrContainer = $('#qr-container');
        const qrImage = $('#qr-image');
        if (btnShowQr && qrContainer && qrImage) {
            btnShowQr.addEventListener('click', async () => {
                if (!qrContainer.hidden) {
                    qrContainer.hidden = true;
                    btnShowQr.textContent = 'Show QR';
                    return;
                }
                // Fetch QR from server
                const params = new URLSearchParams({ room_code: currentRoom.room_code });
                if (inviteToken) params.set('invite', inviteToken);
                try {
                    const resp = await fetch(`${baseUrl}/api/qr?${params}`);
                    const data = await resp.json();
                    if (data.data_uri) {
                        qrImage.src = data.data_uri;
                        qrContainer.hidden = false;
                        btnShowQr.textContent = 'Hide QR';
                    }
                } catch (e) {
                    console.error('QR fetch failed:', e);
                }
            });
        }

        els.btnHostConnectStream.addEventListener('click', () => {
            if (ws && ws.readyState === WebSocket.OPEN) {
                showScreen('player');  // already connected: just show the player
            } else {
                connectToStream();
            }
        });
        els.btnCloseRoom.addEventListener('click', closeRoom);

        // System audio button
        if (els.btnSystemAudio) {
            els.btnSystemAudio.addEventListener('click', toggleSystemAudio);
        }

        // Media upload (drag-drop + file picker)
        const mediaDropZone = $('#media-drop-zone');
        const mediaFileInput = $('#media-file-input');

        if (mediaDropZone && mediaFileInput) {
            mediaDropZone.addEventListener('click', () => mediaFileInput.click());
            mediaDropZone.addEventListener('dragover', (e) => {
                e.preventDefault();
                mediaDropZone.classList.add('drag-over');
            });
            mediaDropZone.addEventListener('dragleave', () => mediaDropZone.classList.remove('drag-over'));
            mediaDropZone.addEventListener('drop', (e) => {
                e.preventDefault();
                mediaDropZone.classList.remove('drag-over');
                const file = e.dataTransfer.files[0];
                if (file) uploadMedia(file);
            });
            mediaFileInput.addEventListener('change', (e) => {
                const file = e.target.files[0];
                if (file) uploadMedia(file);
                mediaFileInput.value = '';
            });
        }

        // "Stream This Song" button — shown after upload
        const streamFileBtn = $('#btn-stream-file');
        if (streamFileBtn) {
            // One handler toggles between play and stop.
            streamFileBtn.addEventListener('click', () => {
                const fp = streamFileBtn.dataset.filepath;
                if (!fp) return;
                if (streamFileBtn.dataset.streaming) {
                    stopStream();
                } else {
                    streamFile(fp);
                }
            });
        }

        // Join
        els.btnJoinRoom.addEventListener('click', joinRoom);
        els.btnBackHomeJoin.addEventListener('click', () => showScreen('home'));
        els.joinName.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') joinRoom();
        });
        els.roomCode.addEventListener('keydown', (e) => {
            if (e.key === 'Enter') joinRoom();
        });
        // Auto-format room code (add dash after 3 chars)
        els.roomCode.addEventListener('input', (e) => {
            let v = e.target.value.replace(/[^A-Za-z0-9]/g, '').toUpperCase();
            if (v.length > 3) {
                v = v.slice(0, 3) + '-' + v.slice(3, 7);
            }
            e.target.value = v;
        });

        // Waiting room
        els.btnCancelJoin.addEventListener('click', () => {
            _isIntentionalDisconnect = true;
            if (userId) {
                apiCall('/api/rooms/leave', { user_id: userId }).catch(() => {});
            }
            if (ws) { ws.close(); ws = null; }
            currentRoom = null;
            userId = null;
            showScreen('home');
        });

        // Player
        els.btnDisconnect.addEventListener('click', disconnect);
        // Audio keeps playing on this device; only the view changes.
        els.btnBackDashboard.addEventListener('click', () => showScreen('hostDashboard'));

        // Headphone delay (per device, remembered)
        renderHeadphoneDelay();
        if (els.headphoneDelay) {
            els.headphoneDelay.addEventListener('input', (e) => setHeadphoneDelay(e.target.value));
        }
        document.querySelectorAll('[data-headphone-delay]').forEach((b) => {
            b.addEventListener('click', () => setHeadphoneDelay(b.dataset.headphoneDelay));
        });

        // Volume
        els.volumeSlider.addEventListener('input', (e) => {
            updateVolume(parseInt(e.target.value));
            isMuted = false;
        });
        els.btnMute.addEventListener('click', toggleMute);

        // Keyboard shortcuts
        document.addEventListener('keydown', (e) => {
            if (e.key === 'm' && !e.ctrlKey && !e.metaKey) {
                if (screens.player.classList.contains('active')) {
                    toggleMute();
                }
            }
        });
    }

    // ==================== Init ====================
    async function init() {
        baseUrl = getBaseUrl();
        autoDetectServer();
        initEventListeners();

        try {
            const info = await fetch(`${baseUrl}/api/client-info`).then((r) => r.json());
            shareBase = info.share_url;
            $('#app-version').textContent = `v${info.version}`;
            // Hosting plays files from, and captures the sound of, the computer
            // running the server, so only that computer may do it.
            els.btnHost.hidden = !info.can_host;
            $('#host-hint').hidden = info.can_host;
        } catch (e) {
            console.warn('[OmniStream] Could not load server info:', e);
        }

        // Check URL params — QR code scanning lands here with ?room=CODE
        const params = new URLSearchParams(window.location.search);
        const roomParam = params.get('room');
        const inviteParam = params.get('invite');

        if (roomParam) {
            // Auto-fill room code and go to join screen
            showScreen('join');
            if (els.roomCode) {
                // Format the code properly (e.g. MOVABCD -> MOV-ABCD)
                let code = roomParam.toUpperCase().replace(/[^A-Z0-9]/g, '');
                if (code.length > 3 && !code.includes('-')) {
                    code = code.slice(0, 3) + '-' + code.slice(3, 7);
                }
                els.roomCode.value = code;
            }
            if (inviteParam) {
                // Store invite token for use in joinRoom()
                window._pendingInviteToken = inviteParam;
            }
        } else if (!await resumeHosting()) {
            showScreen('home');
        }

        // Re-acquire wake lock when user returns to tab
        document.addEventListener('visibilitychange', () => {
            if (document.visibilityState === 'visible' && ws && ws.readyState === WebSocket.OPEN) {
                acquireWakeLock();
            }
        });

        console.log('[OmniStream] Web client ready');
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', init);
    } else {
        init();
    }

})();
