// omnistream-capture: write the Mac's system audio to stdout as raw PCM.
//
// Uses ScreenCaptureKit (macOS 13+), so it needs no virtual audio device
// (BlackHole), no Multi-Output Device, and the Mac's volume keys keep working.
// Output: signed 16-bit little-endian, interleaved stereo, 48 kHz, written as
// soon as each buffer arrives (~10 ms) for the lowest latency.
//
// Usage:  omnistream-capture            stream audio until stdout closes
//         omnistream-capture --check    exit 0 if capture is allowed
// Exit codes: 0 ok, 2 Screen & System Audio Recording permission missing,
//             3 no display / other setup error, 4 stream stopped with an error.
//
// Built on demand by omnistream/utils/native_capture.py with:
//   xcrun swiftc -O -swift-version 5 capture_mac.swift -o omnistream-capture

import AVFoundation
import CoreMedia
import Foundation
import ScreenCaptureKit

signal(SIGPIPE, SIG_IGN)

func fail(_ code: Int32, _ message: String) -> Never {
    FileHandle.standardError.write((message + "\n").data(using: .utf8)!)
    exit(code)
}

/// Converts whatever ScreenCaptureKit delivers to s16le stereo 48 kHz.
final class PCMWriter {
    let outFormat = AVAudioFormat(
        commonFormat: .pcmFormatInt16, sampleRate: 48_000, channels: 2, interleaved: true)!
    private var converter: AVAudioConverter?
    private var inFormat: AVAudioFormat?

    func write(_ sampleBuffer: CMSampleBuffer) {
        guard sampleBuffer.isValid, sampleBuffer.numSamples > 0,
              let desc = sampleBuffer.formatDescription,
              var asbd = desc.audioStreamBasicDescription,
              let format = AVAudioFormat(streamDescription: &asbd) else { return }

        if inFormat == nil || inFormat! != format {
            inFormat = format
            converter = AVAudioConverter(from: format, to: outFormat)
        }
        guard let converter = converter else { return }

        let frames = AVAudioFrameCount(sampleBuffer.numSamples)
        guard let input = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: frames) else { return }
        input.frameLength = frames
        let status = CMSampleBufferCopyPCMDataIntoAudioBufferList(
            sampleBuffer, at: 0, frameCount: Int32(frames), into: input.mutableAudioBufferList)
        guard status == noErr else { return }

        let ratio = outFormat.sampleRate / format.sampleRate
        let capacity = AVAudioFrameCount(Double(frames) * ratio) + 64
        guard let output = AVAudioPCMBuffer(pcmFormat: outFormat, frameCapacity: capacity) else { return }
        var fed = false
        var error: NSError?
        converter.convert(to: output, error: &error) { _, inputStatus in
            if fed {
                inputStatus.pointee = .noDataNow  // keep resampler state between buffers
                return nil
            }
            fed = true
            inputStatus.pointee = .haveData
            return input
        }
        if error != nil || output.frameLength == 0 { return }

        let buffer = output.audioBufferList.pointee.mBuffers
        guard let data = buffer.mData else { return }
        var remaining = Int(output.frameLength) * 4
        var pointer = data
        while remaining > 0 {
            let n = Darwin.write(STDOUT_FILENO, pointer, remaining)
            if n <= 0 { exit(0) }  // reader went away: server stopped capture
            remaining -= n
            pointer += n
        }
    }
}

final class Capture: NSObject, SCStreamOutput, SCStreamDelegate {
    let writer = PCMWriter()
    let audioQueue = DispatchQueue(label: "omnistream.audio", qos: .userInteractive)
    let videoQueue = DispatchQueue(label: "omnistream.video", qos: .background)
    var stream: SCStream?

    func start() async {
        let content: SCShareableContent
        do {
            content = try await SCShareableContent.excludingDesktopWindows(
                false, onScreenWindowsOnly: true)
        } catch {
            fail(2, "permission: \(error.localizedDescription)")
        }
        if CommandLine.arguments.contains("--check") { exit(0) }
        guard let display = content.displays.first else { fail(3, "no display found") }

        let filter = SCContentFilter(display: display, excludingApplications: [], exceptingWindows: [])
        let config = SCStreamConfiguration()
        config.capturesAudio = true
        config.sampleRate = 48_000
        config.channelCount = 2
        config.excludesCurrentProcessAudio = true
        // Video can't be turned off, so ask for as little as possible.
        config.width = 2
        config.height = 2
        config.minimumFrameInterval = CMTime(value: 1, timescale: 1)
        config.queueDepth = 3

        let stream = SCStream(filter: filter, configuration: config, delegate: self)
        do {
            try stream.addStreamOutput(self, type: .audio, sampleHandlerQueue: audioQueue)
            try stream.addStreamOutput(self, type: .screen, sampleHandlerQueue: videoQueue)
            try await stream.startCapture()
        } catch {
            fail(2, "start: \(error.localizedDescription)")
        }
        self.stream = stream
        FileHandle.standardError.write("capturing\n".data(using: .utf8)!)
    }

    func stream(_ stream: SCStream, didOutputSampleBuffer sampleBuffer: CMSampleBuffer,
                of type: SCStreamOutputType) {
        if type == .audio { writer.write(sampleBuffer) }
    }

    func stream(_ stream: SCStream, didStopWithError error: Error) {
        fail(4, "stopped: \(error.localizedDescription)")
    }
}

let capture = Capture()
Task { await capture.start() }
dispatchMain()
