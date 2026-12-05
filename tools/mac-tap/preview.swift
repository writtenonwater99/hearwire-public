// hearwire-tap: Preview requests from the Mac app, and the sample clips.
//
//   sound-preview/background.wav   the fixed background (written by the Mac app; every Preview uses it)
//   sound-preview/voice.wav        the fixed voice sample (the hub's preview clip of her voice)
//   tap-preview.json               {"version":1, "id":"<uuid>", "created":<unix s>}: play once
//
// A request plays once per id, and only if it was made in the last 5 s (a restarted tap never replays an
// old one). Removing the file, or writing another id, stops it. Real speech wins: a request made while she
// speaks is refused, and a Preview stops the moment speaker.py's flag goes on. It also refuses when
// config output_device sends her to another device than the one the tap plays on (the voice would come
// from the wrong place). The state goes into the heartbeat's "preview" so the app can show it.

import AudioToolbox
import Foundation

let PREVIEW_REQUEST = "tap-preview.json"
let PREVIEW_DIR = "sound-preview"
let PREVIEW_FRESH_S = 5.0
let PREVIEW_MAX_S = 20.0

struct PreviewRequest: Equatable {
    let id: String
    let created: Double
}

func readPreviewRequest(dir: String) -> PreviewRequest? {
    guard let j = readObject(dir + "/" + PREVIEW_REQUEST, limit: 4096),
          (j["version"] as? NSNumber)?.intValue == 1,
          let id = j["id"] as? String, (1...64).contains(id.utf8.count),
          id.utf8.allSatisfy({ ($0 >= 48 && $0 <= 57) || ($0 >= 65 && $0 <= 90) || ($0 >= 97 && $0 <= 122) || $0 == 45 }),
          let created = (j["created"] as? NSNumber)?.doubleValue, created.isFinite else { return nil }
    return PreviewRequest(id: id, created: created)
}

struct ClipError: Error, CustomStringConvertible { let description: String }

/// Decode a WAV (any rate, mono or stereo, int or float) to float channels at `sr` with Core Audio's
/// converter. Refuses symlinks, non-regular files and anything over PREVIEW_MAX_S.
func readClip(_ path: String, sr: Double) throws -> [[Float]] {
    var st = stat()
    guard lstat(path, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG, st.st_size <= 16_000_000 else {
        throw ClipError(description: "\((path as NSString).lastPathComponent) missing")
    }
    var file: ExtAudioFileRef? = nil
    guard ExtAudioFileOpenURL(URL(fileURLWithPath: path) as CFURL, &file) == noErr, let f = file else {
        throw ClipError(description: "\((path as NSString).lastPathComponent) unreadable")
    }
    defer { ExtAudioFileDispose(f) }
    var inFmt = AudioStreamBasicDescription()
    var size = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
    guard ExtAudioFileGetProperty(f, kExtAudioFileProperty_FileDataFormat, &size, &inFmt) == noErr,
          (1...2).contains(inFmt.mChannelsPerFrame), inFmt.mSampleRate >= 8000 else {
        throw ClipError(description: "\((path as NSString).lastPathComponent) format")
    }
    var frames64: Int64 = 0
    size = 8
    ExtAudioFileGetProperty(f, kExtAudioFileProperty_FileLengthFrames, &size, &frames64)
    guard Double(frames64) / inFmt.mSampleRate <= PREVIEW_MAX_S else {
        throw ClipError(description: "\((path as NSString).lastPathComponent) too long")
    }
    let ch = Int(inFmt.mChannelsPerFrame)
    var out = AudioStreamBasicDescription(
        mSampleRate: sr, mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
        mBytesPerPacket: UInt32(4 * ch), mFramesPerPacket: 1, mBytesPerFrame: UInt32(4 * ch),
        mChannelsPerFrame: UInt32(ch), mBitsPerChannel: 32, mReserved: 0)
    guard ExtAudioFileSetProperty(f, kExtAudioFileProperty_ClientDataFormat,
                                  UInt32(MemoryLayout<AudioStreamBasicDescription>.size), &out) == noErr else {
        throw ClipError(description: "\((path as NSString).lastPathComponent) conversion")
    }
    let maxFrames = Int(PREVIEW_MAX_S * sr) + 4096
    var inter = [Float]()
    inter.reserveCapacity(min(maxFrames, Int(Double(frames64) * sr / inFmt.mSampleRate) + 1024) * ch)
    let chunk = 4096
    var buf = [Float](repeating: 0, count: chunk * ch)
    while inter.count / ch < maxFrames {
        var n = UInt32(chunk)
        let st = buf.withUnsafeMutableBytes { raw -> OSStatus in
            var list = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(
                mNumberChannels: UInt32(ch), mDataByteSize: UInt32(raw.count), mData: raw.baseAddress))
            return ExtAudioFileRead(f, &n, &list)
        }
        guard st == noErr else { throw ClipError(description: "\((path as NSString).lastPathComponent) read \(st)") }
        if n == 0 { break }
        inter.append(contentsOf: buf.prefix(Int(n) * ch))
    }
    let frames = inter.count / ch
    return (0..<ch).map { c in (0..<frames).map { inter[$0 * ch + c].isFinite ? inter[$0 * ch + c] : 0 } }
}

