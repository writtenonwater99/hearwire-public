// Fixture tests for hearwire-tap's DSP, sound settings and Preview. Native, offline: no Core Audio
// devices, no tap, no permission, no live files. tests/run.sh compiles this with the tap's sources and
// with the previous release's DSP (renamed Base*, taken from git) for the baseline comparison.
//
//   fixtures            run every test
//   fixtures tone       read float32 from stdin, write toneStage(x, gain argv[2]) to stdout (Python cross-check)
//   fixtures voice      read float32 from stdin, write Preview's voice for output_gain_db argv[2] and
//                       voice_volume argv[3] (config -> targets -> Shared -> PreviewClip) to stdout

import AudioToolbox
import Foundation

var failures = 0
var checks = 0
func expect(_ ok: Bool, _ what: @autoclosure () -> String, file: String = #fileID, line: Int = #line) {
    checks += 1
    if !ok { failures += 1; print("  FAIL \(what()) (line \(line))") }
}
func test(_ name: String, _ body: () throws -> Void) {
    let before = failures
    do { try body() } catch { failures += 1; print("  FAIL threw \(error)") }
    print((failures == before ? "ok   " : "FAIL ") + name)
}

// ------------------------------------------------------------------ fixtures

/// Deterministic "music": a chord, a bass line, hats (noise bursts) and bright partials at 6 and 10 kHz.
func music(_ frames: Int, sr: Double, seed: UInt32 = 1) -> ([Float], [Float]) {
    var x = seed
    func noise() -> Float { x = x &* 1664525 &+ 1013904223; return Float(Int32(bitPattern: x)) / Float(Int32.max) }
    var L = [Float](repeating: 0, count: frames), R = L
    for i in 0..<frames {
        let t = Double(i) / sr
        var v = 0.0
        for f in [220.0, 277.18, 329.63] { v += 0.08 * sin(2 * .pi * f * t) }
        v += 0.12 * sin(2 * .pi * 110 * t)
        v += 0.03 * sin(2 * .pi * 6000 * t) + 0.02 * sin(2 * .pi * 10000 * t)
        let hat = (Int(t * 8) % 2 == 1) ? Double(noise()) * 0.05 * exp(-fmod(t, 0.125) * 40) : 0
        L[i] = Float(v + hat); R[i] = Float(v * 0.9 + hat)
    }
    return (L, R)
}

func sine(_ f: Double, _ frames: Int, sr: Double, amp: Double = 0.2) -> [Float] {
    (0..<frames).map { Float(amp * sin(2 * .pi * f * Double($0) / sr)) }
}

func rms(_ a: ArraySlice<Float>) -> Double { sqrt(a.reduce(0.0) { $0 + Double($1) * Double($1) } / Double(max(1, a.count))) }
func db(_ r: Double) -> Double { 20 * log10(max(r, 1e-12)) }

/// Run `frames` through the new DSP (renderBuffer, as the IOProc does) in IO-sized blocks.
func runNew(_ sh: Shared, _ inL: [Float], _ inR: [Float], sr: Double, room: Double = 0.78, block: Int = 512,
            slot: PreviewSlot = PreviewSlot(), speaking: (Int) -> Bool,
            change: ((Int, Shared) -> Void)? = nil) -> ([Float], [Float]) {
    let dsp = DSP(sr: sr, sh: sh, room: room)
    var oL = [Float](), oR = [Float]()
    var n = 0
    while n < inL.count {
        let m = min(block, inL.count - n)
        change?(n, sh)
        for i in 0..<m { dsp.L[i] = inL[n + i]; dsp.R[i] = inR[n + i] }
        sh.progress.complete(now: monotonicNow(), ducking: speaking(n))   // a completed control tick
        renderBuffer(dsp, slot, m)
        oL.append(contentsOf: UnsafeBufferPointer(start: dsp.L, count: m))
        oR.append(contentsOf: UnsafeBufferPointer(start: dsp.R, count: m))
        n += m
    }
    return (oL, oR)
}

func runBase(_ c: Config, _ inL: [Float], _ inR: [Float], sr: Double, block: Int = 512, speaking: (Int) -> Bool) -> ([Float], [Float]) {
    // The previous release's apply(): closed gain = bgfx_gain_db, duck = duck_factor, cutoff = bgfx_cutoff_hz.
    // run.sh passes TAP_BASELINE_PROGRESS when the baseline's DSP reads the control loop's audio lease
    // (the laptop line's liveness change) instead of a `speaking` field.
    #if TAP_BASELINE_PROGRESS
    let sh = BaseShared(progress: ControlProgress())
    #else
    let sh = BaseShared()
    #endif
    sh.closedHz = c.cutoff; sh.q = c.q; sh.closedGain = pow(10, c.gainDb / 20)
    sh.attackMs = c.attackMs; sh.releaseMs = c.releaseMs; sh.diffuse = c.diffuse; sh.duck = c.duck
    let dsp = BaseDSP(sr: sr, sh: sh, room: c.room)
    var oL = [Float](), oR = [Float]()
    var n = 0
    while n < inL.count {
        let m = min(block, inL.count - n)
        for i in 0..<m { dsp.L[i] = inL[n + i]; dsp.R[i] = inR[n + i] }
        #if TAP_BASELINE_PROGRESS
        sh.progress.complete(now: monotonicNow(), ducking: speaking(n))
        #else
        sh.speaking = speaking(n)
        #endif
        dsp.process(m)
        oL.append(contentsOf: UnsafeBufferPointer(start: dsp.L, count: m))
        oR.append(contentsOf: UnsafeBufferPointer(start: dsp.R, count: m))
        n += m
    }
    return (oL, oR)
}

