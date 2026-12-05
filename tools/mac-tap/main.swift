// hearwire-tap -- the "underwater" background for macOS (Core Audio process taps, macOS 14.2+).
//
// The Mac counterpart of bgfx.py + the Windows Ducker: while ~/hearwire/speaking exists (speaker.py
// holds it while Bella's audio is out) every other app is low-passed, smeared with a small reverb and
// lowered; it eases back after she stops.
//
//   every app (except the speaker and us) --> global stereo process tap, muted-when-tapped
//        --> private aggregate device (tap + the current default output) --> IOProc: DSP --> output
//   Bella (speaker.py) --> default output directly, never tapped
//
//   hearwire-tap run       the LaunchAgent runs this
//   hearwire-tap off       save the owner's off choice and stop the running helper
//   hearwire-tap on        clear the off choice and start the configured effect
//   hearwire-tap status
//
// Safety: the tap mutes the original only while it is being read. Any error tears down the IOProc,
// aggregate and tap (the original is audible again) and exits non-zero; launchd restarts us. If the
// process is killed outright, coreaudiod drops its tap and aggregate with it.
//
// Config (config.json, then config.local.json): bgfx (true to run), bgfx_cutoff_hz, bgfx_q,
// bgfx_gain_db, bgfx_attack_ms, bgfx_release_ms, bgfx_diffuse, bgfx_room, duck_factor -- same keys
// and defaults as bgfx.py / speaker.py on Windows. The Mac app's sound settings (sound-mix.json, and
// sound-mix.draft.json while Settings is open) override three of them live: see sound.swift. Preview
// requests (tap-preview.json) are mixed in here: see preview.swift.
//
// Files: main.swift (Core Audio, run loop, commands), TapControl.swift + progress.c/.h (control-loop
// liveness: background discovery, watchdog, audio lease), sound.swift (config), dsp.swift (DSP, Preview
// mixer), preview.swift (Preview requests and clips). tests/run.sh runs the fixture tests on a Mac.

import AudioToolbox
import CoreAudio
import Darwin
import Foundation

// ------------------------------------------------------------------ paths, log, config

let HOME = FileManager.default.homeDirectoryForCurrentUser.path
let HERE = ProcessInfo.processInfo.environment["HEARWIRE_DIR"] ?? HOME + "/hearwire"
let SPEAKING = HERE + "/speaking"
let LOG = HERE + "/hearwire-tap.log"
let HEART = HERE + "/tap-heartbeat"
let STOP = HERE + "/tap-stop"
let PIDFILE = HERE + "/speaker.pid"
let LABEL = "hearwire-tap"
let BUILD_REVISION = Bundle.main.object(forInfoDictionaryKey: "HearwireGitRevision") as? String ?? "unknown"
let CONFIG_OFF = "off (bgfx is disabled in config.local.json). Enable it before running `hearwire-tap on`."

func log(_ msg: String) {
    let fm = FileManager.default
    if let a = try? fm.attributesOfItem(atPath: LOG), let s = a[.size] as? Int, s > 512_000 {
        try? fm.removeItem(atPath: LOG + ".old")
        try? fm.moveItem(atPath: LOG, toPath: LOG + ".old")
    }
    let f = DateFormatter()
    f.dateFormat = "yyyy-MM-dd HH:mm:ss"
    let line = f.string(from: Date()) + " " + msg + "\n"
    appendToFile(LOG, Data(line.utf8))
}

/// Why the effect is off, for status. Config itself lives in sound.swift (pure, fixture-tested); this part
/// reads the saved off choice (tap-stop), so it stays beside STOP and savedOffDetail().
extension Config {
    var offDetail: String? {
        if stoppedByOwner {
            let detail = savedOffDetail()
            return configuredBgfx ? detail : detail + " Enable bgfx in config.local.json first."
        }
        return configuredBgfx ? nil : CONFIG_OFF
    }
}

func exists(_ p: String) -> Bool { access(p, F_OK) == 0 }

func savedOffDetail() -> String {
    let attributes = try? FileManager.default.attributesOfItem(atPath: STOP)
    var date = attributes?[.modificationDate] as? Date
    if attributes?[.type] as? FileAttributeType == .typeRegular, let file = FileHandle(forReadingAtPath: STOP) {
        defer { file.closeFile() }
        if let data = try? file.read(upToCount: 64),
           let at = Double(String(decoding: data, as: UTF8.self).trimmingCharacters(in: .whitespacesAndNewlines)),
           at >= 0, at < 253402300800 {
            date = Date(timeIntervalSince1970: at)
        }
    }
    let label = date.map { date in
        let formatter = ISO8601DateFormatter()
        formatter.timeZone = TimeZone(secondsFromGMT: 0)!
        return "off since " + formatter.string(from: date)
    } ?? "off (saved stop)"
    return label + ". Run `hearwire-tap on` to turn it back on."
}

func age(_ p: String) -> Double {
    guard let a = try? FileManager.default.attributesOfItem(atPath: p),
          let m = a[.modificationDate] as? Date else { return 1e9 }
    return Date().timeIntervalSince(m)
}

