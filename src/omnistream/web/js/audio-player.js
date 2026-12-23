/**
 * OmniStream — Web Audio player
 *
 * Receives PCM frames over the WebSocket and hands them, with their server
 * timestamps, to the playout engine (js/playout-engine.js), which plays each
 * frame at exactly `timestamp + room delay` so every listener is in sync.
 *
 * This class owns the browser side of that: creating the AudioContext,
 * decoding packets, telling the engine how AudioContext time maps to server
 * time, applying the per-device headphone delay, and measuring how much delay
 * this device needs so the server can pick a room delay that works for all.
 */

const SCRIPT_BUFFER_SIZE = 1024;      // ScriptProcessor block (~21 ms)
const TRANSIT_WINDOW = 500;           // packets kept for jitter stats (~10 s)
const NEED_MARGIN_MS = 25;            // safety margin on top of measured need
const TIMING_READINGS = 15;           // clock readings to take the middle one of (~1.5 s)

class OmniAudioPlayer {
    constructor() {
        /** @type {AudioContext|null} */
        this.audioContext = null;
        /** @type {GainNode|null} */
        this.gainNode = null;

        this.HEADER_SIZE = 16;
        this.sampleRate = 48000;
        this.channels = 2;
        this.bitDepth = 16;
        this.frameDurationMs = 20;

        /** @type {AudioWorkletNode|null} */
        this._workletNode = null;
        /** @type {ScriptProcessorNode|null} */
        this._scriptNode = null;
        this._useWorklet = false;
        /** @type {PlayoutCore|null} main-thread engine for the ScriptProcessor path */
        this._core = null;
        this._engineStats = { bufferedMs: 0, errorMs: 0, rate: 1, underruns: 0, jumps: 0 };

        // Timing
        /** @type {() => ({offset: number, ready: boolean})} */
        this._clock = () => ({ offset: 0, ready: false });
        this._readings = [];              // the last measurements of the next value
        this._ctxToServerMs = null;
        this.roomDelayMs = null;          // from the server
        this.headphoneDelayMs = 0;        // set by the listener
        this._timingTimer = null;
        this._renderLeadMs = 0;           // how far ahead of "heard" we render
        this._transits = [];              // packet arrival - timestamp, ms

        // Stats
        this.packetsReceived = 0;
        this.packetsDropped = 0;
        this.lastPacketTime = 0;

        /** @type {AnalyserNode|null} */
        this.analyser = null;
        this._animFrameId = null;
        this.isPlaying = false;
    }

    /**
     * Initialize the Web Audio context. Must be called from a user gesture.
     */
    async init() {
        if (this.audioContext) return;

        // Tell iPhones this page plays music. Without it, silent mode mutes the page.
        if (navigator.audioSession) navigator.audioSession.type = 'playback';

        this.audioContext = new (window.AudioContext || window.webkitAudioContext)({
            sampleRate: this.sampleRate,
            latencyHint: 'interactive',
        });

        // AudioWorklet needs a secure page (localhost or HTTPS). Phones opening
        // http://<laptop-ip> get the ScriptProcessor path, which uses the same
        // engine on the main thread.
        if (this.audioContext.audioWorklet) {
            try {
                await this.audioContext.audioWorklet.addModule('js/playout-engine.js');
                this._useWorklet = true;
            } catch (e) {
                console.warn('[AudioPlayer] AudioWorklet unavailable, using ScriptProcessor:', e.message);
            }
        }

        this.gainNode = this.audioContext.createGain();
        this.gainNode.gain.value = 0.8;
        // Separate gain so muting for echo doesn't touch the volume slider.
        this.echoGain = this.audioContext.createGain();
        this.echoGain.connect(this.gainNode);
        this.analyser = this.audioContext.createAnalyser();
        this.analyser.fftSize = 256;
        this.analyser.smoothingTimeConstant = 0.8;
        this.gainNode.connect(this.analyser);
        this.analyser.connect(this.audioContext.destination);

        if (this.audioContext.state === 'suspended') {
            try { await this.audioContext.resume(); } catch (_) { /* needs a tap */ }
        }

        console.log('[AudioPlayer] Initialized:', this.audioContext.sampleRate, 'Hz',
            this._useWorklet ? '(AudioWorklet)' : '(ScriptProcessor)');
    }