func shared(_ c: Config) -> Shared { let s = Shared(progress: ControlProgress()); apply(c, s); return s }

func tempDir() -> String {
    let d = NSTemporaryDirectory() + "hearwire-tap-fixtures-" + UUID().uuidString
    try! FileManager.default.createDirectory(atPath: d, withIntermediateDirectories: true)
    return d
}
func writeJSON(_ path: String, _ j: Any) { try! JSONSerialization.data(withJSONObject: j).write(to: URL(fileURLWithPath: path)) }

/// Write a WAV with Core Audio (int16 or float32, mono or stereo).
func writeWAV(_ path: String, _ chans: [[Float]], sr: Double, float: Bool) throws {
    let ch = UInt32(chans.count)
    var fmt = AudioStreamBasicDescription(
        mSampleRate: sr, mFormatID: kAudioFormatLinearPCM,
        mFormatFlags: float ? (kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked)
                            : (kAudioFormatFlagIsSignedInteger | kAudioFormatFlagIsPacked),
        mBytesPerPacket: (float ? 4 : 2) * ch, mFramesPerPacket: 1, mBytesPerFrame: (float ? 4 : 2) * ch,
        mChannelsPerFrame: ch, mBitsPerChannel: float ? 32 : 16, mReserved: 0)
    var f: ExtAudioFileRef? = nil
    guard ExtAudioFileCreateWithURL(URL(fileURLWithPath: path) as CFURL, kAudioFileWAVEType, &fmt, nil,
                                    AudioFileFlags.eraseFile.rawValue, &f) == noErr, let file = f else {
        throw ClipError(description: "create \(path)")
    }
    defer { ExtAudioFileDispose(file) }
    var client = AudioStreamBasicDescription(
        mSampleRate: sr, mFormatID: kAudioFormatLinearPCM, mFormatFlags: kAudioFormatFlagIsFloat | kAudioFormatFlagIsPacked,
        mBytesPerPacket: 4 * ch, mFramesPerPacket: 1, mBytesPerFrame: 4 * ch, mChannelsPerFrame: ch,
        mBitsPerChannel: 32, mReserved: 0)
    ExtAudioFileSetProperty(file, kExtAudioFileProperty_ClientDataFormat, UInt32(MemoryLayout<AudioStreamBasicDescription>.size), &client)
    let frames = chans[0].count
    var inter = [Float](repeating: 0, count: frames * Int(ch))
    for i in 0..<frames { for c in 0..<Int(ch) { inter[i * Int(ch) + c] = chans[c][i] } }
    let st = inter.withUnsafeMutableBytes { raw -> OSStatus in
        var list = AudioBufferList(mNumberBuffers: 1, mBuffers: AudioBuffer(mNumberChannels: ch, mDataByteSize: UInt32(raw.count), mData: raw.baseAddress))
        return ExtAudioFileWrite(file, UInt32(frames), &list)
    }
    guard st == noErr else { throw ClipError(description: "write \(st)") }
}

// The user's own shape of config (bgfx on, 450 Hz, diffuse 0.5) and the stock defaults.
func userConfig() -> Config {
    parseConfig(["bgfx": true, "bgfx_cutoff_hz": 450, "bgfx_diffuse": 0.5, "duck_factor": 0.4, "output_gain_db": 3.0])
}

// ------------------------------------------------------------------ tone mode (Python cross-check)

if CommandLine.arguments.count > 2 && CommandLine.arguments[1] == "tone" {
    let gain = Float(pow(10, Double(CommandLine.arguments[2])! / 20))
    let data = FileHandle.standardInput.readDataToEndOfFile()
    var x = [Float](repeating: 0, count: data.count / 4)
    _ = x.withUnsafeMutableBytes { data.copyBytes(to: $0) }
    var y = x.map { toneStage($0, gain: gain) }
    FileHandle.standardOutput.write(Data(bytes: &y, count: y.count * 4))
    exit(0)
}

if CommandLine.arguments.count > 3 && CommandLine.arguments[1] == "voice" {
    var c = parseConfig(["output_gain_db": Double(CommandLine.arguments[2])!])
    c.sound.voiceVolume = Int(CommandLine.arguments[3])!
    let sh = Shared(progress: ControlProgress())
    apply(c, sh)
    let data = FileHandle.standardInput.readDataToEndOfFile()
    var x = [Float](repeating: 0, count: data.count / 4)
    _ = x.withUnsafeMutableBytes { data.copyBytes(to: $0) }
    let clip = PreviewClip(id: "x", bgL: [], bgR: [], voice: x, sr: 48000)
    let L = UnsafeMutablePointer<Float>.allocate(capacity: clip.total), R = UnsafeMutablePointer<Float>.allocate(capacity: clip.total)
    L.initialize(repeating: 0, count: clip.total); R.initialize(repeating: 0, count: clip.total)
    clip.addVoice(L, R, clip.total, gain: Float(sh.toneGain), level: Float(sh.voiceLevel), sr: 48000)
    FileHandle.standardOutput.write(Data(bytes: L + clip.voiceStart, count: x.count * 4))
    exit(0)
}

