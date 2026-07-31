/**
 * OmniStream — AudioWorklet Processor
 *
 * Runs in the Audio Worklet thread (separate from the main JS thread),
 * pulling audio frames from a message-port-backed ring buffer.
 *
 * Key parameters:
 *   targetFrames      →  audio held before starting or recovering from a gap
 *   maxFrames         →  hard cap on queued audio to keep latency bounded
 */

class OmniStreamProcessor extends AudioWorkletProcessor {
    constructor(options) {
        super();

        const config = (options && options.processorOptions) || {};
        // Four 20ms frames gives the renderer a small, stable cushion without
        // adding the several hundred milliseconds of latency a large queue causes.
        this._targetFrames = Math.max(2, config.targetFrames || 4);
        this._maxFrames = Math.max(this._targetFrames + 2, config.maxFrames || 10);
        this._leftBuffers = [];
        this._rightBuffers = [];
        this._readOffset = 0;
        this._isBuffering = true;

        this._underruns = 0;
        this._droppedFrames = 0;
        this._framesDelivered = 0;
        this._statCounter = 0;

        this.port.onmessage = (event) => {
            const { type, left, right } = event.data;
            if (type === 'frame') {
                this._push(left, right);
            } else if (type === 'reset') {
                this._leftBuffers = [];
                this._rightBuffers = [];
                this._readOffset = 0;
                this._isBuffering = true;
                this._underruns = 0;
                this._droppedFrames = 0;
            }
        };
    }

    /**
     * Add a decoded audio frame to the ring buffer.
     * Drops queued frames when full while preserving a partially rendered frame.
     */
    _push(left, right) {
        this._leftBuffers.push(left);
        this._rightBuffers.push(right);

        // Keep only a short queue. Never discard the frame currently being
        // rendered: resetting its read offset creates an audible discontinuity.
        while (this._leftBuffers.length > this._maxFrames) {
            const dropIndex = this._readOffset > 0 ? 1 : 0;
            if (dropIndex >= this._leftBuffers.length) break;
            this._leftBuffers.splice(dropIndex, 1);
            this._rightBuffers.splice(dropIndex, 1);
            this._droppedFrames++;
        }
    }

    /**
     * AudioWorkletProcessor process() — called every 128 samples (~2.67ms at 48kHz).
     * Must return true to keep the processor alive.
     */
    process(inputs, outputs) {
        const outputL = outputs[0][0];
        const outputR = outputs[0][1];
        const needed = outputL.length;  // Always 128 samples

        // Starting only after a small prefill prevents the first late packet
        // from becoming a repeating crackle. The same rule is used after a real
        // underrun, so recovery is clean instead of alternating audio/silence.
        if (this._isBuffering) {
            outputL.fill(0);
            outputR.fill(0);
            if (this._leftBuffers.length >= this._targetFrames) {
                this._isBuffering = false;
            }
            this._sendStats();
            return true;
        }

        let written = 0;

        while (written < needed) {
            if (this._leftBuffers.length === 0) {
                // Buffer underrun — fill remaining with silence
                outputL.fill(0, written);
                outputR.fill(0, written);
                this._underruns++;
                this._isBuffering = true;
                break;
            }

            const frontL = this._leftBuffers[0];
            const frontR = this._rightBuffers[0];
            const available = frontL.length - this._readOffset;
            const toCopy = Math.min(available, needed - written);

            outputL.set(frontL.subarray(this._readOffset, this._readOffset + toCopy), written);
            outputR.set(frontR.subarray(this._readOffset, this._readOffset + toCopy), written);
            written += toCopy;
            this._readOffset += toCopy;

            if (this._readOffset >= frontL.length) {
                this._leftBuffers.shift();
                this._rightBuffers.shift();
                this._readOffset = 0;
                this._framesDelivered++;
            }
        }

        this._sendStats();
        return true;
    }

    _sendStats() {
        // Post stats every ~150 render quanta (~400ms at 48kHz). Keeping these
        // messages infrequent avoids unnecessary work on the main thread.
        this._statCounter++;
        if (this._statCounter >= 150) {
            this._statCounter = 0;
            this.port.postMessage({
                type: 'stats',
                buffered: this._leftBuffers.length,
                underruns: this._underruns,
                droppedFrames: this._droppedFrames,
                framesDelivered: this._framesDelivered,
                isBuffering: this._isBuffering,
            });
        }
    }
}

registerProcessor('omnistream-processor', OmniStreamProcessor);