    /**
     * Resume a suspended AudioContext (mobile browsers suspend it freely).
     */
    async resumeIfSuspended() {
        if (this.audioContext && this.audioContext.state === 'suspended') {
            try {
                await this.audioContext.resume();
            } catch (e) {
                console.warn('[AudioPlayer] Could not resume AudioContext:', e.message);
            }
        }
    }

    configure(config) {
        this.sampleRate = config.sample_rate || 48000;
        this.channels = config.channels || 2;
        this.bitDepth = config.bit_depth || 16;
        this.frameDurationMs = config.frame_duration_ms || 20;
        this.HEADER_SIZE = config.header_size || 16;
    }

    /**
     * Where to read the server clock from.
     * @param {() => ({offset: number, ready: boolean})} fn
     *   offset: server time minus Date.now(), in ms; ready: offset is measured
     */
    setClock(fn) {
        this._clock = fn;
    }

    /** Room-wide delay chosen by the server. */
    setRoomDelay(ms) {
        if (typeof ms === 'number' && isFinite(ms)) {
            this.roomDelayMs = ms;
            this._pushTiming();
        }
    }

    /** Extra delay of this device's headphones (e.g. Bluetooth), in ms. */
    setHeadphoneDelay(ms) {
        this.headphoneDelayMs = Math.max(0, Math.min(800, Number(ms) || 0));
        this._pushTiming();
    }

    /** Server time right now, or null before the clock is synced. */
    _serverNow() {
        const c = this._clock();
        return c.ready ? Date.now() + c.offset : null;
    }

    /**
     * Recompute how AudioContext time maps to the server time at which that
     * audio is heard, and send it to the engine. Runs ten times a second;
     * the mapping drifts slowly as the sound card's clock drifts.
     */
    _pushTiming() {
        const ctx = this.audioContext;
        if (!ctx) return;
        const c = this._clock();
        if (!c.ready) return;
        if (ctx.state !== 'running') {
            this._readings = [];   // its clock stands still
            return;
        }

        // performance.now() → server time
        const perfToServer = Date.now() + c.offset - performance.now();

        let ctxToServer;
        const ts = typeof ctx.getOutputTimestamp === 'function' ? ctx.getOutputTimestamp() : null;
        if (ts && ts.performanceTime > 0 && ts.contextTime > 0) {
            // contextTime is what's coming out of the speaker at performanceTime,
            // so this already includes the device's output latency.
            ctxToServer = ts.performanceTime - ts.contextTime * 1000 + perfToServer;
        } else {
            const outLatency = ((ctx.outputLatency || 0) + (ctx.baseLatency || 0)) * 1000;
            ctxToServer = performance.now() - ctx.currentTime * 1000 + outLatency + perfToServer;
        }

        // A single reading can be tens of ms off, so use the middle one of the
        // last few. A big jump is real, though: this device slept, or its
        // headphones changed.
        const previous = this._readings[this._readings.length - 1];
        if (Math.abs(ctxToServer - previous) > 100) this._readings = [];
        this._readings.push(ctxToServer);
        if (this._readings.length > TIMING_READINGS) this._readings.shift();
        if (this._readings.length < 3) return;
        const sorted = this._readings.slice().sort((a, b) => a - b);
        this._ctxToServerMs = sorted[Math.floor(sorted.length / 2)];

        // How far ahead of the speaker we render (worklet: about one block).
        if (this._useWorklet) {
            const heardNow = ctx.currentTime * 1000 + this._ctxToServerMs;
            this._renderLeadMs = Math.max(0, heardNow - (performance.now() + perfToServer)) + 3;
        }

        if (this.roomDelayMs === null) return;
        const offsetMs = this.headphoneDelayMs - this.roomDelayMs;
        if (this._workletNode) {
            this._workletNode.port.postMessage({
                type: 'timing', ctxToServerMs: this._ctxToServerMs, offsetMs,
            });
        }
        if (this._core) this._core.setTiming(this._ctxToServerMs, offsetMs);
    }