// ------------------------------------------------------------------ tests

let SR = 48000.0

test("baseline: old config, no sound files -> bit-identical to the previous release's DSP") {
    for (name, c) in [("user config", userConfig()), ("defaults", parseConfig([:])),
                      ("diffuse 1, room 0.9, q 2", parseConfig(["bgfx_diffuse": 1, "bgfx_room": 0.9, "bgfx_q": 2, "bgfx_cutoff_hz": 900]))] {
        for sr in [44100.0, 48000.0, 96000.0] {
            let (L, R) = music(Int(sr * 6), sr: sr)
            let on = { (n: Int) in n >= Int(sr * 1) && n < Int(sr * 3.5) }
            let a = runBase(c, L, R, sr: sr, speaking: on)
            let b = runNew(shared(c), L, R, sr: sr, room: c.room, speaking: on)
            let diff = zip(a.0 + a.1, b.0 + b.1).map { abs($0 - $1) }.max() ?? 1
            expect(diff == 0, "\(name) @\(Int(sr)): max diff \(diff)")
        }
    }
}

test("background level: one reduction (duck = level/100, closed gain 1); old keys keep gain x duck") {
    var c = parseConfig(["bgfx_gain_db": -2, "duck_factor": 0.4])
    let old = targets(c)
    expect(abs(old.backgroundLevel - pow(10, -2.0 / 20) * 0.4) < 1e-12, "old level \(old.backgroundLevel)")
    for level in [0, 10, 25, 50, 100] {
        c.sound.backgroundLevel = level
        c.sound.muffle = 0
        c.diffuse = 0
        let t = targets(c)
        let want = Double(level) / 100
        expect(t.closedGain == 1 && t.duck == want, "targets for \(level): \(t)")
        // steady state while speaking: a 200 Hz tone (far under any cutoff) comes out at exactly level/100
        let x = sine(200, Int(SR * 3), sr: SR)
        let (oL, _) = runNew(shared(c), x, x, sr: SR, room: c.room, speaking: { _ in true })
        let ratio = rms(oL[Int(SR * 2)...]) / rms(x[Int(SR * 2)...])
        expect(abs(ratio - want) < 0.005 + want * 0.01, "level \(level): measured \(ratio)")
    }
}

test("background level ramps on the duck's 15 ms, not the 180 ms filter attack") {
    var c = userConfig(); c.sound.backgroundLevel = 25; c.sound.muffle = 0; c.diffuse = 0
    let x = sine(200, Int(SR * 2), sr: SR)
    let (oL, _) = runNew(shared(c), x, x, sr: SR, room: c.room, speaking: { $0 >= Int(SR) })
    let at = Int(SR) + Int(SR * 0.06)                       // 60 ms after the flag: duck is done (4 time constants)
    let r = rms(oL[at..<(at + 960)]) / rms(x[at..<(at + 960)])
    expect(abs(r - 0.25) < 0.02, "level 60 ms after flag \(r)")
}

test("voice volume: (v/100)^2 on top of output_gain_db; 100 = the calibrated level") {
    var c = parseConfig(["output_gain_db": 3.0])
    expect(targets(c).voiceGainDb == 3, "absent = output_gain_db")
    for (v, want) in [(100, 3.0), (50, 3 - 12.0412), (10, 3 - 40.0), (5, 3 - 40.0), (130, 3.0)] {
        c.sound.voiceVolume = v
        expect(abs(targets(c).voiceGainDb - want) < 0.001, "voice_volume \(v) -> \(targets(c).voiceGainDb) dB")
    }
    c.sound.voiceVolume = 71
    let g = pow(10, (targets(c).voiceGainDb - 3) / 20)
    expect(abs(g - 0.71 * 0.71) < 1e-9, "gain is (v/100)^2: \(g)")
}

test("muffle: 0 = Off, 20 kHz -> 250 Hz log, monotonic high-frequency reduction, lows kept") {
    var last = Double.infinity
    expect(muffleHz(0) == OPEN_HZ && muffleHz(100) == 250, "ends \(muffleHz(0)) \(muffleHz(100))")
    expect(abs(muffleHz(50) - (20000 * 250).squareRoot()) < 0.01, "midpoint is the geometric mean \(muffleHz(50))")
    for m in [0, 30, 60, 90, 100] {
        var c = parseConfig([:]); c.sound.muffle = m; c.sound.backgroundLevel = 100; c.diffuse = 0
        let hi = sine(6000, Int(SR * 2), sr: SR), lo = sine(150, Int(SR * 2), sr: SR)
        let (h, _) = runNew(shared(c), hi, hi, sr: SR, room: c.room, speaking: { _ in true })
        let (l, _) = runNew(shared(c), lo, lo, sr: SR, room: c.room, speaking: { _ in true })
        let gh = rms(h[Int(SR)...]) / rms(hi[Int(SR)...]), gl = rms(l[Int(SR)...]) / rms(lo[Int(SR)...])
        print(String(format: "       muffle %3d -> cutoff %5.0f Hz, 6 kHz %6.1f dB, 150 Hz %5.1f dB", m, muffleHz(m), db(gh), db(gl)))
        expect(gh <= last + 1e-9, "6 kHz not monotonic at \(m)")
        last = gh
        if m == 0 { expect(abs(db(gh)) < 0.5, "muffle 0 must be open at 6 kHz: \(db(gh))") }
        if m >= 90 { expect(db(gh) < -40, "muffle \(m) 6 kHz only \(db(gh)) dB") }
        if m <= 90 { expect(abs(db(gl)) < 3, "150 Hz changed \(db(gl)) dB at muffle \(m)") }
    }
    expect(abs(muffleFor(hz: 450) - 86.58) < 0.05, "450 Hz maps to muffle \(muffleFor(hz: 450))")
}

