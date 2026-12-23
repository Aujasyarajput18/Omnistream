/**
 * OmniStream — playout engine
 *
 * Every audio frame from the server carries a server timestamp `ts`. The whole
 * room follows one rule: a frame stamped `ts` is heard at server time
 * `ts + roomDelay`. Because every phone aims at the same moment, they play in
 * sync no matter how their network or audio hardware differs.
 *
 * Each render block, the engine compares the timestamp of the audio it is about
 * to play with the timestamp that *should* be audible right now:
 *
 *   - Nothing playing yet (start of a stream, after a network stall): start
 *     exactly on time, by waiting or by skipping the first bit.
 *   - Small error (< 20 ms): play slightly faster or slower (at most 0.5 %,
 *     inaudible) until the error is gone. This also cancels the slow drift
 *     between each phone's sound-card clock and the server.
 *   - Large error (a network stall, a settings change): jump straight there
 *     by inserting silence or skipping audio.
 *
 * This file is used in two ways:
 *   - as an AudioWorklet module (secure pages: localhost, HTTPS), where it
 *     registers the 'omnistream-processor' node;
 *   - as a normal <script> on plain-HTTP pages (phones on the LAN), where
 *     AudioWorklet is unavailable and a ScriptProcessorNode drives it.
 */

const HARD_CORRECT_MS = 20;   // beyond this, jump instead of nudging speed
const MIN_SPARE_MS = 40;      // two frames: enough to know that more is coming in time
const MAX_RATE_ADJUST = 0.005; // ±0.5 % playback speed for soft correction
const RATE_GAIN = 0.0004;      // speed change per ms of error (10 ms → 0.4 %)
const MAX_QUEUE_MS = 3000;     // never hold more than this much audio
const FADE_SAMPLES = 96;       // ~2 ms fade-in after a jump, avoids clicks

class PlayoutCore {
    /**
     * @param {number} streamRate - sample rate of the incoming PCM
     * @param {number} outputRate - sample rate of the AudioContext
     */
    constructor(streamRate, outputRate) {
        this.streamRate = streamRate;
        this.outputRate = outputRate;
        this.frames = [];        // [{ ts, left, right }]
        this.pos = 0;            // fractional read position in frames[0], in stream samples
        this.ctxToServerMs = null; // server time heard at context time t = t*1000 + this
        this.offsetMs = null;    // headphoneDelay - roomDelay
        this.fade = 0;

        this.errorMs = 0;        // smoothed sync error, for stats
        this.rate = 1;
        this.underruns = 0;
        this.jumps = 0;
        this._wasPlaying = false;
    }

    setTiming(ctxToServerMs, offsetMs) {
        this.ctxToServerMs = ctxToServerMs;
        this.offsetMs = offsetMs;
    }

    reset() {
        this.frames = [];
        this.pos = 0;
        this.errorMs = 0;
        this.rate = 1;
        this._wasPlaying = false;
    }

    push(ts, left, right) {
        const frames = this.frames;
        if (frames.length) {
            const last = frames[frames.length - 1];
            // A timestamp going backwards means a new stream with an older
            // clock anchor; anything queued from the old one is stale.
            if (ts < last.ts - 1000) this.reset();
        }
        frames.push({ ts, left, right });
        const frameMs = (left.length * 1000) / this.streamRate;
        while (frames.length > 1 && frames.length * frameMs > MAX_QUEUE_MS) {
            frames.shift();
            this.pos = 0;
        }
    }

    /** Timestamp (server ms) of the next sample to be played. */
    readTs() {
        return this.frames[0].ts + (this.pos * 1000) / this.streamRate;
    }

    bufferedMs() {
        if (!this.frames.length) return 0;
        const last = this.frames[this.frames.length - 1];
        const end = last.ts + (last.left.length * 1000) / this.streamRate;
        return Math.max(0, end - this.readTs());
    }

    /** Drop `count` stream samples from the front of the queue. */
    _skip(count) {
        this.pos += count;
        while (this.frames.length && this.pos >= this.frames[0].left.length) {
            this.pos -= this.frames[0].left.length;
            this.frames.shift();
        }
        if (!this.frames.length) this.pos = 0;
    }