    /**
     * Delay this device needs so no audio arrives too late to play:
     * headphone delay + network transit (95th percentile over ~10 s) + render
     * lead. Reported to the server, which sets the room delay to the largest
     * need. Includes the parts so the server can show what the delay is made of.
     *
     * Before any audio arrives there's no transit to measure. The rest is known
     * by then, and reporting it lets the room settle before the first song.
     * @returns {{need_ms: number, transit_ms: number, lead_ms: number,
     *            headphone_ms: number, engine: string, gaps: number}|null}
     */
    getLatencyNeed() {
        if (this._ctxToServerMs === null || this._renderLeadMs === 0) return null;
        let transit = 0;
        if (this._transits.length >= 20) {
            const sorted = this._transits.slice().sort((a, b) => a - b);
            transit = Math.max(0, sorted[Math.floor(sorted.length * 0.95)]);
        }
        return {
            need_ms: Math.round(this.headphoneDelayMs + transit + this._renderLeadMs + NEED_MARGIN_MS),
            transit_ms: Math.round(transit),
            lead_ms: Math.round(this._renderLeadMs),
            headphone_ms: this.headphoneDelayMs,
            engine: this._useWorklet ? 'worklet' : 'script',
            gaps: this._engineStats.underruns || 0,
        };
    }

    /**
     * Process a binary WebSocket message containing an AudioPacket.
     * @param {ArrayBuffer} data
     */
    processPacket(data) {
        if (data.byteLength <= this.HEADER_SIZE) return;
        const view = new DataView(data);
        const tsHigh = view.getUint32(4, false);
        const tsLow = view.getUint32(8, false);
        const tsMs = (tsHigh * 0x100000000 + tsLow) / 1000;
        const payloadLen = view.getUint16(12, false);
        const flags = view.getUint8(14);
        const payloadEnd = this.HEADER_SIZE + payloadLen;
        if (payloadEnd > data.byteLength) {
            this.packetsDropped++;
            return;
        }

        this.packetsReceived++;
        this.lastPacketTime = performance.now();
        const serverNow = this._serverNow();
        if (serverNow !== null) {
            this._transits.push(serverNow - tsMs);
            if (this._transits.length > TRANSIT_WINDOW) this._transits.shift();
        }

        if (this.audioContext && this.audioContext.state === 'suspended') {
            this.resumeIfSuspended();
        }

        const payload = data.slice(this.HEADER_SIZE, payloadEnd);
        const FLAG_COMPRESSED = 0x08;
        if (flags & FLAG_COMPRESSED) {
            this._decompressAndRoute(payload, tsMs);
        } else {
            this._decodeAndRoute(payload, tsMs);
        }
    }

    async _decompressAndRoute(compressed, tsMs) {
        if (typeof DecompressionStream === 'undefined') {
            this._decodeAndRoute(compressed, tsMs);
            return;
        }
        try {
            const ds = new DecompressionStream('deflate');
            const stream = new Blob([compressed]).stream().pipeThrough(ds);
            const pcm = await new Response(stream).arrayBuffer();
            this._decodeAndRoute(pcm, tsMs);
        } catch (e) {
            console.error('[AudioPlayer] Decompression failed:', e);
            this.packetsDropped++;
        }
    }

