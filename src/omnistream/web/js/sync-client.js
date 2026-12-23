/**
 * OmniStream — Clock Synchronization Client (Phase 2)
 *
 * Implements the client side of the NTP-like clock sync protocol.
 * Calculates the offset between client and server clocks so that all
 * clients can agree on "what time is it on the server?" — enabling
 * synchronized audio playback across multiple listeners.
 *
 * Protocol (over the audio WebSocket):
 *   1. Client sends:  {type: "clock_sync_req", t0: <Date.now()>}
 *   2. Server responds: {type: "clock_sync_res", t0, t1, t2}
 *   3. Client receives at t3 = Date.now() and calculates:
 *      RTT    = (t3 - t0) - (t2 - t1)      ← pure network round-trip
 *      offset = ((t1 - t0) + (t2 - t3)) / 2 ← clock delta (server - client)
 *      → server_time ≈ Date.now() + offset
 *
 * Improvements in Phase 2:
 *   - Exponential moving average (α=0.15) smooths offset updates so packet
 *     arrival jitter doesn't cause audible discontinuities.
 *   - Median filter over low-RTT samples gives the initial offset estimate.
 *   - Hard resync fires when |currentDrift| > maxDriftMs, resetting the buffer.
 *   - Quality rating: Synced / Good / Fair / Poor / Unsynced.
 *   - rtt_spike flag from server triggers an extra sync round immediately.
 */

class SyncClient {
    constructor() {
        /** @type {WebSocket|null} */
        this.ws = null;

        // ── Clock offset state ────────────────────────────────────────────
        // server_time ≈ Date.now() + this.offset
        this.offset = 0;

        // Smoothed offset (EMA). This is what we expose to consumers.
        // Prevents jarring jumps when individual samples are noisy.
        this._smoothedOffset = null;   // null until first sample
        this._emaAlpha = 0.15;         // Smoothing factor: 0=never changes, 1=no smoothing

        // Raw sample history for median filter
        /** @type {{ offset: number, rtt: number, ts: number }[]} */
        this.samples = [];
        this.maxSamples = 20;

        // ── RTT tracking ──────────────────────────────────────────────────
        this.rtt = 0;
        this.minRtt = Infinity;

        // ── Drift tracking ────────────────────────────────────────────────
        // Drift = difference between our estimated playback position and
        // the server's reported playback position (from heartbeats).
        this._lastKnownServerPosition = 0;   // From most recent heartbeat
        this._lastHeartbeatLocalTime = 0;    // Date.now() when heartbeat arrived

        // ── Sync quality ──────────────────────────────────────────────────
        // 'unsynced' | 'poor' | 'fair' | 'good' | 'synced'
        this.quality = 'unsynced';
        this.syncCount = 0;
        this.isSynced = false;

        // ── Config (overridden from server's "connected" message) ─────────
        this.syncIntervalMs   = 2000;
        this.heartbeatIntervalMs = 200;
        this.maxDriftMs       = 500;

        // ── Timers ────────────────────────────────────────────────────────
        this._syncTimer = null;

        // ── Heartbeat state ───────────────────────────────────────────────
        this.lastHeartbeat = null;
        this.playbackPositionMs = 0;
        this.isServerPlaying = false;

        // ── Callbacks ─────────────────────────────────────────────────────

        /**
         * Called every time offset is updated.
         * @type {((isSynced: boolean, offset: number, rtt: number, quality: string) => void)|null}
         */
        this.onSyncUpdate = null;

        /**
         * Called when a sync_heartbeat arrives.
         * @type {((heartbeat: object) => void)|null}
         */
        this.onHeartbeat = null;

        /**
         * Called when drift exceeds maxDriftMs. Consumers should flush
         * the jitter buffer and resynchronize playback position.
         * @type {((driftMs: number, serverPositionMs: number) => void)|null}
         */
        this.onHardResync = null;
    }

    // ── Public API ────────────────────────────────────────────────────────────

