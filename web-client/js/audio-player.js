/**
 * OmniStream — Web Audio API Player
 * 
 * Receives raw PCM audio over WebSocket (as binary AudioPacket frames),
 * decodes the packet header, and feeds the audio to Web Audio API for playback.
 * 
 * Phase 2: Uses JitterBuffer for packet reordering and adaptive buffering.
 * Packets flow: WebSocket → parse header → decode PCM → JitterBuffer → ScriptProcessor → speakers
 */

class OmniAudioPlayer {
    constructor() {
        // Audio context (created on user interaction due to browser autoplay policy)
        /** @type {AudioContext|null} */
        this.audioContext = null;
        /** @type {GainNode|null} */
        this.gainNode = null;

        // Packet header size (must match server's HEADER_SIZE)
        this.HEADER_SIZE = 16;

        // Audio config (set by server on connect)
        this.sampleRate = 48000;
        this.channels = 2;
        this.bitDepth = 16;
        this.frameDurationMs = 20;

        // Jitter buffer (Phase 2) — replaces raw queue
        // Create a default buffer immediately so packets arriving before
        // configure() aren't silently dropped (critical on mobile where
        // the WebSocket handshake + configure() has a race with first packets).
        /** @type {JitterBuffer} */
        this.jitterBuffer = new JitterBuffer({
            targetMs: 60,
            maxMs: 300,
            minMs: 20,
            frameDurationMs: 20,
        });

        // AudioWorklet node (preferred) or ScriptProcessor (fallback)
        /** @type {AudioWorkletNode|null} */
        this._workletNode = null;
        /** @type {ScriptProcessorNode|null} */
        this._scriptNode = null;
        this._useWorklet = false;  // Set to true if worklet loaded successfully

        // Residual buffer for ScriptProcessor fallback
        this._residualLeft = null;
        this._residualRight = null;
        this._residualOffset = 0;

        // Stats
        this.packetsReceived = 0;
        this.packetsDropped = 0;
        this.lastPacketTime = 0;
        this._workletUnderruns = 0;
        this._workletBuffered = 0;
        this._workletDropped = 0;
        this._workletBuffering = true;

        // Visualizer
        /** @type {AnalyserNode|null} */
        this.analyser = null;
        this._animFrameId = null;

        // State
        this.isPlaying = false;

        // Synchronized start — set by schedulePlayAt()
        this._playAtLocalMs = null;   // performance.now() timestamp to start output
        this._playScheduled = false;  // true while waiting for the scheduled time
        // Frames held in main thread during gate (NOT pushed to worklet until release)
        // Max 10 frames = 200ms pre-buffer to have audio ready exactly at play_at
        this._preBuffer = [];         // [{left, right}]
        this._preBufferMax = 10;      // ~200ms at 20ms/frame
    }

    /**
     * Initialize the Web Audio context. Must be called from a user gesture.
     */
    async init() {
        if (this.audioContext) return;

        this.audioContext = new (window.AudioContext || window.webkitAudioContext)({
            sampleRate: this.sampleRate,
        });

        // Try to register AudioWorklet processor (requires HTTPS or localhost)
        if (this.audioContext.audioWorklet) {
            try {
                await this.audioContext.audioWorklet.addModule('js/audio-worklet-processor.js?v=0.3.3');
                this._useWorklet = true;
                console.log('[AudioPlayer] AudioWorklet loaded successfully');
            } catch (e) {
                console.warn('[AudioPlayer] AudioWorklet unavailable (needs HTTPS/localhost), falling back to ScriptProcessor:', e.message);
                this._useWorklet = false;
            }
        } else {
            this._useWorklet = false;
            console.warn('[AudioPlayer] AudioWorklet not supported, using ScriptProcessor fallback');
        }

        // Create gain node for volume control
        this.gainNode = this.audioContext.createGain();
        this.gainNode.gain.value = 0.8;

        // Create analyser for visualization
        this.analyser = this.audioContext.createAnalyser();
        this.analyser.fftSize = 256;
        this.analyser.smoothingTimeConstant = 0.8;

        // Connect: gain → analyser → destination
        this.gainNode.connect(this.analyser);
        this.analyser.connect(this.audioContext.destination);

        // Resume if suspended (autoplay policy)
        if (this.audioContext.state === 'suspended') {
            await this.audioContext.resume();
        }

        console.log('[AudioPlayer] Initialized:', this.audioContext.sampleRate, 'Hz',
            this._useWorklet ? '(AudioWorklet)' : '(ScriptProcessor fallback)');
    }

