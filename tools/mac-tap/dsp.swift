// hearwire-tap: the DSP (bgfx.py, sample by sample) and the Preview mixer. No Core Audio here: the
// fixture tests (tests/fixtures.swift) run exactly this code on synthetic buffers.

import Darwin
import Foundation

/// Values the control loop writes and the IO thread reads. Word-sized, so torn reads cannot happen.
/// Whether she is speaking is not a field here: the IO thread reads the control loop's audio lease
/// (ControlProgress, TapControl.swift), which expires on its own if the control loop stops completing ticks.
final class Shared {
    let progress: ControlProgress
    init(progress: ControlProgress) { self.progress = progress }

    var closedHz = 600.0
    var q = 0.8
    var closedGain = 1.0
    var attackMs = 180.0
    var releaseMs = 900.0
    var diffuse = 0.0
    var duck = 0.35
    // Preview's voice only (speaker.py applies the real ones), in speaker.py's order:
    var toneGain = 1.0       // linear output_gain_db, inside Tone (before its knee)
    var voiceLevel = 1.0     // linear voice volume, after Tone (speaker.py's _voice_level in the write path)
    // stats written by the IO thread
    var calls: UInt64 = 0
    var peakIn: Float = 0
    var peakOut: Float = 0
    var amt = 0.0
}

func apply(_ c: Config, _ sh: Shared) {
    let t = targets(c)
    sh.closedHz = t.closedHz
    sh.q = c.q
    sh.closedGain = t.closedGain
    sh.attackMs = c.attackMs
    sh.releaseMs = c.releaseMs
    sh.diffuse = c.diffuse
    sh.duck = t.duck
    sh.toneGain = pow(10, t.toneGainDb / 20)
    sh.voiceLevel = t.voiceLevel
}

/// Small Schroeder reverb: 4 feedback combs + 2 allpasses per channel, bgfx.py's Diffuser delays
/// (given at 48 kHz, scaled to the device rate), right channel slightly longer for width.
final class Diffuser {
    static let COMBS = [1557, 1617, 1491, 1422]
    static let ALLPASSES = [556, 641]
    static let SPREAD = 23
    let fb: Float
    let g: Float = 0.5
    var comb: [[UnsafeMutablePointer<Float>]] = []
    var combLen: [[Int]] = []
    var combIdx: [[Int]] = []
    var apX: [[UnsafeMutablePointer<Float>]] = []
    var apY: [[UnsafeMutablePointer<Float>]] = []
    var apLen: [[Int]] = []
    var apIdx: [[Int]] = []

    init(sr: Double, feedback: Double) {
        fb = Float(feedback)
        func scaled(_ d: Int, _ ch: Int) -> Int { max(1, Int(((Double(d + ch * Diffuser.SPREAD)) * sr / 48000).rounded())) }
        for ch in 0..<2 {
            let cl = Diffuser.COMBS.map { scaled($0, ch) }
            let al = Diffuser.ALLPASSES.map { scaled($0, ch) }
            combLen.append(cl); combIdx.append(cl.map { _ in 0 })
            apLen.append(al); apIdx.append(al.map { _ in 0 })
            comb.append(cl.map { Diffuser.zeros($0) })
            apX.append(al.map { Diffuser.zeros($0) })
            apY.append(al.map { Diffuser.zeros($0) })
        }
    }

    static func zeros(_ n: Int) -> UnsafeMutablePointer<Float> {
        let p = UnsafeMutablePointer<Float>.allocate(capacity: n)
        p.initialize(repeating: 0, count: n)
        return p
    }

    deinit {
        for ch in 0..<2 {
            comb[ch].forEach { $0.deallocate() }
            apX[ch].forEach { $0.deallocate() }
            apY[ch].forEach { $0.deallocate() }
        }
    }