    /**
     * Attach to a WebSocket and begin clock synchronization.
     * @param {WebSocket} ws
     * @param {object} [syncConfig] - Config from server's "connected" message
     */
    start(ws, syncConfig = {}) {
        this.ws = ws;

        if (syncConfig.heartbeat_interval_ms) {
            this.heartbeatIntervalMs = syncConfig.heartbeat_interval_ms;
        }
        if (syncConfig.clock_sync_interval_s) {
            this.syncIntervalMs = syncConfig.clock_sync_interval_s * 1000;
        }
        if (syncConfig.max_drift_ms) {
            this.maxDriftMs = syncConfig.max_drift_ms;
        }

        // Fire an immediate sync to get an offset estimate fast
        this._sendSyncRequest();

        // Then sync periodically
        this._syncTimer = setInterval(() => this._sendSyncRequest(), this.syncIntervalMs);

        console.log('[SyncClient] Started — interval=%dms, maxDrift=%dms',
            this.syncIntervalMs, this.maxDriftMs);
    }

    /**
     * Stop syncing. Call this on WebSocket close.
     */
    stop() {
        if (this._syncTimer) {
            clearInterval(this._syncTimer);
            this._syncTimer = null;
        }
        this.ws = null;
        this.isSynced = false;
        this.quality = 'unsynced';
        console.log('[SyncClient] Stopped');
    }

    /**
     * Handle a JSON message from the server.
     * @param {object} msg - Parsed JSON message
     * @returns {boolean} true if handled
     */
    handleMessage(msg) {
        switch (msg.type) {
            case 'clock_sync_res':
                this._handleSyncResponse(msg);
                return true;
            case 'sync_heartbeat':
                this._handleHeartbeat(msg);
                return true;
            default:
                return false;
        }
    }

    /**
     * Current estimated server time in ms (Unix epoch, matches Date.now() scale).
     * @returns {number}
     */
    serverTimeNow() {
        return Date.now() + this.offset;
    }

    /**
     * Estimate the current server playback position in ms.
     * Extrapolates forward from the last heartbeat using elapsed time.
     * @returns {number}
     */
    estimatedPlaybackPosition() {
        if (!this.isServerPlaying || this._lastHeartbeatLocalTime === 0) {
            return this._lastKnownServerPosition;
        }
        const elapsed = Date.now() - this._lastHeartbeatLocalTime;
        return this._lastKnownServerPosition + elapsed;
    }

    /**
     * Sync quality summary for the UI.
     * @returns {{ quality: string, offset: number, rtt: number, syncCount: number }}
     */
    getStats() {
        return {
            isSynced:    this.isSynced,
            quality:     this.quality,
            offset:      Math.round(this.offset * 10) / 10,
            rtt:         Math.round(this.rtt * 10) / 10,
            minRtt:      this.minRtt === Infinity ? 0 : Math.round(this.minRtt * 10) / 10,
            syncCount:   this.syncCount,
            sampleCount: this.samples.length,
            playbackPositionMs:  this.playbackPositionMs,
            isServerPlaying:     this.isServerPlaying,
        };
    }

    // ── Internal ──────────────────────────────────────────────────────────────

    _sendSyncRequest() {
        if (!this.ws || this.ws.readyState !== WebSocket.OPEN) return;
        const t0 = Date.now();
        this.ws.send(JSON.stringify({ type: 'clock_sync_req', t0 }));
    }

