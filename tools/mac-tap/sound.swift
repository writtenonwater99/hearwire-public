// hearwire-tap: configuration and the shared sound mix (pure: no Core Audio, unit-tested by
// tests/fixtures.swift).
//
// Layers, last wins:
//   config.json, config.local.json   the old keys (bgfx_*, duck_factor, output_gain_db)
//   sound-mix.json                   the mix, saved by Settings (the same file and keys as on Windows)
//   sound-mix.draft.json             Mac only: the unsaved mix while Settings is open, so a slider is heard
//                                    as it moves; ignored once `expires` (unix s) passes or lies > 30 s ahead
//
// Mix keys, integers, all optional; a missing key (or a missing file) keeps the old behaviour exactly:
//   voice_volume       10...100, Bella only. Gain (v/100)^2 on top of output_gain_db, so 100 is the
//                      machine's calibrated level (this Mac: +3 dB) and 50 is -12 dB under it.
//   background_level   0...100, the linear level of the other apps while she speaks. Replaces
//                      bgfx_gain_db x duck_factor with ONE reduction: duck = level/100, closed gain = 1,
//                      applied once on the existing 15 ms duck ramp.
//   muffle             0...100: 0 = Off (no low-pass), else cutoff 20 kHz -> 250 Hz, log-spaced.
//                      Replaces bgfx_cutoff_hz. Reverb (bgfx_diffuse/room) is unchanged.

import Foundation

let OPEN_HZ = 20000.0
let MUFFLE_FLOOR_HZ = 250.0
let SOUND_SAVED = "sound-mix.json"
let SOUND_DRAFT = "sound-mix.draft.json"
let DRAFT_MAX_LEASE = 30.0                                  // a draft claiming a longer lease is ignored
let VOICE_VOLUME_RANGE = 10...100

struct Config: Equatable {
    var configuredBgfx = false   // bgfx in config
    var stoppedByOwner = false   // tap-stop: the owner's saved off choice (see main.swift's offDetail)
    var bgfx: Bool { configuredBgfx && !stoppedByOwner }
    var cutoff = 600.0       // bgfx_cutoff_hz: closed
    var q = 0.8              // bgfx_q
    var gainDb = -2.0        // bgfx_gain_db: extra level while closed
    var attackMs = 180.0     // bgfx_attack_ms
    var releaseMs = 900.0    // bgfx_release_ms
    var diffuse = 0.0        // bgfx_diffuse 0..1
    var room = 0.78          // bgfx_room 0..0.9
    var duck = 0.35          // duck_factor (speaker.py default; config.json sets 0.4)
    var outputGainDb = 0.0   // output_gain_db: Bella's level in speaker.py
    var outputDevice = ""    // output_device: a name substring speaker.py plays on ("" = the default)
    var sound = SoundOverrides()
}

struct SoundOverrides: Equatable {
    var voiceVolume: Int? = nil
    var backgroundLevel: Int? = nil
    var muffle: Int? = nil
    var source = "config"    // config | saved | draft
}

/// What the IO thread is driven by, after the layers are resolved.
struct Targets: Equatable {
    var closedHz: Double
    var closedGain: Double   // linear
    var duck: Double         // linear
    var voiceGainDb: Double  // output_gain_db + voice volume, for status and the app
    var toneGainDb: Double   // output_gain_db alone: Tone's gain, before its knee
    var voiceLevel: Double   // linear (v/100)^2, applied after Tone as speaker.py's write path does
    /// Total level of the other apps while she speaks (closed gain x duck), for status and the app.
    var backgroundLevel: Double { closedGain * duck }
}

/// muffle 0...100 -> closed cutoff. 0 is exactly OPEN_HZ: the sweep then never closes (Off).
func muffleHz(_ m: Int) -> Double { OPEN_HZ * pow(MUFFLE_FLOOR_HZ / OPEN_HZ, Double(min(100, max(0, m))) / 100) }

/// The muffle a cutoff corresponds to, unrounded (the app shows the old config this way).
func muffleFor(hz: Double) -> Double { min(100, max(0, 100 * log(OPEN_HZ / max(1, hz)) / log(OPEN_HZ / MUFFLE_FLOOR_HZ))) }

/// voice_volume -> dB relative to output_gain_db: 20 log10((v/100)^2).
func voiceVolumeDb(_ v: Int) -> Double { 40 * log10(Double(min(100, max(10, v))) / 100) }

func targets(_ c: Config) -> Targets {
    let hz = c.sound.muffle.map(muffleHz) ?? c.cutoff
    let voice = c.outputGainDb + (c.sound.voiceVolume.map(voiceVolumeDb) ?? 0)
    let level = c.sound.voiceVolume.map { v -> Double in let x = Double(min(100, max(10, v))) / 100; return x * x } ?? 1
    if let bg = c.sound.backgroundLevel {
        return Targets(closedHz: hz, closedGain: 1.0, duck: Double(bg) / 100, voiceGainDb: voice,
                       toneGainDb: c.outputGainDb, voiceLevel: level)
    }
    return Targets(closedHz: hz, closedGain: pow(10, c.gainDb / 20), duck: c.duck, voiceGainDb: voice,
                   toneGainDb: c.outputGainDb, voiceLevel: level)
}