test("live change while speaking: settings glide, no click") {
    var c = userConfig(); c.diffuse = 0
    let x = sine(150, Int(SR * 3), sr: SR, amp: 0.3)
    let (oL, _) = runNew(shared(c), x, x, sr: SR, room: c.room, speaking: { _ in true }) { n, sh in
        if n == Int(SR * 1.5) / 512 * 512 { sh.closedHz = 4000; sh.duck = 0.9; sh.closedGain = 1 }
    }
    func maxStep(_ a: ArraySlice<Float>) -> Float { zip(a.dropFirst(), a).map { abs($0 - $1) }.max() ?? 0 }
    let steady = maxStep(oL[Int(SR * 2.5)..<Int(SR * 2.9)])
    let change = maxStep(oL[Int(SR * 1.45)..<Int(SR * 1.8)])
    expect(change <= steady * 1.05, "step during change \(change) vs steady \(steady)")
    let after = rms(oL[Int(SR * 2.5)...]) / rms(x[Int(SR * 2.5)...])
    expect(abs(after - 0.9) < 0.02, "new level reached \(after)")
}

test("sound layers: sound-mix.json, live draft, expiry, lease cap, validation, symlinks") {
    let d = tempDir()
    let now = 1_000_000.0
    expect(soundOverrides(dir: d, now: now) == SoundOverrides(), "no files = config")
    writeJSON(d + "/sound-mix.json", ["voice_volume": 80, "background_level": 30, "muffle": 50])   // Windows writes no version
    var o = soundOverrides(dir: d, now: now)
    expect(o.source == "saved" && o.voiceVolume == 80 && o.backgroundLevel == 30 && o.muffle == 50, "saved \(o)")
    writeJSON(d + "/sound-mix.draft.json", ["version": 1, "muffle": 80, "expires": now + 5])
    o = soundOverrides(dir: d, now: now)
    expect(o.source == "draft" && o.muffle == 80 && o.backgroundLevel == 30, "draft over saved \(o)")
    o = soundOverrides(dir: d, now: now + 6)
    expect(o.source == "saved" && o.muffle == 50, "expired draft ignored \(o)")
    writeJSON(d + "/sound-mix.draft.json", ["version": 1, "muffle": 80, "expires": now + 3600])
    expect(soundOverrides(dir: d, now: now).muffle == 50, "over-long lease ignored")
    writeJSON(d + "/sound-mix.json", ["voice_volume": 400, "background_level": -1, "muffle": true])
    o = soundOverrides(dir: d, now: now)
    expect(o.voiceVolume == 100 && o.backgroundLevel == 0 && o.muffle == nil, "clamped/ignored \(o)")
    writeJSON(d + "/sound-mix.json", ["voice_volume": 1, "background_level": 1, "muffle": 0, "x": 49.6])
    o = soundOverrides(dir: d, now: now)
    expect(o.voiceVolume == 10 && o.backgroundLevel == 1 && o.muffle == 0, "JSON 0 and 1 are numbers, floor 10 \(o)")
    writeJSON(d + "/sound-mix.json", ["background_level": 49.6])
    expect(soundOverrides(dir: d, now: now).backgroundLevel == 50, "rounded to an integer")
    expect(parseConfig(["bgfx_diffuse": 1, "bgfx_room": 0, "bgfx": true]).diffuse == 1, "config 1 is a number")
    writeJSON(d + "/sound-mix.json", ["version": 2, "voice_volume": 50])
    expect(soundOverrides(dir: d, now: now).voiceVolume == nil, "unknown version ignored")
    try? "{not json".write(toFile: d + "/sound-mix.json", atomically: true, encoding: .utf8)
    expect(soundOverrides(dir: d, now: now).source == "config", "bad json ignored")
    try? FileManager.default.removeItem(atPath: d + "/sound-mix.json")
    writeJSON(d + "/elsewhere.json", ["voice_volume": 50])
    try? FileManager.default.createSymbolicLink(atPath: d + "/sound-mix.json", withDestinationPath: d + "/elsewhere.json")
    expect(soundOverrides(dir: d, now: now).voiceVolume == nil, "symlink refused")
    // config + layers through loadConfig: the old keys stay and the mix keys win
    try? FileManager.default.removeItem(atPath: d + "/sound-mix.json")
    writeJSON(d + "/config.json", ["duck_factor": 0.4, "bgfx_gain_db": -2])
    writeJSON(d + "/config.local.json", ["bgfx": true, "bgfx_cutoff_hz": 450, "output_gain_db": 3, "output_device": " AirPods "])
    var c = loadConfig(dir: d, now: now)
    expect(targets(c).voiceGainDb == 3 && targets(c).closedHz == 450 && c.outputDevice == "airpods", "old keys \(targets(c))")
    writeJSON(d + "/sound-mix.json", ["voice_volume": 50, "muffle": 0])
    c = loadConfig(dir: d, now: now)
    expect(abs(targets(c).voiceGainDb - (3 - 12.0412)) < 0.001 && targets(c).closedHz == OPEN_HZ && c.cutoff == 450,
           "mix over old \(targets(c))")
}