    @inline(__always) func process(_ x: Float, _ ch: Int) -> Float {
        var acc: Float = 0
        for k in 0..<4 {                                   // y[n] = x[n] + fb * y[n-D]
            let i = combIdx[ch][k]
            let y = x + fb * comb[ch][k][i]
            comb[ch][k][i] = y
            combIdx[ch][k] = i + 1 == combLen[ch][k] ? 0 : i + 1
            acc += y
        }
        var s = acc / 4
        for k in 0..<2 {                                   // y[n] = -g x[n] + x[n-D] + g y[n-D]
            let i = apIdx[ch][k]
            let y = -g * s + apX[ch][k][i] + g * apY[ch][k][i]
            apX[ch][k][i] = s
            apY[ch][k][i] = y
            apIdx[ch][k] = i + 1 == apLen[ch][k] ? 0 : i + 1
            s = y
        }
        return s
    }
}

/// Low-pass sweep (two cascaded RBJ biquads, transposed direct form II like scipy's lfilter),
/// diffuse reverb, bgfx_gain_db while closed, and the duck_factor level -- all driven by `speaking`.
///
/// Live settings: the closed cutoff (log domain) and the closed gain glide to new values over ~60 ms, so
/// a slider moved while she speaks does not click. With unchanged settings the glide adds exactly zero,
/// so the output is bit-identical to the previous release (tests/fixtures.swift checks this).
final class DSP {
    let sr: Double
    let sh: Shared
    let diff: Diffuser
    var amt = 0.0
    var duckCur = 1.0
    var logHz: Double
    var gainCur: Double
    var b0 = 1.0, b1 = 0.0, b2 = 0.0, a1 = 0.0, a2 = 0.0
    var z = [Double](repeating: 0, count: 8)               // [stage][ch][z1,z2]
    static let SUB = 32                                     // glide/coefficient update every 32 frames
    static let GLIDE_S = 0.06

    init(sr: Double, sh: Shared, room: Double) {
        self.sr = sr
        self.sh = sh
        diff = Diffuser(sr: sr, feedback: room)
        logHz = log(sh.closedHz)
        gainCur = sh.closedGain
        coeffs(OPEN_HZ)
    }

    func coeffs(_ fcIn: Double) {
        let fc = min(fcIn, sr * 0.45)
        let w = 2 * Double.pi * fc / sr
        let c = cos(w), al = sin(w) / (2 * sh.q)
        let a0 = 1 + al
        b0 = (1 - c) / 2 / a0; b1 = (1 - c) / a0; b2 = b0
        a1 = -2 * c / a0; a2 = (1 - al) / a0
    }

    static let MAXF = 16384
    let L = UnsafeMutablePointer<Float>.allocate(capacity: DSP.MAXF)
    let R = UnsafeMutablePointer<Float>.allocate(capacity: DSP.MAXF)
    deinit { L.deallocate(); R.deallocate() }

    func process(_ frames: Int) { process(frames, speaking: sh.progress.ducking(now: monotonicNow())) }