func loadPreviewClip(dir: String, id: String, sr: Double) throws -> PreviewClip {
    let bg = try readClip(dir + "/" + PREVIEW_DIR + "/background.wav", sr: sr)
    let vc = try readClip(dir + "/" + PREVIEW_DIR + "/voice.wav", sr: sr)
    let voice = vc.count == 1 ? vc[0] : zip(vc[0], vc[1]).map { 0.5 * ($0 + $1) }
    return PreviewClip(id: id, bgL: bg[0], bgR: bg.count > 1 ? bg[1] : bg[0], voice: voice, sr: sr)
}

/// The control loop's Preview state machine (pure apart from the injected loader, so it is tested).
final class PreviewController {
    let slot: PreviewSlot
    private(set) var state: [String: Any] = [:]
    private var seen: String? = nil
    private var active: PreviewClip? = nil
    private var activeEngine = 0
    private let load: (String, Double) throws -> PreviewClip

    init(slot: PreviewSlot, load: @escaping (String, Double) throws -> PreviewClip) {
        self.slot = slot
        self.load = load
    }

    var playing: Bool { active != nil }

    /// Whether `step` would act on this request (an id it has not taken yet).
    func isNew(_ r: PreviewRequest) -> Bool { r.id != seen }

    private func finish(_ status: String, _ detail: String? = nil) {
        if let c = active { state = ["id": c.id, "state": status] }
        if let d = detail { state["detail"] = d }
        slot.set(nil)
        active = nil
    }

    /// `engine` identifies the running aggregate (0 = none); a different value means it was rebuilt.
    func step(request: PreviewRequest?, now: Double, engine: Int, sr: Double,
              realSpeech: Bool = false, voiceElsewhere: Bool = false) -> String? {
        var note: String? = nil
        if let c = active {
            if realSpeech {
                finish("stopped", "speech"); note = "preview \(c.id.prefix(8)): yielded to speech"
            } else if c.finished {
                finish("done"); note = "preview \(c.id.prefix(8)): done"
            } else if engine != activeEngine {
                finish("interrupted", engine == 0 ? "tap_not_live" : "output_changed")
                note = "preview \(c.id.prefix(8)): interrupted (\(engine == 0 ? "tap down" : "output changed"))"
            } else if request?.id != c.id {
                finish("stopped"); note = "preview \(c.id.prefix(8)): stopped"
            }
        }
        guard let r = request, r.id != seen else { return note }
        seen = r.id
        if active != nil { finish("stopped") }
        if now - r.created > PREVIEW_FRESH_S || r.created - now > 1 {
            state = ["id": r.id, "state": "failed", "detail": "stale"]
            return "preview \(r.id.prefix(8)): ignored (stale request)"
        }
        guard engine != 0, sr > 0 else {
            state = ["id": r.id, "state": "failed", "detail": "tap_not_live"]
            return "preview \(r.id.prefix(8)): tap not live"
        }
        if realSpeech {
            state = ["id": r.id, "state": "failed", "detail": "speech"]
            return "preview \(r.id.prefix(8)): refused, she is speaking"
        }
        if voiceElsewhere {
            state = ["id": r.id, "state": "failed", "detail": "voice_device"]
            return "preview \(r.id.prefix(8)): refused, output_device is not the tap's output"
        }
        do {
            let c = try load(r.id, sr)
            active = c
            activeEngine = engine
            slot.set(c)
            state = ["id": r.id, "state": "playing"]
            return "preview \(r.id.prefix(8)): playing (\(String(format: "%.1f", Double(c.total) / sr)) s)"
        } catch {
            state = ["id": r.id, "state": "failed", "detail": "sample_unreadable"]
            return "preview \(r.id.prefix(8)): \(error)"
        }
    }
}

/// Whether a new Preview request would play her voice on another device than the tap's output. Answering
/// walks every Core Audio device, so like speaker discovery it runs on a single-flight background probe
/// with a budget, only for a request id the controller has not taken yet; the control loop never waits
/// on it. A lookup that times out (or a worker still wedged on an earlier one) counts as "not elsewhere",
/// as speaker.py falls back to the default output when output_device matches nothing.
final class VoiceDeviceCheck {
    struct Key: Equatable {
        let id: String
        let device: String
        let out: UInt32
    }
    enum Answer: Equatable { case wait, decided(Bool) }

    private let probe: BackgroundProbe<Bool>
    private let budget: UInt64
    private let lookup: (String, UInt32) -> Bool
    private var asked: Key?
    private var answer: (key: Key, elsewhere: Bool)?

    init(budget: UInt64 = 750_000_000, clock: @escaping () -> UInt64 = monotonicNow,
         lookup: @escaping (String, UInt32) -> Bool) {
        probe = BackgroundProbe("voice-device", clock: clock)
        self.budget = budget
        self.lookup = lookup
    }

    /// Control loop only. Returns the answer for `key` (or `.wait`) and a line to log, if any.
    func check(_ key: Key, now: UInt64) -> (Answer, String?) {
        var note: String? = nil
        switch probe.poll(now: now, budget: budget) {
        case .ready(let value):
            if let a = asked { answer = (a, value) }
            asked = nil
        case .expired:
            if let a = asked {
                answer = (a, false)
                note = "preview \(a.id.prefix(8)): output device lookup timed out; assuming the tap's output"
            }
            asked = nil
        case .pending: break
        }
        if let a = answer, a.key == key { return (.decided(a.elsewhere), note) }
        if asked != nil { return (.wait, note) }
        if probe.start(now: now, { [lookup] in lookup(key.device, key.out) }) {
            asked = key
            return (.wait, note)
        }
        return (.decided(false), note ?? "preview \(key.id.prefix(8)): output device lookup still busy; assuming the tap's output")
    }
}