test("preview: voice is added after the DSP, untouched; background goes through it") {
    var c = userConfig(); c.sound.backgroundLevel = 20; c.sound.muffle = 90; c.outputGainDb = 0
    let total = Int(SR * 5)
    let (bgL, bgR) = music(total, sr: SR, seed: 7)
    // "voice": 300 Hz + 3.5 kHz, the latter far above the muffled cutoff
    let voice = (0..<Int(SR * 2)).map { Float(0.15 * sin(2 * .pi * 300 * Double($0) / SR) + 0.1 * sin(2 * .pi * 3500 * Double($0) / SR)) }
    let slot = PreviewSlot()
    let clip = PreviewClip(id: "t", bgL: bgL, bgR: bgR, voice: voice, sr: SR)
    slot.set(clip)
    let zeros = [Float](repeating: 0, count: total)
    let a = runNew(shared(c), zeros, zeros, sr: SR, room: c.room, slot: slot, speaking: { _ in false })
    // B: the same background through the DSP alone, speaking exactly while the voice clip is out
    let vs = clip.voiceStart, ve = clip.voiceStart + voice.count
    let b = runNew(shared(c), bgL, bgR, sr: SR, room: c.room, speaking: { n in n + 512 > vs && n < ve })
    var worst: Float = 0
    for i in 0..<total {
        let v = i >= vs && i < ve ? toneStage(voice[i - vs], gain: 1) : 0
        worst = max(worst, abs((a.0[i] - b.0[i]) - v), abs((a.1[i] - b.1[i]) - v))
    }
    expect(worst < 1e-6, "A - B != voice (worst \(worst))")
    expect(clip.finished, "clip finished")
    // and the background was really processed: its 6 kHz partial is muffled while the voice is out
    func goertzel(_ x: ArraySlice<Float>, _ f: Double) -> Double {
        let k = 2 * cos(2 * .pi * f / SR); var s1 = 0.0, s2 = 0.0
        for v in x { let s = Double(v) + k * s1 - s2; s2 = s1; s1 = s }
        return sqrt(max(0, s1 * s1 + s2 * s2 - k * s1 * s2)) / Double(x.count)
    }
    let mid = (vs + 24000)..<(vs + 72000)
    expect(db(goertzel(b.0[mid], 6000) / goertzel(bgL[mid], 6000)) < -30, "background 6 kHz not muffled")
    expect(abs(db(goertzel(a.0[mid], 3500) / goertzel(voice[(mid.lowerBound - vs)..<(mid.upperBound - vs)], 3500))) < 0.5,
           "voice 3.5 kHz changed")
}

test("preview voice gain = speaker.py's Tone stage; glides on change; never over the ceiling") {
    expect(toneStage(0.1, gain: Float(pow(10, 6.0 / 20))) == Float(0.1) * Float(pow(10, 6.0 / 20)), "linear under the knee")
    expect(toneStage(0.5, gain: 1) == 0.5 && toneStage(1.5, gain: 1) == 1, "unity passes, clipped to 1")
    var peak: Float = 0
    for i in 0..<2000 { peak = max(peak, abs(toneStage(Float(i) / 1000 - 1, gain: Float(pow(10, 9.0 / 20))))) }
    expect(peak <= CEILING && peak > 0.85, "ceiling \(peak)")
    let clip = PreviewClip(id: "g", bgL: [], bgR: [], voice: [Float](repeating: 0.05, count: 48000), sr: SR)
    let L = UnsafeMutablePointer<Float>.allocate(capacity: 48000 * 4), R = UnsafeMutablePointer<Float>.allocate(capacity: 48000 * 4)
    L.initialize(repeating: 0, count: 48000 * 4); R.initialize(repeating: 0, count: 48000 * 4)
    clip.addVoice(L, R, clip.voiceStart + 24000, gain: 1, sr: SR)
    clip.addVoice(L + clip.voiceStart + 24000, R + clip.voiceStart + 24000, 24000, gain: 2, sr: SR)
    let s = clip.voiceStart + 24000
    expect(abs(L[s + 1] - 0.05) < 0.001 && abs(L[s + 20000] - 0.1) < 0.001, "glide \(L[s + 1]) -> \(L[s + 20000])")
    expect(zip((s..<(s + 2000)).dropFirst(), s..<(s + 2000)).allSatisfy { L[$0] >= L[$1] }, "monotonic glide")
    L.deallocate(); R.deallocate()
}