    /// In place on L/R[0..<frames]. No allocation: runs on the IO thread.
    /// `speaking`: the control loop's audio lease (renderBuffer adds a playing Preview voice). When the
    /// control loop has not completed a tick within the lease, the filter opens on a short release.
    func process(_ frames: Int, speaking: Bool) {
        let now = monotonicNow()
        let goal = speaking ? 1.0 : 0.0
        let att = 1 - exp(-Double(DSP.SUB) / (sr * sh.attackMs / 1000))
        let releaseMs = sh.progress.stale(now: now, after: ControlProgress.audioLease) ? min(100, sh.releaseMs) : sh.releaseMs
        let rel = 1 - exp(-Double(DSP.SUB) / (sr * releaseMs / 1000))
        let glide = 1 - exp(-Double(DSP.SUB) / (sr * DSP.GLIDE_S))
        let duckGoal = speaking ? sh.duck : 1.0
        let duckK = 1 - exp(-1.0 / (sr * 0.015))           // ~15 ms: a volume change, not a click
        let logTarget = log(sh.closedHz), diffuse = sh.diffuse, gainTarget = sh.closedGain
        let logOpen = log(OPEN_HZ)
        var pin: Float = 0, pout: Float = 0
        var n = 0
        while n < frames {
            amt += (goal - amt) * (goal > amt ? att : rel)
            logHz += (logTarget - logHz) * glide
            gainCur += (gainTarget - gainCur) * glide
            let a = amt
            coeffs(exp(logOpen + a * (logHz - logOpen)))
            let dry = 1.0 - a * diffuse * 0.5, wetG = a * diffuse
            let lvl = 1.0 + a * (gainCur - 1.0)
            let end = min(frames, n + DSP.SUB)
            for i in n..<end {
                duckCur += (duckGoal - duckCur) * duckK
                for ch in 0..<2 {
                    let buf = ch == 0 ? L : R
                    let xf = buf[i]
                    pin = max(pin, abs(xf))
                    var y = Double(xf)
                    for s in 0..<2 {                        // two cascaded biquads (TDF-II)
                        let k = s * 4 + ch * 2
                        let o = b0 * y + z[k]
                        z[k] = b1 * y - a1 * o + z[k + 1]
                        z[k + 1] = b2 * y - a2 * o
                        y = o
                    }
                    let wet = Double(diff.process(Float(y), ch))   // always run: the tail is ready when it fades in
                    let v = Float((y * dry + wet * wetG) * lvl * duckCur)
                    buf[i] = v
                    pout = max(pout, abs(v))
                }
            }
            n = end
        }
        sh.amt = amt
        sh.peakIn = max(sh.peakIn, pin)
        sh.peakOut = max(sh.peakOut, pout)
        sh.calls &+= 1
    }
}

// ------------------------------------------------------------------ Bella's output stage (speaker.py Tone)

let CEILING = Float(10 ** (-1.0 / 20)).nextDown          // speaker.py: rounded down so float32 stays under it
let KNEE = Float(10 ** (-3.0 / 20))

infix operator **: MultiplicationPrecedence
func ** (a: Double, b: Double) -> Double { pow(a, b) }

/// speaker.py's Tone gain stage: unity passes through (clipped to +-1); any other gain is linear below
/// -3 dBFS and approaches -1 dBFS through a tanh knee.
@inline(__always) func toneStage(_ x: Float, gain: Float) -> Float {
    if gain == 1 { return min(1, max(-1, x)) }
    let y = x * gain
    let m = abs(y)
    if m <= KNEE { return y }
    let v = KNEE + (CEILING - KNEE) * Float(tanh(Double((m - KNEE) / (CEILING - KNEE))))
    return y < 0 ? -v : v
}

// ------------------------------------------------------------------ Preview

/// One Preview: a fixed background clip that goes through the DSP exactly like another app's audio,
/// and a voice clip that is added AFTER the DSP (the path Bella takes: never tapped) through speaker.py's
/// gain stage. `speaking` is on while the voice clip plays, as speaker.py's flag is while her audio is out.
/// Owned by the control loop; the IO thread only reads it while holding PreviewSlot's lock.
final class PreviewClip {
    let id: String
    let bgL: UnsafeMutablePointer<Float>, bgR: UnsafeMutablePointer<Float>
    let bgCount: Int
    let voice: UnsafeMutablePointer<Float>
    let voiceCount: Int
    let voiceStart: Int
    let total: Int
    var pos = 0                 // IO thread
    var finished = false        // IO thread
    var gainCur: Float = -1     // IO thread; -1 = take the first value without a glide
    var levelCur: Float = -1    // IO thread; the same for the voice volume

    static let VOICE_AT_S = 2.0

    init(id: String, bgL: [Float], bgR: [Float], voice: [Float], sr: Double) {
        self.id = id
        bgCount = min(bgL.count, bgR.count)
        self.bgL = .allocate(capacity: max(1, bgCount)); self.bgR = .allocate(capacity: max(1, bgCount))
        self.bgL.initialize(from: bgL, count: bgCount); self.bgR.initialize(from: bgR, count: bgCount)
        voiceCount = voice.count
        self.voice = .allocate(capacity: max(1, voiceCount))
        self.voice.initialize(from: voice, count: voiceCount)
        voiceStart = Int(PreviewClip.VOICE_AT_S * sr)
        total = max(bgCount, voiceStart + voiceCount)
    }