    /**
     * Attempt to resume a suspended AudioContext.
     * On mobile (iOS/Android), the context can get suspended even after init().
     * Safe to call at any time — only acts if state is 'suspended'.
     */
    async resumeIfSuspended() {
        if (this.audioContext && this.audioContext.state === 'suspended') {
            try {
                await this.audioContext.resume();
                console.log('[AudioPlayer] AudioContext resumed from suspended state');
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

        // Initialize jitter buffer with audio frame parameters
        this.jitterBuffer = new JitterBuffer({
            targetMs: 60,   // 60ms target (was 100ms) — lower latency
            maxMs: 300,
            minMs: 20,
            frameDurationMs: this.frameDurationMs,
        });

        console.log('[AudioPlayer] Configured:', {
            sampleRate: this.sampleRate,
            channels: this.channels,
            frameDurationMs: this.frameDurationMs,
            jitterTarget: '60ms',
        });
    }

    /**
     * Process a binary WebSocket message containing an AudioPacket.
     * @param {ArrayBuffer} data - Raw packet bytes (header + compressed/raw PCM payload)
     */
    processPacket(data) {
        if (data.byteLength <= this.HEADER_SIZE) return;

        const view = new DataView(data);

        // Parse header (matching server's packet.py format)
        const vtByte    = view.getUint8(0);
        const channelId = view.getUint8(1);
        const seqId     = view.getUint16(2, false);  // big-endian
        // Read timestamp (bytes 4-11, uint64 big-endian) as two uint32s
        const tsHigh    = view.getUint32(4, false);
        const tsLow     = view.getUint32(8, false);
        const timestampUs = tsHigh * 0x100000000 + tsLow;
        const payloadLen  = view.getUint16(12, false);
        const flags       = view.getUint8(14);

        const payloadStart = this.HEADER_SIZE;
        const payloadEnd   = payloadStart + payloadLen;

        if (payloadEnd > data.byteLength) {
            this.packetsDropped++;
            return;
        }

        this.packetsReceived++;
        this.lastPacketTime = performance.now();

        // Ensure AudioContext is running (mobile browsers suspend it aggressively)
        if (this.audioContext && this.audioContext.state === 'suspended') {
            this.resumeIfSuspended(); // fire-and-forget; next packet will benefit
        }

        // Slice out the payload bytes
        const payload = data.slice(payloadStart, payloadEnd);

        // FLAG 0x08 = COMPRESSED — payload is zlib-compressed PCM (server's zlib.compress level=1)
        // Browser's DecompressionStream('deflate') matches Python's zlib format (RFC 1950).
        const FLAG_COMPRESSED = 0x08;
        if (flags & FLAG_COMPRESSED) {
            // Async path: decompress then decode. Fire-and-forget is fine here because
            // packets arrive 20ms apart and decompression takes <1ms per frame.
            this._decompressAndRoute(payload, seqId, timestampUs);
        } else {
            // Direct path: raw PCM payload
            this._decodePcmAndRoute(payload, seqId, timestampUs);
        }
    }

    /**
     * Decompress a zlib-compressed payload then decode as PCM.
     * Uses the browser's native DecompressionStream API (no library needed).
     * @param {ArrayBuffer} compressedBuffer
     * @param {number} seqId
     * @param {number} timestampUs
     */
    async _decompressAndRoute(compressedBuffer, seqId, timestampUs) {
        // Check if DecompressionStream is available (missing on older Safari/iOS)
        if (typeof DecompressionStream === 'undefined') {
            // Fallback: try to decode as raw PCM — server may have sent uncompressed
            // despite the flag, or the flag is wrong. Either way, don't crash.
            console.warn('[AudioPlayer] DecompressionStream unavailable — treating as raw PCM');
            this._decodePcmAndRoute(compressedBuffer, seqId, timestampUs);
            return;
        }
        try {
            const pcmBuffer = await this._decompress(compressedBuffer);
            this._decodePcmAndRoute(pcmBuffer, seqId, timestampUs);
        } catch (e) {
            console.error('[AudioPlayer] Decompression failed:', e);
            this.packetsDropped++;
        }
    }

    /**
     * Decompress zlib (deflate) bytes using the browser's DecompressionStream.
     * Python's zlib.compress() produces RFC 1950 (zlib header + deflate body),
     * which the browser calls 'deflate'.
     * @param {ArrayBuffer} compressed
     * @returns {Promise<ArrayBuffer>} Raw PCM bytes
     */
    async _decompress(compressed) {
        const ds     = new DecompressionStream('deflate');
        const writer = ds.writable.getWriter();
        const reader = ds.readable.getReader();

        writer.write(new Uint8Array(compressed));
        writer.close();

        const chunks = [];
        while (true) {
            const { done, value } = await reader.read();
            if (done) break;
            chunks.push(value);
        }

        const totalLen = chunks.reduce((sum, c) => sum + c.byteLength, 0);
        const result   = new Uint8Array(totalLen);
        let offset = 0;
        for (const chunk of chunks) {
            result.set(chunk, offset);
            offset += chunk.byteLength;
        }
        return result.buffer;
    }

    /**
     * Decode a raw s16le PCM ArrayBuffer into Float32 left/right channels
     * and route to the playback engine (gate-aware).
     * @param {ArrayBuffer} pcmBuffer - Raw s16le PCM bytes
     * @param {number} seqId
     * @param {number} timestampUs
     */
    _decodePcmAndRoute(pcmBuffer, seqId, timestampUs) {
        const pcmData         = new Int16Array(pcmBuffer);
        const samplesPerChannel = pcmData.length / this.channels;
        const left  = new Float32Array(samplesPerChannel);
        const right = new Float32Array(samplesPerChannel);

        for (let i = 0; i < samplesPerChannel; i++) {
            left[i]  = pcmData[i * this.channels]     / 32768.0;
            right[i] = this.channels > 1
                ? pcmData[i * this.channels + 1] / 32768.0
                : left[i];  // Mono: duplicate to right channel
        }

        const now   = performance.now();
        const gated = this._playScheduled && this._playAtLocalMs !== null && now < this._playAtLocalMs;

        if (gated) {
            // GATE IS ACTIVE: hold frames in main-thread pre-buffer only.
            if (this._preBuffer.length < this._preBufferMax) {
                this._preBuffer.push({ left, right });
            } else {
                // Pre-buffer full — drop oldest, keep freshest ~200ms
                this._preBuffer.shift();
                this._preBuffer.push({ left, right });
            }
            return;
        }

        // Gate is open (or not set) — route frame to playback engine
        this._routeFrame(left, right, seqId, timestampUs);
    }

    /**
     * Route a single decoded frame to the active playback engine.
     */
    _routeFrame(left, right, seqId, timestampUs) {
        if (this._useWorklet) {
            if (!this._workletNode) this._startWorkletPlayback();
            if (this._workletNode) {
                // Transfer rather than clone the PCM buffers. This keeps bursty
                // WebSocket delivery from adding main-thread GC pressure.
                this._workletNode.port.postMessage(
                    { type: 'frame', left, right },
                    [left.buffer, right.buffer],
                );
                if (!this.isPlaying) this.isPlaying = true;
            }
        } else {
            // Push frame into jitter buffer
            this.jitterBuffer.push(seqId || 0, timestampUs || 0, left, right);

            // Start the ScriptProcessor playback engine once the buffer has
            // enough data. On mobile, the AudioContext may be suspended — that's
            // OK; onaudioprocess won't fire until the context resumes, but the
            // node must be connected and ready BEFORE the user taps "unlock".
            if (!this._scriptNode && !this.jitterBuffer.isBuffering) {
                this._startPlayback();
            }
        }
    }

    /**
     * Release the sync gate: flush pre-buffered frames to worklet, resume normal flow.
     */
    _releaseGate() {
        this._playScheduled = false;
        this._playAtLocalMs = null;

        // Flush pre-buffer to worklet in order
        if (this._preBuffer.length > 0) {
            console.log(`[AudioPlayer] Flushing ${this._preBuffer.length} pre-buffered frames to worklet`);
            if (this._useWorklet) {
                if (!this._workletNode) this._startWorkletPlayback();
                for (const { left, right } of this._preBuffer) {
                    if (this._workletNode) {
                        this._workletNode.port.postMessage(
                            { type: 'frame', left, right },
                            [left.buffer, right.buffer],
                        );
                    }
                }
            } else {
                // ScriptProcessor path
                for (const { left, right } of this._preBuffer) {
                    if (this.jitterBuffer) this.jitterBuffer.push(0, 0, left, right);
                }
            }
            this._preBuffer = [];
        }

        if (!this.isPlaying) {
            this._startPlayback();
        }
    }

    /**
     * Schedule synchronized playback start.
     * @param {number} localMs - performance.now() timestamp to begin audio output
     */
    schedulePlayAt(localMs) {
        // Reset any previous schedule
        this._preBuffer = [];
        this._playAtLocalMs = localMs;
        this._playScheduled = true;
        const delay = localMs - performance.now();
        console.log(`[AudioPlayer] Playback scheduled in ${delay.toFixed(0)}ms`);

        // Release gate at exactly play_at time
        const timeoutMs = Math.max(0, delay);
        setTimeout(() => {
            if (this._playScheduled) {
                this._releaseGate();
            }
        }, timeoutMs);
    }

    /**
     * Start continuous audio playback.
     * Uses AudioWorkletNode if available (preferred), falls back to ScriptProcessorNode.
     */
    _startPlayback() {
        if (!this.audioContext) return;

        // Don't check this.isPlaying here — on mobile, handleConnected() may
        // set isPlaying=true but the ScriptProcessor hasn't been created yet.
        // We need to let the engine start even if the flag says "playing".
        if (this._useWorklet) {
            if (!this._workletNode) this._startWorkletPlayback();
        } else {
            if (!this._scriptNode) this._startScriptProcessorPlayback();
        }
    }

    /**
     * Start playback using AudioWorkletNode (preferred, glitch-free).
     */
    _startWorkletPlayback() {
        try {
            this._workletBuffered = 0;
            this._workletUnderruns = 0;
            this._workletDropped = 0;
            this._workletBuffering = true;
            this._workletNode = new AudioWorkletNode(this.audioContext, 'omnistream-processor', {
                outputChannelCount: [2],
                processorOptions: {
                    // ~80ms to start/recover, with a 200ms hard latency ceiling.
                    targetFrames: Math.ceil(80 / this.frameDurationMs),
                    maxFrames: Math.ceil(200 / this.frameDurationMs),
                },
            });

            // Listen for stats from the worklet thread
            this._workletNode.port.onmessage = (event) => {
                if (event.data.type === 'stats') {
                    this._workletBuffered = event.data.buffered;
                    this._workletUnderruns = event.data.underruns;
                    this._workletDropped = event.data.droppedFrames;
                    this._workletBuffering = event.data.isBuffering;
                }
            };

            this._workletNode.connect(this.gainNode);
            this.isPlaying = true;
            console.log('[AudioPlayer] Playback started (AudioWorklet mode)');
        } catch (e) {
            console.error('[AudioPlayer] WorkletNode creation failed, falling back:', e);
            this._useWorklet = false;
            this._startScriptProcessorPlayback();
        }
    }

    /**
     * Start playback using ScriptProcessorNode (deprecated fallback).
     */
    _startScriptProcessorPlayback() {
        // ScriptProcessorNode bufferSize must be a power of 2
        const scriptBufferSize = 1024;

        this._scriptNode = this.audioContext.createScriptProcessor(
            scriptBufferSize, 0, this.channels
        );

        this._scriptNode.onaudioprocess = (event) => {
            const outputL = event.outputBuffer.getChannelData(0);
            const outputR = event.outputBuffer.getChannelData(1);

            let samplesWritten = 0;

            // First, consume any residual data from a previous partial frame
            if (this._residualLeft && this._residualOffset < this._residualLeft.length) {
                const available = this._residualLeft.length - this._residualOffset;
                const needed = scriptBufferSize;
                const toCopy = Math.min(available, needed);

                outputL.set(this._residualLeft.subarray(this._residualOffset, this._residualOffset + toCopy), 0);
                outputR.set(this._residualRight.subarray(this._residualOffset, this._residualOffset + toCopy), 0);
                samplesWritten = toCopy;
                this._residualOffset += toCopy;

                if (this._residualOffset >= this._residualLeft.length) {
                    this._residualLeft = null;
                    this._residualRight = null;
                    this._residualOffset = 0;
                }
            }

            // Pull frames from jitter buffer
            while (samplesWritten < scriptBufferSize && this.jitterBuffer) {
                const frame = this.jitterBuffer.pull();
                if (!frame) break;

                const available = frame.left.length;
                const needed = scriptBufferSize - samplesWritten;
                const toCopy = Math.min(available, needed);

                outputL.set(frame.left.subarray(0, toCopy), samplesWritten);
                outputR.set(frame.right.subarray(0, toCopy), samplesWritten);
                samplesWritten += toCopy;

                // Save residual if frame wasn't fully consumed
                if (toCopy < available) {
                    this._residualLeft = frame.left;
                    this._residualRight = frame.right;
                    this._residualOffset = toCopy;
                }
            }

            // Fill remaining with silence if buffer underrun
            if (samplesWritten < scriptBufferSize) {
                outputL.fill(0, samplesWritten);
                outputR.fill(0, samplesWritten);
            }
        };

        this._scriptNode.connect(this.gainNode);
        this.isPlaying = true;
        console.log('[AudioPlayer] Playback started (ScriptProcessor fallback mode)');
    }

    /**
     * Stop playback and clear buffers.
     */
    stop() {
        // Stop worklet node if active
        if (this._workletNode) {
            this._workletNode.port.postMessage({ type: 'reset' });
            this._workletNode.disconnect();
            this._workletNode = null;
        }
        // Stop script processor fallback
        if (this._scriptNode) {
            this._scriptNode.disconnect();
            this._scriptNode = null;
        }
        if (this.jitterBuffer) {
            this.jitterBuffer.reset();
        }
        this._residualLeft = null;
        this._residualRight = null;
        this._residualOffset = 0;
        this.isPlaying = false;
        this._playScheduled = false;
        this._playAtLocalMs = null;

        if (this._animFrameId) {
            cancelAnimationFrame(this._animFrameId);
            this._animFrameId = null;
        }
        console.log('[AudioPlayer] Stopped');
    }

    /**
     * Set playback volume.
     * @param {number} value - 0.0 to 1.0
     */
    setVolume(value) {
        if (this.gainNode) {
            this.gainNode.gain.setTargetAtTime(
                Math.max(0, Math.min(1, value)),
                this.audioContext.currentTime,
                0.02 // Smooth transition
            );
        }
    }

    /**
     * Get current stats.
     */
    getStats() {
        const jbStats = this.jitterBuffer ? this.jitterBuffer.getStats() : {};
        return {
            packets: this.packetsReceived,
            dropped: this._useWorklet
                ? this._workletDropped + this.packetsDropped
                : (jbStats.packetsDropped || this.packetsDropped),
            bufferSize: this._useWorklet ? this._workletBuffered : (jbStats.bufferedFrames || 0),
            bufferMs: this._useWorklet
                ? (this._workletBuffered * this.frameDurationMs)
                : (jbStats.bufferedMs || 0),
            targetMs: jbStats.targetMs || 0,
            jitterMs: jbStats.jitterMs || 0,
            outOfOrder: jbStats.outOfOrder || 0,
            isBuffering: this._useWorklet ? this._workletBuffering : (jbStats.isBuffering || false),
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

        const accentPrimary = '#8b5cf6';
        const accentSecondary = '#06b6d4';

        const draw = () => {
            this._animFrameId = requestAnimationFrame(draw);

            // Resize canvas to container
            const rect = canvas.parentElement.getBoundingClientRect();
            canvas.width = rect.width * window.devicePixelRatio;
            canvas.height = rect.height * window.devicePixelRatio;
            ctx.scale(window.devicePixelRatio, window.devicePixelRatio);

            const width = rect.width;
            const height = rect.height;

            this.analyser.getByteFrequencyData(dataArray);

            ctx.clearRect(0, 0, width, height);

            // Draw frequency bars with gradient
            const barCount = Math.min(bufferLength, 64);
            const barWidth = width / barCount;
            const barGap = 2;

            for (let i = 0; i < barCount; i++) {
                const value = dataArray[i] / 255;
                const barHeight = value * height * 0.85;

                const x = i * barWidth;
                const y = height - barHeight;

                // Gradient from accent-primary to accent-secondary
                const gradient = ctx.createLinearGradient(x, height, x, y);
                const t = i / barCount;
                gradient.addColorStop(0, `rgba(139, 92, 246, ${0.3 + value * 0.5})`);
                gradient.addColorStop(1, `rgba(6, 182, 212, ${0.2 + value * 0.6})`);

                ctx.fillStyle = gradient;
                ctx.beginPath();
                ctx.roundRect(x + barGap / 2, y, barWidth - barGap, barHeight, 3);
                ctx.fill();
            }

            ctx.setTransform(1, 0, 0, 1, 0, 0);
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