test("preview voice order = speaker.py's: Tone (output gain, knee) first, voice volume after it") {
    for (db, v) in [(9.0, 100), (9.0, 50), (6.0, 30), (-3.0, 70), (0.0, 50)] {
        var c = parseConfig(["output_gain_db": db])
        c.sound.voiceVolume = v
        let sh = shared(c)
        let g = Float(pow(10, db / 20)), level = Float(Double(v) / 100 * Double(v) / 100)
        expect(abs(Float(sh.toneGain) - g) < 1e-6 && abs(Float(sh.voiceLevel) - level) < 1e-7,
               "shared gains \(sh.toneGain) \(sh.voiceLevel) for \(db) dB, volume \(v)")
        let x = (0..<400).map { Float($0) / 200 - 1 }       // -1 ... +1, deep into the knee at +9 dB
        let clip = PreviewClip(id: "o", bgL: [], bgR: [], voice: x, sr: SR)
        let L = UnsafeMutablePointer<Float>.allocate(capacity: clip.total), R = UnsafeMutablePointer<Float>.allocate(capacity: clip.total)
        L.initialize(repeating: 0, count: clip.total); R.initialize(repeating: 0, count: clip.total)
        clip.addVoice(L, R, clip.total, gain: Float(sh.toneGain), level: Float(sh.voiceLevel), sr: SR)
        let worst = x.indices.map { abs(L[clip.voiceStart + $0] - toneStage(x[$0], gain: g) * level) }.max()!
        expect(worst == 0, "\(db) dB, volume \(v): after-Tone order off by \(worst)")
        if g * level > KNEE && level < 1 {     // the old order (volume inside Tone) differs where the knee bites
            let old = x.indices.map { abs(L[clip.voiceStart + $0] - toneStage(x[$0], gain: g * level)) }.max()!
            expect(old > 1e-3, "\(db) dB, volume \(v): indistinguishable from the old order (\(old))")
        }
        L.deallocate(); R.deallocate()
    }
}

test("preview: speaking follows the voice clip; the filter closes and opens around it") {
    let c = userConfig()
    let sh = shared(c)
    let slot = PreviewSlot()
    let clip = PreviewClip(id: "s", bgL: [Float](repeating: 0, count: Int(SR * 6)), bgR: [Float](repeating: 0, count: Int(SR * 6)),
                           voice: [Float](repeating: 0, count: Int(SR * 2)), sr: SR)
    slot.set(clip)
    let dsp = DSP(sr: SR, sh: sh, room: c.room)
    var amts: [(Double, Double)] = []
    var n = 0
    while !clip.finished && n < Int(SR * 10) {
        for i in 0..<512 { dsp.L[i] = 0; dsp.R[i] = 0 }
        sh.progress.complete(now: monotonicNow(), ducking: false)   // real speech off; only the clip closes it
        renderBuffer(dsp, slot, 512); n += 512
        amts.append((Double(n) / SR, sh.amt))
    }
    func amt(at t: Double) -> Double { amts.first { $0.0 >= t }?.1 ?? -1 }
    expect(amt(at: 1.9) == 0, "open before the voice \(amt(at: 1.9))")
    expect(amt(at: 3.5) > 0.95, "closed while the voice is out \(amt(at: 3.5))")
    expect(amt(at: 5.9) < 0.2, "easing back after \(amt(at: 5.9))")
    expect(clip.finished && abs(Double(n) / SR - 6) < 0.02, "ends with the background \(Double(n) / SR)")
}

test("preview output-device check: off the control loop, once per request, stall -> not elsewhere") {
    let lock = NSLock()
    var clock: UInt64 = 0, calls = 0
    let gate = DispatchSemaphore(value: 0)
    var stall = false
    let check = VoiceDeviceCheck(budget: 750, clock: { lock.lock(); defer { lock.unlock() }; return clock }) { device, out in
        lock.lock(); calls += 1; let wedge = stall; lock.unlock()
        if wedge { gate.wait() }
        return device == "airpods" && out != 7
    }
    func now() -> UInt64 { lock.lock(); defer { lock.unlock() }; return clock }
    func settle(_ key: VoiceDeviceCheck.Key) -> (VoiceDeviceCheck.Answer, String?) {
        for _ in 0..<200 {
            let r = check.check(key, now: now())
            if r.0 != .wait { return r }
            usleep(2000)
        }
        return (.wait, "never answered")
    }
    let a = VoiceDeviceCheck.Key(id: "a", device: "airpods", out: 3)
    expect(check.check(a, now: 0).0 == .wait, "first ask waits for the probe")
    expect(settle(a).0 == .decided(true), "airpods elsewhere than device 3")
    expect(check.check(a, now: 0).0 == .decided(true) && calls == 1, "answered once per request (\(calls) lookups)")
    let b = VoiceDeviceCheck.Key(id: "a", device: "airpods", out: 7)
    expect(settle(b).0 == .decided(false) && calls == 2, "output changed: asked again, not elsewhere (\(calls))")
    lock.lock(); stall = true; lock.unlock()
    let c = VoiceDeviceCheck.Key(id: "c", device: "airpods", out: 3)
    let t0 = monotonicNow()
    expect(check.check(c, now: 100).0 == .wait, "stalled lookup: still waiting inside the budget")
    let (late, note) = check.check(c, now: 850)
    expect(late == .decided(false) && note?.contains("timed out") == true, "past the budget: \(late) \(note ?? "-")")
    let d = VoiceDeviceCheck.Key(id: "d", device: "airpods", out: 3)
    let (busy, busyNote) = check.check(d, now: 900)
    expect(busy == .decided(false) && busyNote?.contains("still busy") == true && calls == 3,
           "no second lookup while the first is wedged: \(busy) \(busyNote ?? "-") (\(calls))")
    expect(monotonicNow() - t0 < 50_000_000, "the control loop never waited on the stalled lookup")
    lock.lock(); stall = false; clock = 2000; lock.unlock()
    gate.signal()
    let e = VoiceDeviceCheck.Key(id: "e", device: "airpods", out: 3)
    var after = VoiceDeviceCheck.Answer.wait            // "still busy" until the wedged worker has returned
    for _ in 0..<200 where after != .decided(true) { after = check.check(e, now: now()).0; usleep(2000) }
    expect(after == .decided(true) && calls == 4, "after the wedged lookup returns, a new one runs (\(after), \(calls))")
}