    deinit { bgL.deallocate(); bgR.deallocate(); voice.deallocate() }

    /// Whether the voice is out during the next `n` frames.
    func voiceActive(_ n: Int) -> Bool { pos + n > voiceStart && pos < voiceStart + voiceCount }

    /// Before the DSP: the background joins the tapped audio.
    func addBackground(_ L: UnsafeMutablePointer<Float>, _ R: UnsafeMutablePointer<Float>, _ n: Int) {
        guard !finished else { return }
        for i in 0..<n {
            let p = pos + i
            if p >= bgCount { break }
            L[i] += bgL[p]; R[i] += bgR[p]
        }
    }

    /// After the DSP: the voice in speaker.py's order, then advance: Tone's gain stage (output_gain_db,
    /// then the knee), then the voice volume (`level`), as speaker.py's write path applies it after Tone.
    /// `gain` and `level` glide per sample (~20 ms).
    func addVoice(_ L: UnsafeMutablePointer<Float>, _ R: UnsafeMutablePointer<Float>, _ n: Int,
                  gain: Float, level: Float = 1, sr: Double) {
        guard !finished else { return }
        if gainCur < 0 { gainCur = gain }
        if levelCur < 0 { levelCur = level }
        let k = Float(1 - exp(-1.0 / (sr * 0.02)))
        for i in 0..<n {
            if gainCur != gain { gainCur += (gain - gainCur) * k; if abs(gain - gainCur) < 1e-6 { gainCur = gain } }
            if levelCur != level { levelCur += (level - levelCur) * k; if abs(level - levelCur) < 1e-6 { levelCur = level } }
            let v = pos + i - voiceStart
            if v >= 0 && v < voiceCount {
                let y = toneStage(voice[v], gain: gainCur) * levelCur
                L[i] += y; R[i] += y
            }
        }
        pos += n
        if pos >= total { finished = true }
    }
}

/// The hand-off between the control loop and the IO thread. The IO thread only try-locks (it never
/// waits); the control loop holds the lock just long enough to swap the clip, so a clip is never freed
/// while the IO thread is using it.
final class PreviewSlot {
    private let lock: UnsafeMutablePointer<os_unfair_lock> = {
        let p = UnsafeMutablePointer<os_unfair_lock>.allocate(capacity: 1)
        p.initialize(to: os_unfair_lock())
        return p
    }()
    private var clip: PreviewClip? = nil

    /// Control loop: install (or clear) the clip; returns the previous one (freed by the caller's thread).
    @discardableResult func set(_ c: PreviewClip?) -> PreviewClip? {
        os_unfair_lock_lock(lock)
        let old = clip
        clip = c
        os_unfair_lock_unlock(lock)
        return old
    }

    /// IO thread: run `body` with the current clip if the lock is free; skip Preview for this buffer otherwise.
    @inline(__always) func withClip(_ body: (PreviewClip?) -> Void) {
        if os_unfair_lock_trylock(lock) {
            body(clip.flatMap { $0.finished ? nil : $0 })
            os_unfair_lock_unlock(lock)
        } else {
            body(nil)
        }
    }

    /// Control loop: peek without holding the lock past the read.
    var current: PreviewClip? {
        os_unfair_lock_lock(lock)
        defer { os_unfair_lock_unlock(lock) }
        return clip
    }
}

/// One IO buffer, as Engine's IOProc runs it: tapped audio in L/R[0..<n] -> Preview background ->
/// DSP -> Preview voice. Shared by the IOProc and the fixture tests.
@inline(__always) func renderBuffer(_ dsp: DSP, _ slot: PreviewSlot, _ n: Int) {
    slot.withClip { clip in
        var speaking = dsp.sh.progress.ducking(now: monotonicNow())
        if let c = clip {
            c.addBackground(dsp.L, dsp.R, n)
            speaking = speaking || c.voiceActive(n)
        }
        dsp.process(n, speaking: speaking)
        clip?.addVoice(dsp.L, dsp.R, n, gain: Float(dsp.sh.toneGain), level: Float(dsp.sh.voiceLevel), sr: dsp.sr)
    }
}
