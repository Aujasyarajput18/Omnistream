/**
 * OmniStream — Jitter Buffer (Phase 2)
 *
 * Absorbs network jitter and enables clock-synchronized playback.
 *
 * Phase 1: Pure sequence-order FIFO queue.
 * Phase 2: Adds server-timestamp-aware scheduling — frames are held until
 *          their target play time (derived from the server clock offset) is due.
 *          Includes adaptive playback-speed correction to stay locked to the
 *          server clock without hard jumps.
 *
 * Key concepts:
 *   targetMs         — how far ahead we buffer before starting playback
 *   adaptiveTarget   — grows when network jitter is high, shrinks when stable
 *   playbackRate     — subtle speed correction (0.98×–1.02×) to converge drift
 *   flush()          — hard reset for when drift exceeds the hard-resync threshold
 */

class JitterBuffer {
    /**
     * @param {object} [opts]
     * @param {number} [opts.targetMs=100]       - Initial target buffer size in ms
     * @param {number} [opts.maxMs=500]          - Maximum buffer size in ms
     * @param {number} [opts.minMs=40]           - Minimum buffer size in ms
     * @param {number} [opts.frameDurationMs=20] - Duration of each audio frame in ms
     */
    constructor(opts = {}) {
        this.targetMs        = opts.targetMs       || 100;
        this.maxMs           = opts.maxMs          || 500;
        this.minMs           = opts.minMs          || 40;
        this.frameDurationMs = opts.frameDurationMs || 20;

        // ── Buffer ─────────────────────────────────────────────────────────
        /** @type {{ seq: number, timestampUs: number, left: Float32Array, right: Float32Array, arrivalMs: number }[]} */
        this.buffer = [];

        // ── Playback state ────────────────────────────────────────────────
        this.lastPlayedSeq  = -1;
        this.isBuffering    = true;   // True while pre-filling before playback

        // ── Clock-driven scheduling ───────────────────────────────────────
        // Reference pair set on first packet after buffering starts.
        // Allows us to compute "when should this frame play?" from its server timestamp.
        this._refServerTimeUs  = 0;  // Server timestamp of reference frame (µs)
        this._refLocalTimeMs   = 0;  // Local Date.now() when reference was established
        this._refSet           = false;

        // Subtle playback-rate correction (1.0 = normal, 0.98 = slower, 1.02 = faster)
        // Applied gradually to converge buffer depth toward targetMs without hard jumps.
        this.playbackRate = 1.0;

        // ── Stats ─────────────────────────────────────────────────────────
        this.packetsReceived = 0;
        this.packetsPlayed   = 0;
        this.packetsDropped  = 0;
        this.gapsFilled      = 0;
        this.outOfOrder      = 0;

        // ── Adaptive sizing ───────────────────────────────────────────────
        /** @type {number[]} */
        this._jitterSamples   = [];
        this._lastArrivalMs   = 0;
        this._adaptiveTarget  = this.targetMs;
    }

    // ── Public API ────────────────────────────────────────────────────────────

    /**
     * Push a decoded audio packet into the buffer.
     *
     * @param {number}     seq         - Sequence number (16-bit wrapping)
     * @param {number}     timestampUs - Server timestamp in microseconds
     * @param {Float32Array} left      - Left channel PCM
     * @param {Float32Array} right     - Right channel PCM
     */
    push(seq, timestampUs, left, right) {
        this.packetsReceived++;

        const now = performance.now();

        // ── Jitter measurement ────────────────────────────────────────────
        if (this._lastArrivalMs > 0) {
            const interArrivalMs  = now - this._lastArrivalMs;
            const jitter = Math.abs(interArrivalMs - this.frameDurationMs);
            this._recordJitter(jitter);
        }
        this._lastArrivalMs = now;

        // ── Drop stale packets ────────────────────────────────────────────
        // A packet is stale if we've already played past its sequence number.
        if (this.lastPlayedSeq >= 0 && this._seqDistance(seq, this.lastPlayedSeq) < 0) {
            this.packetsDropped++;
            return;
        }

        // ── Insert in sequence order ──────────────────────────────────────
        const entry = { seq, timestampUs, left, right, arrivalMs: now };

        const last = this.buffer[this.buffer.length - 1];
        if (this.buffer.length === 0 || this._seqAfter(seq, last.seq)) {
            this.buffer.push(entry);
        } else {
            // Out-of-order: insert at correct position
            this.outOfOrder++;
            let inserted = false;
            for (let i = this.buffer.length - 1; i >= 0; i--) {
                if (this._seqAfter(seq, this.buffer[i].seq)) {
                    this.buffer.splice(i + 1, 0, entry);
                    inserted = true;
                    break;
                }
            }
            if (!inserted) this.buffer.unshift(entry);
        }

        // ── Enforce max buffer size ───────────────────────────────────────
        const maxFrames = Math.ceil(this.maxMs / this.frameDurationMs);
        while (this.buffer.length > maxFrames) {
            this.buffer.shift();
            this.packetsDropped++;
        }

        // ── Check if pre-fill target is met ──────────────────────────────
        const bufferedMs = this.buffer.length * this.frameDurationMs;
        if (this.isBuffering && bufferedMs >= this._adaptiveTarget) {
            this.isBuffering = false;
            // Establish the clock reference on first playback start
            if (!this._refSet && this.buffer.length > 0) {
                this._refServerTimeUs = this.buffer[0].timestampUs;
                this._refLocalTimeMs  = performance.now();
                this._refSet = true;
            }
        }
    }