test("preview controller: once per id, stale, tap down, stop, done, output change, restart") {
    let slot = PreviewSlot()
    var loads = 0
    func make() -> PreviewController {
        PreviewController(slot: slot) { id, sr in
            loads += 1
            return PreviewClip(id: id, bgL: [0, 0], bgR: [0, 0], voice: [0], sr: sr)
        }
    }
    var p = make()
    let now = 5000.0
    let r = PreviewRequest(id: "a1", created: now)
    _ = p.step(request: r, now: now, engine: 0, sr: 0)
    expect(p.state["state"] as? String == "failed" && p.state["detail"] as? String == "tap_not_live", "tap down \(p.state)")
    _ = p.step(request: r, now: now + 0.1, engine: 1, sr: SR)
    expect(loads == 0, "same id not retried")
    _ = p.step(request: PreviewRequest(id: "b2", created: now - 10), now: now, engine: 1, sr: SR)
    expect(p.state["detail"] as? String == "stale", "stale \(p.state)")
    _ = p.step(request: PreviewRequest(id: "c3", created: now), now: now, engine: 1, sr: SR)
    expect(p.playing && slot.current?.id == "c3" && p.state["state"] as? String == "playing", "playing")
    _ = p.step(request: PreviewRequest(id: "c3", created: now), now: now + 0.1, engine: 2, sr: SR)
    expect(!p.playing && slot.current == nil && p.state["detail"] as? String == "output_changed", "output change \(p.state)")
    _ = p.step(request: PreviewRequest(id: "d4", created: now), now: now + 0.2, engine: 2, sr: SR)
    _ = p.step(request: nil, now: now + 0.3, engine: 2, sr: SR)
    expect(!p.playing && p.state["state"] as? String == "stopped", "removed file stops \(p.state)")
    _ = p.step(request: PreviewRequest(id: "e5", created: now), now: now + 0.4, engine: 2, sr: SR)
    slot.current?.finished = true
    _ = p.step(request: PreviewRequest(id: "e5", created: now), now: now + 0.5, engine: 2, sr: SR)
    expect(p.state["state"] as? String == "done" && slot.current == nil, "done \(p.state)")
    _ = p.step(request: PreviewRequest(id: "f6", created: now), now: now + 0.6, engine: 2, sr: SR)
    _ = p.step(request: PreviewRequest(id: "f6", created: now), now: now + 0.7, engine: 0, sr: 0)
    expect(p.state["detail"] as? String == "tap_not_live" && slot.current == nil, "tap lost mid-preview \(p.state)")
    // a restarted tap (launchd waits >= 10 s) sees the same request file and must not replay it
    p = make()
    let before = loads
    _ = p.step(request: PreviewRequest(id: "f6", created: now), now: now + 11, engine: 1, sr: SR)
    expect(loads == before && p.state["detail"] as? String == "stale", "no replay after restart \(p.state)")
    _ = p.step(request: PreviewRequest(id: "g7", created: now + 11), now: now + 11, engine: 1, sr: SR)
    _ = p.step(request: PreviewRequest(id: "h8", created: now + 11), now: now + 11.1, engine: 1, sr: SR)
    expect(slot.current?.id == "h8", "new id replaces")
    _ = p.step(request: PreviewRequest(id: "h8", created: now + 11), now: now + 11.2, engine: 1, sr: SR)
    expect(slot.current?.id == "h8" && p.playing, "same id keeps playing")
    // real speech wins: a playing Preview stops the moment she speaks; a new one is refused while she does
    _ = p.step(request: PreviewRequest(id: "h8", created: now + 11), now: now + 11.3, engine: 1, sr: SR, realSpeech: true)
    expect(!p.playing && slot.current == nil && p.state["detail"] as? String == "speech", "yields \(p.state)")
    _ = p.step(request: PreviewRequest(id: "i9", created: now + 11), now: now + 11.4, engine: 1, sr: SR, realSpeech: true)
    expect(!p.playing && p.state["state"] as? String == "failed" && p.state["detail"] as? String == "speech", "refused \(p.state)")
    // her voice would come out of another device than the tap's: refused, never played on the wrong one
    _ = p.step(request: PreviewRequest(id: "j10", created: now + 11), now: now + 11.5, engine: 1, sr: SR, voiceElsewhere: true)
    expect(!p.playing && p.state["detail"] as? String == "voice_device", "device \(p.state)")
}