    /**
     * Fill one block of output.
     * @param {Float32Array} outL
     * @param {Float32Array} outR
     * @param {number} ctxTimeSec - AudioContext time of the block's first sample
     */
    render(outL, outR, ctxTimeSec) {
        const n = outL.length;
        if (this.ctxToServerMs === null || this.offsetMs === null || !this.frames.length) {
            outL.fill(0);
            outR.fill(0);
            if (this._wasPlaying && !this.frames.length) {
                this.underruns++;
                this._wasPlaying = false;
            }
            return;
        }

        const heardMs = ctxTimeSec * 1000 + this.ctxToServerMs;
        const wantTs = heardMs + this.offsetMs;
        let err = this.readTs() - wantTs;   // > 0: audio is early, < 0: late
        let start = 0;

        // Small errors are fine while playing: they're nudged away. When starting,
        // start exactly on time, unless audio only just arrives in time. Skipping
        // some of that would sound choppy.
        const spareMs = this.bufferedMs() + err;   // left if we skip to the right moment
        const maxEarlyMs = this._wasPlaying ? HARD_CORRECT_MS : 0;
        const maxLateMs = this._wasPlaying || spareMs < MIN_SPARE_MS ? HARD_CORRECT_MS : 0;

        if (err > maxEarlyMs) {
            // Too early: stay silent until the right moment, then start exactly.
            const silent = Math.round((err * this.outputRate) / 1000);
            if (silent >= n) {
                outL.fill(0);
                outR.fill(0);
                this._wasPlaying = false;
                return;
            }
            outL.fill(0, 0, silent);
            outR.fill(0, 0, silent);
            start = silent;
            err = 0;
            this.fade = FADE_SAMPLES;
            this.jumps++;
        } else if (err < -maxLateMs) {
            // Too late: skip ahead to what should be playing now.
            this._skip(Math.round((-err * this.streamRate) / 1000));
            this.fade = FADE_SAMPLES;
            this.jumps++;
            if (!this.frames.length) {
                outL.fill(0);
                outR.fill(0);
                return;
            }
            err = this.readTs() - wantTs;
        }

        this.errorMs += (err - this.errorMs) * 0.05;
        const adjust = Math.max(-MAX_RATE_ADJUST, Math.min(MAX_RATE_ADJUST, -err * RATE_GAIN));
        this.rate = 1 + adjust;
        const step = (this.streamRate / this.outputRate) * this.rate;

        const frames = this.frames;
        for (let i = start; i < n; i++) {
            if (!frames.length) {
                outL.fill(0, i);
                outR.fill(0, i);
                this.underruns++;
                this._wasPlaying = false;
                return;
            }
            const f = frames[0];
            const len = f.left.length;
            const i0 = this.pos | 0;
            const frac = this.pos - i0;
            const aL = f.left[i0];
            const aR = f.right[i0];
            let bL = aL;
            let bR = aR;
            if (i0 + 1 < len) {
                bL = f.left[i0 + 1];
                bR = f.right[i0 + 1];
            } else if (frames.length > 1) {
                bL = frames[1].left[0];
                bR = frames[1].right[0];
            }
            let gain = 1;
            if (this.fade > 0) {
                gain = 1 - this.fade / FADE_SAMPLES;
                this.fade--;
            }
            outL[i] = (aL + (bL - aL) * frac) * gain;
            outR[i] = (aR + (bR - aR) * frac) * gain;

            this.pos += step;
            while (frames.length && this.pos >= frames[0].left.length) {
                this.pos -= frames[0].left.length;
                frames.shift();
            }
        }
        this._wasPlaying = true;
    }

    stats() {
        return {
            bufferedMs: this.frames.length ? this.bufferedMs() : 0,
            errorMs: this.errorMs,
            rate: this.rate,
            underruns: this.underruns,
            jumps: this.jumps,
        };
    }
}

if (typeof registerProcessor === 'function') {
    // ── AudioWorklet thread ──────────────────────────────────────────────
    class OmniStreamProcessor extends AudioWorkletProcessor {
        constructor(options) {
            super();
            const opts = (options && options.processorOptions) || {};
            // `sampleRate` is the AudioWorkletGlobalScope's output rate.
            this.core = new PlayoutCore(opts.streamRate || sampleRate, sampleRate);
            this._statCounter = 0;
            this.port.onmessage = (event) => {
                const msg = event.data;
                if (msg.type === 'frame') this.core.push(msg.ts, msg.left, msg.right);
                else if (msg.type === 'timing') this.core.setTiming(msg.ctxToServerMs, msg.offsetMs);
                else if (msg.type === 'reset') this.core.reset();
            };
        }

        process(inputs, outputs) {
            const out = outputs[0];
            this.core.render(out[0], out[1] || out[0], currentTime);
            if (++this._statCounter >= 75) {   // ~200 ms
                this._statCounter = 0;
                this.port.postMessage({ type: 'stats', ...this.core.stats() });
            }
            return true;
        }
    }
    registerProcessor('omnistream-processor', OmniStreamProcessor);
} else if (typeof window !== 'undefined') {
    // ── Main thread (ScriptProcessor fallback) ───────────────────────────
    window.PlayoutCore = PlayoutCore;
}