    _handleSyncResponse(msg) {
        const t3 = Date.now();   // Client receive time
        const { t0, t1, t2 } = msg;

        // NTP formulae
        const rtt    = (t3 - t0) - (t2 - t1);   // Pure network RTT, no server overhead
        const offset = ((t1 - t0) + (t2 - t3)) / 2;

        // Reject obviously bad samples (negative RTT = clock skew or dropped packets)
        if (rtt < 0) return;

        this.rtt = rtt;
        if (rtt < this.minRtt) this.minRtt = rtt;

        this.samples.push({ offset, rtt, ts: t3 });
        if (this.samples.length > this.maxSamples) {
            this.samples.shift();
        }

        // Compute a robust base offset using the median of low-RTT samples
        const medianOff = this._medianOffset();

        // Apply exponential moving average to avoid jarring jumps
        if (this._smoothedOffset === null) {
            // First sample — accept immediately
            this._smoothedOffset = medianOff;
        } else {
            this._smoothedOffset =
                this._emaAlpha * medianOff +
                (1 - this._emaAlpha) * this._smoothedOffset;
        }
        this.offset = this._smoothedOffset;

        this.syncCount++;
        this.isSynced = this.syncCount >= 3;
        this.quality  = this._classifyQuality();

        // If server detected an RTT spike, fire an extra sync sooner
        if (msg.rtt_spike) {
            console.warn('[SyncClient] Server RTT spike — scheduling immediate resync');
            setTimeout(() => this._sendSyncRequest(), 100);
        }

        if (this.onSyncUpdate) {
            this.onSyncUpdate(this.isSynced, this.offset, this.rtt, this.quality);
        }

        if (this.syncCount <= 5 || this.syncCount % 20 === 0) {
            console.log('[SyncClient] #%d offset=%+.1fms rtt=%.1fms quality=%s',
                this.syncCount, this.offset, this.rtt, this.quality);
        }
    }

    _handleHeartbeat(msg) {
        this.lastHeartbeat = msg;
        this.playbackPositionMs  = msg.playback_position_ms || 0;
        this.isServerPlaying     = msg.is_playing || false;

        const serverTimeNow = msg.server_time;

        // Update estimated playback anchor
        this._lastKnownServerPosition = this.playbackPositionMs;
        this._lastHeartbeatLocalTime  = Date.now();

        // ── Hard resync check ─────────────────────────────────────────────
        // If we know the server's clock, compare our estimated playback
        // position to the server's actual position.
        if (this.isSynced && this.isServerPlaying && serverTimeNow) {
            // Our estimate of the server's current time
            const ourServerTime = this.serverTimeNow();
            const clockDriftMs  = Math.abs(ourServerTime - serverTimeNow);

            if (clockDriftMs > this.maxDriftMs) {
                console.warn(
                    '[SyncClient] Hard resync triggered — clock drift %.1fms > maxDrift %dms',
                    clockDriftMs, this.maxDriftMs
                );
                // Reset smoothed offset so it re-learns quickly
                this._smoothedOffset = null;
                this.syncCount = 0;
                this.isSynced = false;
                this.quality = 'poor';
                // Fire three rapid syncs to relearn offset fast
                for (let i = 0; i < 3; i++) {
                    setTimeout(() => this._sendSyncRequest(), i * 150);
                }
                if (this.onHardResync) {
                    this.onHardResync(clockDriftMs, this.playbackPositionMs);
                }
            }
        }

        if (this.onHeartbeat) {
            this.onHeartbeat(msg);
        }
    }

    /**
     * Median offset from samples, weighted towards low-RTT measurements.
     * Low-RTT samples are most accurate (less time in transit = less clock drift).
     */
    _medianOffset() {
        if (this.samples.length === 0) return 0;

        // Use samples with RTT within 2× of minimum (if we have enough good ones)
        const threshold = this.minRtt * 2.5;
        const good = this.samples.filter(s => s.rtt <= threshold && s.rtt > 0);
        const src  = good.length >= 3 ? good : this.samples;

        const sorted = src.map(s => s.offset).sort((a, b) => a - b);
        const mid = Math.floor(sorted.length / 2);
        return sorted.length % 2 === 0
            ? (sorted[mid - 1] + sorted[mid]) / 2
            : sorted[mid];
    }

    /**
     * Classify sync quality based on current RTT and offset stability.
     * @returns {'synced'|'good'|'fair'|'poor'|'unsynced'}
     */
    _classifyQuality() {
        if (this.syncCount < 3)       return 'unsynced';

        const absOffset = Math.abs(this.offset);
        const rtt       = this.rtt;

        if (rtt < 10  && absOffset < 20)  return 'synced';   // ≤10ms RTT, ≤20ms offset
        if (rtt < 30  && absOffset < 50)  return 'good';     // ≤30ms RTT, ≤50ms offset
        if (rtt < 80  && absOffset < 120) return 'fair';     // ≤80ms RTT, ≤120ms offset
        return 'poor';
    }
}

// Export globally
window.SyncClient = SyncClient;