    /** Decode s16le PCM into Float32 channels and queue it with its timestamp. */
    _decodeAndRoute(pcmBuffer, tsMs) {
        const pcm = new Int16Array(pcmBuffer);
        const count = pcm.length / this.channels;
        const left = new Float32Array(count);
        const right = new Float32Array(count);
        for (let i = 0; i < count; i++) {
            left[i] = pcm[i * this.channels] / 32768;
            right[i] = this.channels > 1 ? pcm[i * this.channels + 1] / 32768 : left[i];
        }

        this.startEngine();
        this.isPlaying = true;
        if (this._workletNode) {
            this._workletNode.port.postMessage(
                { type: 'frame', ts: tsMs, left, right },
                [left.buffer, right.buffer],
            );
        } else if (this._core) {
            this._core.push(tsMs, left, right);
        }
    }

    /**
     * A new stream is starting: drop whatever is left of the previous one.
     */
    newStream() {
        if (this._workletNode) this._workletNode.port.postMessage({ type: 'reset' });
        if (this._core) this._core.reset();
    }

    /** Kept for older callers; frames now carry their own play time. */
    schedulePlayAt() {
        this.newStream();
    }

    /**
     * Create the playback node if it doesn't exist yet. Call this as soon as
     * the page is connected: it stays silent until audio arrives, and measures
     * how much delay this device needs (see getLatencyNeed).
     */
    startEngine() {
        if (!this.audioContext || this._workletNode || this._scriptNode) return;
        if (this._useWorklet) {
            try {
                this._workletNode = new AudioWorkletNode(this.audioContext, 'omnistream-processor', {
                    numberOfInputs: 0,
                    outputChannelCount: [2],
                    processorOptions: { streamRate: this.sampleRate },
                });
                this._workletNode.port.onmessage = (event) => {
                    if (event.data.type === 'stats') this._engineStats = event.data;
                };
                this._workletNode.connect(this.echoGain);
            } catch (e) {
                console.error('[AudioPlayer] AudioWorkletNode failed, using ScriptProcessor:', e);
                this._workletNode = null;
                this._useWorklet = false;
            }
        }
        if (!this._workletNode) this._startScriptProcessor();

        this._pushTiming();
        clearInterval(this._timingTimer);
        this._timingTimer = setInterval(() => this._pushTiming(), 100);
    }

    _startScriptProcessor() {
        const ctx = this.audioContext;
        this._core = new PlayoutCore(this.sampleRate, ctx.sampleRate);
        this._scriptNode = ctx.createScriptProcessor(SCRIPT_BUFFER_SIZE, 0, 2);
        const blockMs = (SCRIPT_BUFFER_SIZE / ctx.sampleRate) * 1000;
        this._scriptNode.onaudioprocess = (event) => {
            const playbackTime = typeof event.playbackTime === 'number' && event.playbackTime > 0
                ? event.playbackTime
                : ctx.currentTime + SCRIPT_BUFFER_SIZE / ctx.sampleRate;
            const outL = event.outputBuffer.getChannelData(0);
            const outR = event.outputBuffer.getChannelData(1);
            this._core.render(outL, outR, playbackTime);

            // Measure how far ahead we're rendering (needed for the latency report).
            const serverNow = this._serverNow();
            if (serverNow !== null && this._ctxToServerMs !== null) {
                const lead = playbackTime * 1000 + this._ctxToServerMs - serverNow + blockMs;
                this._renderLeadMs += (Math.max(0, lead) - this._renderLeadMs) * 0.1;
            }
            this._engineStats = this._core.stats();
        };
        this._scriptNode.connect(this.echoGain);
    }

    stop() {
        if (this._workletNode) {
            this._workletNode.port.postMessage({ type: 'reset' });
            this._workletNode.disconnect();
            this._workletNode = null;
        }
        if (this._scriptNode) {
            this._scriptNode.onaudioprocess = null;   // one may already be queued
            this._scriptNode.disconnect();
            this._scriptNode = null;
        }
        this._core = null;
        clearInterval(this._timingTimer);
        this._timingTimer = null;
        this._transits = [];
        this.isPlaying = false;
        if (this._animFrameId) {
            cancelAnimationFrame(this._animFrameId);
            this._animFrameId = null;
        }
    }