// ------------------------------------------------------------------ Core Audio helpers

struct CAError: Error, CustomStringConvertible {
    let what: String
    let status: OSStatus
    var description: String {
        let u = UInt32(bitPattern: status)
        let bytes = [24, 16, 8, 0].map { UInt8((u >> UInt32($0)) & 0xff) }
        let fcc = bytes.allSatisfy { $0 >= 32 && $0 < 127 } ? " '\(String(bytes: bytes, encoding: .ascii)!)'" : ""
        return "\(what) failed: \(status)\(fcc)"
    }
}

func check(_ st: OSStatus, _ what: String) throws {
    if st != noErr { throw CAError(what: what, status: st) }
}

func addr(_ sel: AudioObjectPropertySelector, _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal)
    -> AudioObjectPropertyAddress {
    AudioObjectPropertyAddress(mSelector: sel, mScope: scope, mElement: kAudioObjectPropertyElementMain)
}

let SYSTEM = AudioObjectID(kAudioObjectSystemObject)

func getU32(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
            _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> UInt32? {
    var a = addr(sel, scope)
    var v: UInt32 = 0
    var size = UInt32(4)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr ? v : nil
}

func getF64(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> Double? {
    var a = addr(sel)
    var v: Float64 = 0
    var size = UInt32(8)
    return AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr ? v : nil
}

func getString(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector) -> String? {
    var a = addr(sel)
    var v: Unmanaged<CFString>? = nil
    var size = UInt32(MemoryLayout<Unmanaged<CFString>?>.size)
    guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &v) == noErr, let s = v else { return nil }
    return s.takeRetainedValue() as String
}

func getIDs(_ obj: AudioObjectID, _ sel: AudioObjectPropertySelector,
            _ scope: AudioObjectPropertyScope = kAudioObjectPropertyScopeGlobal) -> [AudioObjectID] {
    var a = addr(sel, scope)
    var size: UInt32 = 0
    guard AudioObjectGetPropertyDataSize(obj, &a, 0, nil, &size) == noErr, size > 0 else { return [] }
    var ids = [AudioObjectID](repeating: 0, count: Int(size) / 4)
    guard AudioObjectGetPropertyData(obj, &a, 0, nil, &size, &ids) == noErr else { return [] }
    return Array(ids.prefix(Int(size) / 4))
}

func defaultOutput() -> AudioObjectID? {
    guard let d = getU32(SYSTEM, kAudioHardwarePropertyDefaultOutputDevice), d != kAudioObjectUnknown else { return nil }
    return d
}

func deviceName(_ d: AudioObjectID) -> String { getString(d, kAudioObjectPropertyName) ?? "device \(d)" }

func processObject(_ pid: pid_t) -> AudioObjectID {
    var a = addr(kAudioHardwarePropertyTranslatePIDToProcessObject)
    var p = pid
    var obj = AudioObjectID(kAudioObjectUnknown)
    var size = UInt32(4)
    let st = AudioObjectGetPropertyData(SYSTEM, &a, UInt32(MemoryLayout<pid_t>.size), &p, &size, &obj)
    return st == noErr ? obj : AudioObjectID(kAudioObjectUnknown)
}

// ------------------------------------------------------------------ speaker process

func commandArguments(_ pid: pid_t, deadline: UInt64) -> [String]? {
    var mib: [Int32] = [CTL_KERN, KERN_PROCARGS2, pid]
    guard let buf = sysctlValues(initial: UInt8(0), maxBytes: 2 * 1024 * 1024, deadline: deadline, read: { output, size in
        sysctl(&mib, 3, output, &size, nil, 0) == 0 ? 0 : errno
    }), buf.count > 4 else { return nil }
    // argc, exec path, padding NULs, then argv strings separated by NUL
    let argc = buf.withUnsafeBytes { $0.loadUnaligned(as: Int32.self) }
    let size = buf.count
    var i = 4
    while i < size && buf[i] != 0 { i += 1 }
    while i < size && buf[i] == 0 { i += 1 }
    var args: [String] = []
    var start = i
    while i < size && args.count < Int(argc) {
        if buf[i] == 0 {
            args.append(String(decoding: buf[start..<i], as: UTF8.self))
            start = i + 1
        }
        i += 1
    }
    return args.count == Int(argc) ? args : nil
}

func bindSpeaker(_ pid: pid_t, deadline: UInt64) -> SpeakerBinding? {
    guard pid > 0, monotonicNow() < deadline, let args = commandArguments(pid, deadline: deadline),
          speakerCommandMatches(args, script: HERE + "/speaker.py"), monotonicNow() < deadline else { return nil }
    return SpeakerBinding(pid: pid, object: processObject(pid))
}

func speakerFromFile(deadline: UInt64) -> SpeakerBinding? {
    guard monotonicNow() < deadline, let pid = speakerPID(at: PIDFILE) else { return nil }
    return bindSpeaker(pid, deadline: deadline)
}

func scanForSpeaker(deadline: UInt64) -> SpeakerBinding? {
    var mib: [Int32] = [CTL_KERN, KERN_PROC, KERN_PROC_UID, Int32(getuid())]
    guard let procs = sysctlValues(initial: kinfo_proc(), headroom: 16, maxBytes: 16 * 1024 * 1024,
                                 deadline: deadline, read: { output, size in
        sysctl(&mib, 4, output, &size, nil, 0) == 0 ? 0 : errno
    }) else { return nil }
    for p in procs {
        guard monotonicNow() < deadline else { return nil }
        if let speaker = bindSpeaker(p.kp_proc.p_pid, deadline: deadline) { return speaker }
    }
    return nil
}

// ------------------------------------------------------------------ TCC (System Audio Recording)
// Only the public prompt: TCCAccessPreflight reads the current answer, TCCAccessRequest shows the
// standard macOS dialog. If the SPI is missing we just start and macOS prompts on first capture.

typealias PreflightFn = @convention(c) (CFString, CFDictionary?) -> Int
typealias RequestFn = @convention(c) (CFString, CFDictionary?, @escaping (Bool) -> Void) -> Void
let tcc = dlopen("/System/Library/PrivateFrameworks/TCC.framework/Versions/A/TCC", RTLD_NOW)
let SERVICE = "kTCCServiceAudioCapture" as CFString

enum Permission { case granted, denied, unknown, pending }

func permission() -> Permission {
    guard let tcc, let sym = dlsym(tcc, "TCCAccessPreflight") else { return .unknown }
    let r = unsafeBitCast(sym, to: PreflightFn.self)(SERVICE, nil)
    return r == 0 ? .granted : (r == 1 ? .denied : .unknown)
}

func requestPermission(timeout: Double) -> Permission {
    guard let tcc, let sym = dlsym(tcc, "TCCAccessRequest") else { return .unknown }
    let sem = DispatchSemaphore(value: 0)
    var ok = false
    unsafeBitCast(sym, to: RequestFn.self)(SERVICE, nil) { granted in
        ok = granted
        sem.signal()
    }
    if sem.wait(timeout: .now() + timeout) == .timedOut { return .unknown }
    return ok ? .granted : .denied
}

// ------------------------------------------------------------------ the tap + aggregate + IOProc

final class Engine {
    let sh: Shared
    var tapID = AudioObjectID(kAudioObjectUnknown)
    var aggID = AudioObjectID(kAudioObjectUnknown)
    var procID: AudioDeviceIOProcID? = nil
    var desc: CATapDescription? = nil
    var outID = AudioObjectID(kAudioObjectUnknown)
    var outName = ""
    var sr = 0.0
    var excluded: [AudioObjectID] = []
    var dsp: DSP? = nil
    let slot: PreviewSlot
    var generation = 0                                      // bumped on every build: Preview notices rebuilds

    init(sh: Shared, slot: PreviewSlot) { self.sh = sh; self.slot = slot }

    var running: Bool { procID != nil }

    func build(exclude: [AudioObjectID], room: Double) throws {
        guard let out = defaultOutput() else { throw CAError(what: "no default output device", status: -1) }
        guard let outUID = getString(out, kAudioDevicePropertyDeviceUID) else {
            throw CAError(what: "default output UID", status: -1)
        }
        outID = out
        outName = deviceName(out)
        excluded = exclude

        let d = CATapDescription(stereoGlobalTapButExcludeProcesses: exclude)
        d.name = "hearwire-tap"
        d.uuid = UUID()
        d.isPrivate = true
        d.muteBehavior = .mutedWhenTapped
        var tap = AudioObjectID(kAudioObjectUnknown)
        try check(AudioHardwareCreateProcessTap(d, &tap), "AudioHardwareCreateProcessTap")
        tapID = tap
        desc = d

        let aggUID = "hearwire-tap-" + UUID().uuidString
        let dict: [String: Any] = [
            kAudioAggregateDeviceNameKey: "Hearwire Tap",
            kAudioAggregateDeviceUIDKey: aggUID,
            kAudioAggregateDeviceMainSubDeviceKey: outUID,
            kAudioAggregateDeviceClockDeviceKey: outUID,
            kAudioAggregateDeviceIsPrivateKey: true,
            kAudioAggregateDeviceIsStackedKey: false,
            // false: start IO on AudioDeviceStart. With true the HAL accepts AudioDeviceStart but runs
            // no IO until a tapped process starts output, so on a silent Mac the IOProc gets no callbacks
            // at all and the watchdog took that idle state for a stall, restarting the tap over and over.
            kAudioAggregateDeviceTapAutoStartKey: false,
            kAudioAggregateDeviceSubDeviceListKey: [[kAudioSubDeviceUIDKey: outUID]],
            kAudioAggregateDeviceTapListKey: [[kAudioSubTapDriftCompensationKey: true,
                                              kAudioSubTapUIDKey: d.uuid.uuidString]],
        ]
        var agg = AudioObjectID(kAudioObjectUnknown)
        try check(AudioHardwareCreateAggregateDevice(dict as CFDictionary, &agg), "AudioHardwareCreateAggregateDevice")
        aggID = agg

        sr = getF64(agg, kAudioDevicePropertyNominalSampleRate) ?? 48000
        let dsp = DSP(sr: sr, sh: sh, room: room)
        self.dsp = dsp
        let slot = self.slot
        generation += 1

        // The aggregate's inputs: the output device's own input streams (e.g. AirPods' mic) first,
        // then the tap. Only the tap is read; the rest are switched off below so no mic opens.
        let subIn = getIDs(out, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput).count
        let aggIn = getIDs(agg, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeInput).count
        let tapIndex = subIn
        if aggIn < subIn + 1 {
            throw CAError(what: "tap stream missing from aggregate (inputs \(aggIn), device inputs \(subIn))", status: -1)
        }

        var pid: AudioDeviceIOProcID? = nil
        let st = AudioDeviceCreateIOProcIDWithBlock(&pid, agg, nil) { _, inData, _, outData, _ in
            let ins = UnsafeMutableAudioBufferListPointer(UnsafeMutablePointer(mutating: inData))
            let outs = UnsafeMutableAudioBufferListPointer(outData)
            guard outs.count > 0 else { return }
            // output layout: interleaved N channels in buffer 0, or one buffer per channel
            let o0 = outs[0]
            let och = Int(o0.mNumberChannels)
            guard och > 0, let op0 = o0.mData?.assumingMemoryBound(to: Float.self) else { return }
            let frames = Int(o0.mDataByteSize) / (4 * och)
            var op1: UnsafeMutablePointer<Float>? = nil
            if och == 1 && outs.count > 1, let p = outs[1].mData { op1 = p.assumingMemoryBound(to: Float.self) }
            for k in 0..<outs.count { if let p = outs[k].mData { memset(p, 0, Int(outs[k].mDataByteSize)) } }

            var ip: UnsafeMutablePointer<Float>? = nil
            var ich = 0, ip1: UnsafeMutablePointer<Float>? = nil
            if ins.count > tapIndex, let p = ins[tapIndex].mData {
                ip = p.assumingMemoryBound(to: Float.self)
                ich = Int(ins[tapIndex].mNumberChannels)
                if ich == 1 && ins.count > tapIndex + 1, let p1 = ins[tapIndex + 1].mData {
                    ip1 = p1.assumingMemoryBound(to: Float.self)
                }
            }
            let inFrames = ip == nil ? 0 : Int(ins[tapIndex].mDataByteSize) / (4 * max(1, ich))
            let nf = min(frames, inFrames, DSP.MAXF)
            guard let ipp = ip, nf > 0 else { return }
            let L = dsp.L, R = dsp.R
            if ich >= 2 {
                for i in 0..<nf { L[i] = ipp[i * ich]; R[i] = ipp[i * ich + 1] }
            } else {
                let rp = ip1 ?? ipp
                for i in 0..<nf { L[i] = ipp[i]; R[i] = rp[i] }
            }
            renderBuffer(dsp, slot, nf)                     // Preview background -> DSP -> Preview voice
            if och >= 2 {
                for i in 0..<nf { op0[i * och] = L[i]; op0[i * och + 1] = R[i] }
            } else if let p1 = op1 {
                for i in 0..<nf { op0[i] = L[i]; p1[i] = R[i] }
            } else {
                for i in 0..<nf { op0[i] = 0.5 * (L[i] + R[i]) }
            }
        }
        try check(st, "AudioDeviceCreateIOProcIDWithBlock")
        procID = pid

        if aggIn > 1, let p = pid {                         // switch off every input but the tap
            let size = MemoryLayout<UnsafeMutableRawPointer>.size + 4 + 4 * aggIn
            let raw = UnsafeMutableRawPointer.allocate(byteCount: size, alignment: 8)
            defer { raw.deallocate() }
            raw.storeBytes(of: unsafeBitCast(p, to: UnsafeMutableRawPointer.self), as: UnsafeMutableRawPointer.self)
            raw.storeBytes(of: UInt32(aggIn), toByteOffset: 8, as: UInt32.self)
            for k in 0..<aggIn {
                raw.storeBytes(of: UInt32(k == tapIndex ? 1 : 0), toByteOffset: 12 + 4 * k, as: UInt32.self)
            }
            var a = addr(kAudioDevicePropertyIOProcStreamUsage, kAudioObjectPropertyScopeInput)
            let us = AudioObjectSetPropertyData(agg, &a, 0, nil, UInt32(size), raw)
            log("stream usage: \(aggIn) input stream(s), only #\(tapIndex) (tap) on: \(us == noErr ? "ok" : "failed \(us)")")
        }

        try check(AudioDeviceStart(agg, pid), "AudioDeviceStart")

        var fmt = AudioStreamBasicDescription()
        var fsize = UInt32(MemoryLayout<AudioStreamBasicDescription>.size)
        var fa = addr(kAudioTapPropertyFormat)
        AudioObjectGetPropertyData(tap, &fa, 0, nil, &fsize, &fmt)
        let bufFrames = getU32(agg, kAudioDevicePropertyBufferFrameSize) ?? 0
        let outLat = (getU32(out, kAudioDevicePropertyLatency, kAudioObjectPropertyScopeOutput) ?? 0)
            + (getU32(out, kAudioDevicePropertySafetyOffset, kAudioObjectPropertyScopeOutput) ?? 0)
        log("live: tap \(tap) (stereo global, excludes process objects \(exclude), muted-when-tapped) "
            + "-> aggregate \(agg) on \(outName.debugDescription) @ \(Int(sr)) Hz; tap format "
            + "\(Int(fmt.mSampleRate)) Hz \(fmt.mChannelsPerFrame) ch; IO buffer \(bufFrames) frames "
            + "(\(String(format: "%.1f", Double(bufFrames) / sr * 1000)) ms), device latency+safety \(outLat) frames")
    }

    /// Point the tap at a new exclusion list (speaker restarted). Returns false if the tap refused.
    /// Whether the aggregate's IO is actually running (AudioDeviceStart can succeed without it).
    var ioRunning: Bool { aggID != kAudioObjectUnknown && (getU32(aggID, kAudioDevicePropertyDeviceIsRunning) ?? 0) != 0 }

    /// Stop and restart the IOProc on the existing aggregate: the cheap fix before a rebuild.
    func kick() -> Bool {
        guard aggID != kAudioObjectUnknown, let p = procID else { return false }
        AudioDeviceStop(aggID, p)
        let st = AudioDeviceStart(aggID, p)
        if st != noErr { log("watchdog: restart of IOProc failed \(CAError(what: "AudioDeviceStart", status: st))") }
        return st == noErr
    }

    func updateExclusion(_ exclude: [AudioObjectID]) -> Bool {
        guard let d = desc, tapID != kAudioObjectUnknown else { return false }
        d.processes = exclude
        var a = addr(kAudioTapPropertyDescription)
        var ref = Unmanaged.passUnretained(d)               // the property data is the object reference
        let st = AudioObjectSetPropertyData(tapID, &a, 0, nil, UInt32(MemoryLayout<Unmanaged<CATapDescription>>.size), &ref)
        if st != noErr {
            log("tap: updating exclusion failed \(CAError(what: "set description", status: st))")
            return false
        }
        excluded = exclude
        return true
    }

    func teardown(_ why: String) {
        if aggID != kAudioObjectUnknown, let p = procID {
            AudioDeviceStop(aggID, p)
            AudioDeviceDestroyIOProcID(aggID, p)
        }
        procID = nil
        if aggID != kAudioObjectUnknown { AudioHardwareDestroyAggregateDevice(aggID) }
        aggID = AudioObjectID(kAudioObjectUnknown)
        if tapID != kAudioObjectUnknown {
            AudioHardwareDestroyProcessTap(tapID)
            log("down (\(why)): tap destroyed, original audio unmuted")
        }
        tapID = AudioObjectID(kAudioObjectUnknown)
        desc = nil
        dsp = nil
    }
}

// ------------------------------------------------------------------ run loop

var quit: Int32 = 0
var outputChanged = false

func writeHeart(_ s: [String: Any]) {
    if let data = try? JSONSerialization.data(withJSONObject: s, options: [.sortedKeys]) {
        FileManager.default.createFile(atPath: HEART + ".tmp", contents: data)
        rename(HEART + ".tmp", HEART)
    }
}

/// Whether speaker.py would play her on another device than `out` (config output_device names an
/// existing output device by substring, as speaker.py matches it, and that device is not `out`).
/// Walks every device: run it on VoiceDeviceCheck's background probe, never on the control loop.
func voiceElsewhere(_ outputDevice: String, _ out: AudioObjectID) -> Bool {
    guard !outputDevice.isEmpty else { return false }
    for d in getIDs(SYSTEM, kAudioHardwarePropertyDevices)
    where !getIDs(d, kAudioDevicePropertyStreams, kAudioObjectPropertyScopeOutput).isEmpty
        && deviceName(d).lowercased().contains(outputDevice) {
        return d != out
    }
    return false                                            // no match: speaker.py falls back to the default
}

/// What the IO thread is applying, for the app and `status`.
func soundBeat(_ c: Config) -> [String: Any] {
    let t = targets(c)
    var s: [String: Any] = ["source": c.sound.source, "background_gain": t.backgroundLevel,
                            "closed_hz": t.closedHz, "voice_gain_db": t.voiceGainDb]
    if let v = c.sound.voiceVolume { s["voice_volume"] = v }
    if let b = c.sound.backgroundLevel { s["background_level"] = b }
    if let m = c.sound.muffle { s["muffle"] = m }
    return s
}

func run() -> Int32 {
    if exists(STOP) { return 0 }
    let progress = ControlProgress()
    let watchdog = controlWatchdog(progress) { _exit(watchdogExitStatus(quitting: quit != 0, stopPath: STOP)) }
    defer { watchdog.cancel() }
    for sig in [SIGTERM, SIGINT, SIGHUP] {
        signal(sig) { _ in quit = 1 }
    }
    let sh = Shared(progress: progress)
    let slot = PreviewSlot()
    let engine = Engine(sh: sh, slot: slot)
    let preview = PreviewController(slot: slot) { id, sr in try loadPreviewClip(dir: HERE, id: id, sr: sr) }
    var cfg = loadConfig(dir: HERE)
    apply(cfg, sh)
    let me = processObject(getpid())
    log("run: pid=\(getpid()) process object \(me); config bgfx=\(cfg.bgfx) \(describe(cfg))")

    var listenerAddr = addr(kAudioHardwarePropertyDefaultOutputDevice)
    let listener: AudioObjectPropertyListenerBlock = { _, _ in outputChanged = true }
    AudioObjectAddPropertyListenerBlock(SYSTEM, &listenerAddr, DispatchQueue.global(), listener)

    let discovery = SpeakerDiscovery(fromFile: speakerFromFile, fallback: scanForSpeaker)
    let tccProbe = BackgroundProbe<Permission>("permission")
    let voiceDevice = VoiceDeviceCheck(lookup: voiceElsewhere)
    var speaker: SpeakerBinding?
    var lastConfig = 0.0, lastStat = Date().timeIntervalSince1970
    var lastPreview = 0.0, lastSoundLog = 0.0, soundLogPending = false
    var lastBeat: UInt64 = 0
    var lastCalls: UInt64 = 0, lastCallsAt = 0.0, stallStrikes = 0
    var waitingForFirstBuffer = true
    var wasSpeaking = false
    var perm = Permission.unknown, lastPermCheck = 0.0
    var mayStartTap = false
    var rc: Int32 = 0

    func excludeList() -> [AudioObjectID] {
        excludedProcesses(tap: me, speaker: speaker)
    }

    func refreshSpeaker(now: UInt64) {
        let binding = discovery.poll(now: now)
        if binding != speaker {
            let previous = speaker.map { String($0.pid) } ?? "none"
            speaker = binding
            let pid = binding.map { String($0.pid) } ?? "none"
            let obj = binding?.object ?? kAudioObjectUnknown
            let objText = obj == kAudioObjectUnknown ? "not an audio client yet" : "process object \(obj)"
            log("speaker: pid \(pid) (\(objText)), was \(previous)")
            if engine.running && engine.excluded != excludeList() && !engine.updateExclusion(excludeList()) {
                engine.teardown("rebuilding for new exclusion")
                outputChanged = true                        // rebuild below
            } else if engine.running {
                log("tap: now excludes \(engine.excluded)")
            }
        }
    }

    defer { engine.teardown("stopping") }

    while quit == 0 && !exists(STOP) {
        let tick = monotonicNow()
        let now = Date().timeIntervalSince1970
        let speakingFlag = exists(SPEAKING)

        // 4 times a second: the app's live draft must be heard while the slider moves. Sound-only
        // changes are logged at most every 2 s (a slider drag writes many drafts).
        if now - lastConfig > 0.25 {
            lastConfig = now
            let c = loadConfig(dir: HERE, now: now)
            if c != cfg {
                var plain = c; plain.sound = cfg.sound
                if plain != cfg || now - lastSoundLog > 2 {
                    log("config: bgfx=\(c.bgfx) \(describe(c))")
                    lastSoundLog = now; soundLogPending = false
                } else { soundLogPending = true }
                if c.room != cfg.room && engine.running { engine.teardown("room changed"); outputChanged = true }
                cfg = c
                apply(cfg, sh)
            } else if soundLogPending && now - lastSoundLog > 2 {
                log("config: bgfx=\(c.bgfx) \(describe(c))")
                lastSoundLog = now; soundLogPending = false
            }
            if !cfg.bgfx && engine.running { engine.teardown("bgfx off in config") }
        }
        if now - lastPreview > 0.1 {
            lastPreview = now
            let live = engine.running ? engine.generation : 0
            let request = readPreviewRequest(dir: HERE)
            // Only a request that might start needs the device walk, and it runs off this loop: a new
            // request waits a tick or two for the answer (nothing is playing, so nothing else is held up).
            var elsewhere = false, decided = true
            if let r = request, !preview.playing, preview.isNew(r), !cfg.outputDevice.isEmpty {
                let (answer, note) = voiceDevice.check(.init(id: r.id, device: cfg.outputDevice, out: engine.outID),
                                                       now: tick)
                if let note { log(note) }
                switch answer {
                case .wait: decided = false
                case .decided(let value): elsewhere = value
                }
            }
            // real speech is speaker.py's flag itself, not the lease-checked `speaking` computed below
            if decided, let note = preview.step(request: request, now: now, engine: live, sr: engine.sr,
                                                realSpeech: speakingFlag, voiceElsewhere: elsewhere) {
                log(note)
            }
        }
        refreshSpeaker(now: tick)

        switch tccProbe.poll(now: tick, budget: 610_000_000_000) {
        case .ready(let result):
            perm = result
            // If the SPI is unavailable, first capture can still ask macOS for authorization.
            mayStartTap = result != .denied
            lastPermCheck = now
            log("permission: \(perm)")
        case .expired:
            perm = .unknown
        case .pending: break
        }
        if cfg.bgfx && !mayStartTap && now - lastPermCheck > 30,
           tccProbe.start(now: tick, {
               let current = permission()
               return current == .granted ? current : requestPermission(timeout: 600)
           }) {
            perm = .pending
            lastPermCheck = now
        }

        if cfg.bgfx && mayStartTap {
            if engine.running, outputChanged || defaultOutput() != engine.outID
                || getF64(engine.outID, kAudioDevicePropertyNominalSampleRate) != engine.sr && now - lastCallsAt > 1 {
                let to = defaultOutput().map(deviceName) ?? "none"
                let sameDevice = defaultOutput() == engine.outID && !outputChanged
                engine.teardown(sameDevice ? "sample rate changed on \(to.debugDescription)"
                                           : "output changed to \(to.debugDescription)")
            }
            if !engine.running {
                outputChanged = false
                do {
                    lastCalls = sh.calls
                    waitingForFirstBuffer = true
                    try engine.build(exclude: excludeList(), room: cfg.room)
                    lastCallsAt = Date().timeIntervalSince1970
                } catch {
                    log("error: \(error)")
                    engine.teardown("error")
                    rc = 1
                    break
                }
            }
            // IO starts within ~0.1 s of AudioDeviceStart (measured), so no callbacks for 3 s after a
            // (re)start, or 2 s later on, is a real stall. First restart the IOProc in place; rebuild only if
            // that did not help; exit (launchd restarts us) only after two rebuilds failed too. A stalled
            // IOProc never silences music: muted-when-tapped mutes only while the tap is being read.
            let calls = sh.calls
            let timeout: Double = waitingForFirstBuffer ? 3 : 2
            if now - lastCallsAt > timeout || (waitingForFirstBuffer && calls != lastCalls) {
                if calls == lastCalls {
                    stallStrikes += 1
                    let state = "aggregate IO \(engine.ioRunning ? "running" : "not running")"
                    if stallStrikes == 1 && engine.kick() {
                        log("watchdog: no audio callbacks for \(Int(timeout))s, \(state) (strike 1); restarted the IOProc")
                        waitingForFirstBuffer = true
                        lastCallsAt = Date().timeIntervalSince1970
                        continue
                    }
                    log("watchdog: no audio callbacks for \(Int(timeout))s, \(state) (strike \(stallStrikes)); rebuilding")
                    engine.teardown("stalled")
                    if stallStrikes >= 4 { rc = 1; break }
                    continue
                }
                if waitingForFirstBuffer {
                    log(String(format: "first audio callback %.2fs after start", Date().timeIntervalSince1970 - lastCallsAt))
                }
                waitingForFirstBuffer = false
                stallStrikes = 0
                lastCalls = calls
                lastCallsAt = Date().timeIntervalSince1970
            }
        }

        // Renew the audio lease only on a completed tick with the speaker excluded.
        let speakerObject = speaker?.object ?? kAudioObjectUnknown
        let speaking = speakingFlag && engine.running && speakerObject != kAudioObjectUnknown
            && engine.excluded.contains(speakerObject)
        if speaking != wasSpeaking {
            log(speaking
                ? "flag on: closing (music peak in \(String(format: "%.3f", sh.peakIn)), out \(String(format: "%.3f", sh.peakOut)) since last change)"
                : "flag off: easing back (in \(String(format: "%.3f", sh.peakIn)), out \(String(format: "%.3f", sh.peakOut)) while closed, amt \(String(format: "%.2f", sh.amt)))")
            sh.peakIn = 0; sh.peakOut = 0
            wasSpeaking = speaking
        }
        if now - lastStat > 300 {
            lastStat = now
            log("stats: callbacks=\(sh.calls) peak in=\(String(format: "%.3f", sh.peakIn)) out=\(String(format: "%.3f", sh.peakOut)) running=\(engine.running)")
            sh.peakIn = 0; sh.peakOut = 0
        }
        let heartbeatTime = monotonicNow()
        if heartbeatTime - lastBeat >= 500_000_000 {
            lastBeat = heartbeatTime
            writeHeart(["pid": Int(getpid()), "ts": Date().timeIntervalSince1970, "live": engine.running, "device": engine.outName,
                        "sample_rate": engine.sr, "speaking": speaking, "amount": sh.amt,
                        "excluded": engine.excluded.map { Int($0) }, "speaker_pid": Int(speaker?.pid ?? 0),
                        "bgfx": cfg.bgfx, "permission": "\(perm)", "callbacks": Int(sh.calls),
                        "sound": soundBeat(cfg), "preview": preview.state, "build_revision": BUILD_REVISION])
        }
        progress.complete(now: monotonicNow(), ducking: speaking)
        usleep(20_000)
    }
    progress.complete(now: monotonicNow(), ducking: false)
    AudioObjectRemovePropertyListenerBlock(SYSTEM, &listenerAddr, DispatchQueue.global(), listener)
    engine.teardown("stopping")
    writeHeart(["pid": Int(getpid()), "ts": 0, "live": false, "build_revision": BUILD_REVISION])
    log(rc == 0 ? "run: stopped (\(quit != 0 ? "signal" : "off"))" : "run: exiting with error")
    return quit != 0 || exists(STOP) ? 0 : rc
}

// ------------------------------------------------------------------ commands

func status(asJSON: Bool) -> Int32 {
    let c = loadConfig(dir: HERE)
    let snapshot = readObject(HEART) ?? [:]   // the tap's own file: never through a link, never a FIFO
    let pid = (snapshot["pid"] as? Int).flatMap { pid_t(exactly: $0) }
    let when = snapshot["ts"] as? Double ?? 0
    let age = Date().timeIntervalSince1970 - when
    var state = "stopped"
    var permission = "unknown"
    var line = "not running"
    if let offDetail = c.offDetail {
        state = "off"
        line = offDetail
    } else if let pid, pid > 0, when > 0, kill(pid, 0) == 0 {
        if age >= 3 || age < -3 {
            state = "stale"
            line = "not responding (stale heartbeat)"
        } else {
            let live = (snapshot["live"] as? Bool) ?? false
            state = live ? "live" : "idle"
            permission = snapshot["permission"] as? String ?? "unknown"
            line = live ? "live on \((snapshot["device"] as? String ?? "?").debugDescription) @ \(snapshot["sample_rate"] ?? "?") Hz"
                        : "running, idle (bgfx=\(snapshot["bgfx"] ?? "?"), permission \(permission))"
        }
    }
    if asJSON {
        var report: [String: Any] = ["state": state, "permission": permission, "detail": line, "bgfx": c.bgfx,
                                     "configured_bgfx": c.configuredBgfx,
                                     "build_revision": BUILD_REVISION]
        if let runningRevision = snapshot["build_revision"] as? String, state == "live" || state == "idle" {
            report["running_revision"] = runningRevision
        }
        if let data = try? JSONSerialization.data(withJSONObject: report, options: [.sortedKeys]) {
            print(String(decoding: data, as: UTF8.self))
        }
    } else {
        let j = snapshot
        if state == "live" || state == "idle" {
            line += "  pid=\(pid.map { String($0) } ?? "?") speaker_pid=\(j["speaker_pid"] ?? "?")"
            line += " excluded=\(((j["excluded"] as? [Int]) ?? []).map(String.init).joined(separator: ","))"
            line += "  speaking=\(j["speaking"] ?? "?") amount=\(String(format: "%.2f", (j["amount"] as? Double) ?? 0))"
        }
        print("hearwire-tap: \(line)")
        print("build: \(BUILD_REVISION)")
        if c.stoppedByOwner && c.configuredBgfx {
            print("Saved off overrides configured bgfx=true.")
        }
        print("config: bgfx=\(c.bgfx) \(describe(c))")
        print("output: \(j["device"] as? String ?? "unknown")")
    }
    return state == "live" || state == "off" ? 0 : 1
}

func off() -> Int32 {
    guard exists(STOP) || FileManager.default.createFile(atPath: STOP,
                                                       contents: Data("\(Date().timeIntervalSince1970)".utf8)) else {
        fputs("hearwire-tap: could not save the off choice.\n", stderr)
        return 1
    }
    let t0 = Date()
    while Date().timeIntervalSince(t0) < 6 && age(HEART) < 1.5 { usleep(100_000) }
    print(savedOffDetail())
    return 0
}

func on() -> Int32 {
    guard loadConfig(dir: HERE).configuredBgfx else {
        fputs("hearwire-tap: \(CONFIG_OFF)\n", stderr)
        return 1
    }
    guard unlink(STOP) == 0 || errno == ENOENT else {
        fputs("hearwire-tap: could not clear the saved off choice.\n", stderr)
        return 1
    }
    let p = Process()
    p.executableURL = URL(fileURLWithPath: "/bin/launchctl")
    p.arguments = ["kickstart", "-k", "gui/\(getuid())/\(LABEL)"]
    do {
        try p.run()
    } catch {
        fputs("hearwire-tap: could not run launchctl.\n", stderr)
        return 1
    }
    p.waitUntilExit()
    print(p.terminationStatus == 0 ? "on: started \(LABEL)" : "on: launchctl kickstart failed (is the LaunchAgent installed?)")
    return p.terminationStatus
}

let cmd = CommandLine.arguments.count > 1 ? CommandLine.arguments[1] : "status"
switch cmd {
case "run": exit(run())
case "off": exit(off())
case "on": exit(on())
case "status": exit(status(asJSON: CommandLine.arguments.dropFirst(2).contains("--json")))
default:
    print("usage: hearwire-tap run|on|off|status [--json]")
    exit(2)
}