/// A finite JSON number. JSON true/false are refused (NSNumber 0 and 1 would otherwise pass as Bool).
func number(_ v: Any?) -> Double? {
    guard let n = v as? NSNumber, CFGetTypeID(n) != CFBooleanGetTypeID(), n.doubleValue.isFinite else { return nil }
    return n.doubleValue
}

func parseConfig(_ d: [String: Any]) -> Config {
    func num(_ k: String, _ def: Double) -> Double {
        guard let n = number(d[k]) else { return def }
        return n
    }
    var c = Config()
    c.configuredBgfx = (d["bgfx"] as? Bool) ?? false
    c.cutoff = max(40, num("bgfx_cutoff_hz", c.cutoff))
    c.q = max(0.1, num("bgfx_q", c.q))
    c.gainDb = num("bgfx_gain_db", c.gainDb)
    c.attackMs = max(1, num("bgfx_attack_ms", c.attackMs))
    c.releaseMs = max(1, num("bgfx_release_ms", c.releaseMs))
    c.diffuse = min(1, max(0, num("bgfx_diffuse", c.diffuse)))
    c.room = min(0.9, max(0, num("bgfx_room", c.room)))
    c.duck = min(1, max(0, num("duck_factor", c.duck)))
    c.outputGainDb = num("output_gain_db", c.outputGainDb)
    c.outputDevice = ((d["output_device"] as? String) ?? "").trimmingCharacters(in: .whitespaces).lowercased()
    return c
}

/// A small JSON object from a regular file (never follows a symlink), or nil.
func readObject(_ path: String, limit: Int = 65_536) -> [String: Any]? {
    let fd = open(path, O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC)
    guard fd >= 0 else { return nil }
    let h = FileHandle(fileDescriptor: fd, closeOnDealloc: true)
    var st = stat()
    guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG, st.st_size > 0, st.st_size <= limit,
          let data = try? h.read(upToCount: limit + 1), data.count <= limit,
          let j = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return nil }
    return j
}

/// Append to the tap's log. The folder may be shared with other writers, so the path is opened without
/// following a symlink, and only a regular file with one link that this user owns is written: a link,
/// hard link, FIFO or file planted there by someone else is refused instead of written through.
/// A new file is created owner-only.
@discardableResult
func appendToFile(_ path: String, _ data: Data) -> Bool {
    let fd = open(path, O_WRONLY | O_APPEND | O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC, 0o600)
    guard fd >= 0 else { return false }
    defer { close(fd) }
    var st = stat()
    guard fstat(fd, &st) == 0, (st.st_mode & S_IFMT) == S_IFREG, st.st_nlink == 1, st.st_uid == getuid() else {
        return false
    }
    return data.withUnsafeBytes { write(fd, $0.baseAddress, $0.count) } == data.count
}

/// One layer's mix keys: JSON numbers only (true/false are not), rounded to integers, clamped.
func soundValues(_ j: [String: Any]) -> (voice: Int?, level: Int?, muffle: Int?) {
    func int(_ k: String, _ r: ClosedRange<Int>) -> Int? {
        guard let v = number(j[k]), abs(v) < 1e9 else { return nil }
        return min(r.upperBound, max(r.lowerBound, Int(v.rounded())))
    }
    return (int("voice_volume", VOICE_VOLUME_RANGE), int("background_level", 0...100), int("muffle", 0...100))
}

func soundOverrides(dir: String, now: Double) -> SoundOverrides {
    var o = SoundOverrides()
    for (name, isDraft) in [(SOUND_SAVED, false), (SOUND_DRAFT, true)] {
        guard let j = readObject(dir + "/" + name) else { continue }
        if j["version"] != nil && number(j["version"]) != 1 { continue }
        if isDraft {
            guard let e = number(j["expires"]), e > now, e <= now + DRAFT_MAX_LEASE else { continue }
        }
        let v = soundValues(j)
        if v.voice == nil && v.level == nil && v.muffle == nil { continue }
        o.voiceVolume = v.voice ?? o.voiceVolume
        o.backgroundLevel = v.level ?? o.backgroundLevel
        o.muffle = v.muffle ?? o.muffle
        o.source = isDraft ? "draft" : "saved"
    }
    return o
}

func loadConfig(dir: String, now: Double = Date().timeIntervalSince1970) -> Config {
    var d: [String: Any] = [:]
    for name in ["config.json", "config.local.json"] {
        if let data = FileManager.default.contents(atPath: dir + "/" + name),
           let j = try? JSONSerialization.jsonObject(with: data) as? [String: Any] {
            d.merge(j) { _, new in new }
        }
    }
    var c = parseConfig(d)
    c.stoppedByOwner = access(dir + "/tap-stop", F_OK) == 0     // main.swift's STOP when dir is HERE
    c.sound = soundOverrides(dir: dir, now: now)
    return c
}

func describe(_ c: Config) -> String {
    let t = targets(c)
    return "cutoff=\(Int(c.cutoff))Hz q=\(c.q) gain=\(c.gainDb)dB attack=\(Int(c.attackMs))ms "
        + "release=\(Int(c.releaseMs))ms diffuse=\(c.diffuse) room=\(c.room) duck=\(c.duck)"
        + " | sound(\(c.sound.source)): closed=\(Int(t.closedHz))Hz level=\(String(format: "%.3f", t.backgroundLevel))"
        + " voice=\(String(format: "%+.1f", t.voiceGainDb))dB"
}