    /** Silence this device's output (used on the host during system capture). */
    setEchoMute(muted) {
        if (this.echoGain) this.echoGain.gain.value = muted ? 0 : 1;
    }

    /**
     * @param {number} value - 0.0 to 1.0
     */
    setVolume(value) {
        if (this.gainNode) {
            this.gainNode.gain.setTargetAtTime(
                Math.max(0, Math.min(1, value)), this.audioContext.currentTime, 0.02,
            );
        }
    }

    getStats() {
        const e = this._engineStats;
        let jitterMs = 0;
        if (this._transits.length >= 20) {
            const s = this._transits.slice().sort((a, b) => a - b);
            jitterMs = Math.round(s[Math.floor(s.length * 0.95)] - s[Math.floor(s.length * 0.5)]);
        }
        return {
            packets: this.packetsReceived,
            dropped: this.packetsDropped,
            gaps: e.underruns || 0,
            jumps: e.jumps || 0,
            bufferMs: Math.round(e.bufferedMs || 0),
            syncErrorMs: e.errorMs || 0,
            jitterMs,
            roomDelayMs: this.roomDelayMs,
            isPlaying: this.isPlaying,
            mode: this._useWorklet ? 'worklet' : 'scriptprocessor',
        };
    }

    /**
     * Draw audio visualization on a canvas.
     * @param {HTMLCanvasElement} canvas
     */
    startVisualizer(canvas) {
        if (!this.analyser || !canvas) return;

        const ctx = canvas.getContext('2d');
        const bufferLength = this.analyser.frequencyBinCount;
        const dataArray = new Uint8Array(bufferLength);

        // Bar colour comes from the page's CSS so the visualizer matches the theme.
        const barRgb = getComputedStyle(document.documentElement)
            .getPropertyValue('--viz-rgb').trim() || '236, 233, 225';

        // Phones on plain HTTP play audio on the main thread (ScriptProcessor),
        // so drawing must stay cheap: ~30 fps there, and only resize the
        // canvas when its box actually changes (resizing reallocates it).
        const minFrameMs = this._useWorklet ? 0 : 33;
        let lastDraw = 0;
        let width = 0;
        let height = 0;

        const draw = (now) => {
            this._animFrameId = requestAnimationFrame(draw);
            if (now - lastDraw < minFrameMs) return;
            lastDraw = now;

            const rect = canvas.parentElement.getBoundingClientRect();
            const dpr = window.devicePixelRatio || 1;
            if (rect.width !== width || rect.height !== height) {
                width = rect.width;
                height = rect.height;
                canvas.width = Math.round(width * dpr);
                canvas.height = Math.round(height * dpr);
            }
            ctx.setTransform(dpr, 0, 0, dpr, 0, 0);

            this.analyser.getByteFrequencyData(dataArray);

            ctx.clearRect(0, 0, width, height);

            const barCount = Math.min(bufferLength, 48);
            const barWidth = width / barCount;
            const barGap = 3;

            for (let i = 0; i < barCount; i++) {
                const value = dataArray[i] / 255;
                const barHeight = value * height * 0.85;

                const x = i * barWidth;
                const y = height - barHeight;

                ctx.fillStyle = `rgba(${barRgb}, ${0.25 + value * 0.6})`;
                ctx.fillRect(x + barGap / 2, y, barWidth - barGap, barHeight);
            }
        };

        draw();
    }

    /**
     * Cleanup resources.
     */
    async destroy() {
        this.stop();
        if (this.audioContext) {
            await this.audioContext.close();
            this.audioContext = null;
        }
    }
}

// Export globally
window.OmniAudioPlayer = OmniAudioPlayer;