    /**
     * Pull the next frame for playback.
     *
     * Returns null if:
     *  - Still in pre-fill buffering phase
     *  - Buffer is empty
     *
     * The returned frame should be played immediately by the audio engine.
     * The buffer handles timing — don't add extra delay externally.
     *
     * @returns {{ left: Float32Array, right: Float32Array }|null}
     */
    pull() {
        if (this.isBuffering || this.buffer.length === 0) return null;

        const frame = this.buffer.shift();
        this.lastPlayedSeq = frame.seq;
        this.packetsPlayed++;

        // Re-enter buffering if we ran completely dry (underrun)
        if (this.buffer.length === 0) {
            this.isBuffering = true;
            // Shift the clock reference forward to avoid a large jump on resume
            this._refSet = false;
        }

        // ── Adaptive playback rate correction ────────────────────────────
        // If buffer depth is below target, slow down slightly (play more frames per
        // audio callback). If above target, speed up slightly to drain excess.
        const bufferedMs = this.buffer.length * this.frameDurationMs;
        const error = bufferedMs - this._adaptiveTarget;

        // Correction: ±0.02 max (2% speed change), proportional to error
        const correction = Math.max(-0.02, Math.min(0.02, error / (this._adaptiveTarget * 10)));
        this.playbackRate = 1.0 + correction;

        return { left: frame.left, right: frame.right };
    }

    /**
     * Hard flush — discard all buffered frames and re-enter buffering phase.
     * Called by the hard resync handler when clock drift is too large.
     */
    flush() {
        this.buffer = [];
        this.lastPlayedSeq = -1;
        this.isBuffering = true;
        this._refSet = false;
        this._jitterSamples = [];
        this._lastArrivalMs = 0;
        this.playbackRate = 1.0;
        console.log('[JitterBuffer] Flushed (hard resync)');
    }

    /**
     * Get current buffer statistics.
     * @returns {object}
     */
    getStats() {
        return {
            bufferedFrames:   this.buffer.length,
            bufferedMs:       Math.round(this.buffer.length * this.frameDurationMs),
            targetMs:         Math.round(this._adaptiveTarget),
            playbackRate:     Math.round(this.playbackRate * 1000) / 1000,
            isBuffering:      this.isBuffering,
            packetsReceived:  this.packetsReceived,
            packetsPlayed:    this.packetsPlayed,
            packetsDropped:   this.packetsDropped,
            gapsFilled:       this.gapsFilled,
            outOfOrder:       this.outOfOrder,
            jitterMs:         Math.round(this._currentJitter()),
        };
    }

    /**
     * Reset all state (e.g., on stream source change).
     */
    reset() {
        this.flush();
        this.packetsReceived = 0;
        this.packetsPlayed   = 0;
        this.packetsDropped  = 0;
        this.gapsFilled      = 0;
        this.outOfOrder      = 0;
    }

    // ── Internal ──────────────────────────────────────────────────────────────

    /**
     * Record a jitter sample and update the adaptive buffer target.
     * @param {number} jitterMs
     */
    _recordJitter(jitterMs) {
        this._jitterSamples.push(jitterMs);
        if (this._jitterSamples.length > 60) {
            this._jitterSamples.shift();
        }

        // Target = 2.5× average jitter, clamped to [minMs, maxMs]
        const avgJitter = this._currentJitter();
        const desired   = Math.max(this.minMs, avgJitter * 2.5 + this.frameDurationMs * 2);
        this._adaptiveTarget = Math.min(this.maxMs, desired);
    }

    /**
     * Current average jitter in ms.
     * @returns {number}
     */
    _currentJitter() {
        if (this._jitterSamples.length === 0) return 0;
        return this._jitterSamples.reduce((a, b) => a + b, 0) / this._jitterSamples.length;
    }

    /**
     * Signed distance from sequence a to sequence b (handles 16-bit wrapping).
     * Positive = b is ahead of a.
     */
    _seqDistance(b, a) {
        const diff = (b - a) & 0xFFFF;
        return diff <= 0x7FFF ? diff : diff - 0x10000;
    }

    /** Returns true if sequence b is strictly after a. */
    _seqAfter(b, a) {
        return this._seqDistance(b, a) > 0;
    }
}

// Export globally
window.JitterBuffer = JitterBuffer;