test("preview request file: shape and id validation") {
    let d = tempDir()
    writeJSON(d + "/tap-preview.json", ["version": 1, "id": "AB-12", "created": 5.5])
    expect(readPreviewRequest(dir: d) == PreviewRequest(id: "AB-12", created: 5.5), "valid")
    for bad: [String: Any] in [["version": 1, "id": "../x", "created": 1], ["version": 1, "id": "", "created": 1],
                               ["version": 2, "id": "a", "created": 1], ["version": 1, "id": "a"],
                               ["version": 1, "id": String(repeating: "a", count: 65), "created": 1]] {
        writeJSON(d + "/tap-preview.json", bad)
        expect(readPreviewRequest(dir: d) == nil, "rejects \(bad)")
    }
}

test("clips: any rate/channels converted to the device rate; symlinks, long and missing refused") {
    let d = tempDir()
    try FileManager.default.createDirectory(atPath: d + "/sound-preview", withIntermediateDirectories: true)
    try writeWAV(d + "/sound-preview/voice.wav", [sine(440, 44100, sr: 44100)], sr: 44100, float: false)
    let (l, r) = music(Int(SR * 3), sr: SR)
    try writeWAV(d + "/sound-preview/background.wav", [l, r], sr: SR, float: true)
    for sr in [48000.0, 44100.0, 96000.0] {
        let clip = try loadPreviewClip(dir: d, id: "x", sr: sr)
        expect(abs(Double(clip.voiceCount) - sr) < sr * 0.01, "voice 1 s at \(sr): \(clip.voiceCount)")
        expect(abs(Double(clip.bgCount) - 3 * sr) < sr * 0.03, "background 3 s at \(sr): \(clip.bgCount)")
    }
    let bg = try readClip(d + "/sound-preview/background.wav", sr: SR)
    expect(bg.count == 2 && abs(bg[0][1000] - l[1000]) < 1e-6 && abs(bg[1][1000] - r[1000]) < 1e-6, "float stereo exact")
    try writeWAV(d + "/long.wav", [[Float](repeating: 0, count: Int(SR * 21))], sr: SR, float: true)
    expect((try? readClip(d + "/long.wav", sr: SR)) == nil, "over 20 s refused")
    try FileManager.default.removeItem(atPath: d + "/sound-preview/voice.wav")
    try FileManager.default.createSymbolicLink(atPath: d + "/sound-preview/voice.wav", withDestinationPath: d + "/long.wav")
    expect((try? loadPreviewClip(dir: d, id: "x", sr: SR)) == nil, "symlink refused")
    expect((try? readClip(d + "/none.wav", sr: SR)) == nil, "missing refused")
}

test("log append: owner-only new file; links, hard links and FIFOs at the path are refused, not written through") {
    let d = tempDir(), fm = FileManager.default
    let log = d + "/hearwire-tap.log", victim = d + "/victim"
    expect(appendToFile(log, Data("one\n".utf8)) && appendToFile(log, Data("two\n".utf8)), "appends")
    expect((try? String(contentsOfFile: log, encoding: .utf8)) == "one\ntwo\n", "both lines, in order")
    var st = stat()
    expect(lstat(log, &st) == 0 && st.st_mode & 0o777 == 0o600, "new log is owner-only")
    try "victim\n".write(toFile: victim, atomically: true, encoding: .utf8)
    try fm.removeItem(atPath: log)
    try fm.createSymbolicLink(atPath: log, withDestinationPath: victim)
    expect(!appendToFile(log, Data("x\n".utf8)), "symlink refused")
    try fm.removeItem(atPath: log)
    try fm.createSymbolicLink(atPath: log, withDestinationPath: d + "/created-through-link")
    expect(!appendToFile(log, Data("x\n".utf8)), "dangling symlink refused")
    expect(!fm.fileExists(atPath: d + "/created-through-link"), "nothing created at a dangling link's target")
    try fm.removeItem(atPath: log)
    try fm.linkItem(atPath: victim, toPath: log)
    expect(!appendToFile(log, Data("x\n".utf8)), "hard link refused")
    expect((try? String(contentsOfFile: victim, encoding: .utf8)) == "victim\n", "linked file untouched")
    try fm.removeItem(atPath: log)
    expect(mkfifo(log, 0o600) == 0, "fifo made")
    let t0 = Date()
    expect(!appendToFile(log, Data("x\n".utf8)) && Date().timeIntervalSince(t0) < 1, "FIFO refused without waiting")
}

test("heartbeat read: a link or FIFO at the path is ignored, never followed or waited on") {
    let d = tempDir(), fm = FileManager.default
    let heart = d + "/tap-heartbeat"
    writeJSON(d + "/elsewhere.json", ["pid": 1, "ts": 1, "live": true])
    try fm.createSymbolicLink(atPath: heart, withDestinationPath: d + "/elsewhere.json")
    expect(readObject(heart) == nil, "symlink not followed")
    try fm.removeItem(atPath: heart)
    expect(mkfifo(heart, 0o600) == 0, "fifo made")
    let t0 = Date()
    expect(readObject(heart) == nil && Date().timeIntervalSince(t0) < 1, "FIFO not waited on")
}

print("\(checks) checks, \(failures) failed")
exit(failures == 0 ? 0 : 1)
