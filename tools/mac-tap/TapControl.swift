import Darwin
import Foundation

func monotonicNow() -> UInt64 { DispatchTime.now().uptimeNanoseconds }

final class ControlProgress {
    static let audioLease: UInt64 = 1_500_000_000
    private let progress: OpaquePointer

    init(now: UInt64 = monotonicNow()) {
        progress = tap_progress_create(now)!
    }

    deinit { tap_progress_destroy(progress) }

    func complete(now: UInt64, ducking: Bool) {
        tap_progress_complete(progress, now, ducking ? now + Self.audioLease : 0)
    }

    func stale(now: UInt64, after: UInt64) -> Bool {
        let last = tap_progress_last(progress)
        return now >= last && now - last >= after
    }

    func ducking(now: UInt64) -> Bool {
        now < tap_progress_duck_until(progress)
    }
}

func controlWatchdog(_ progress: ControlProgress, after timeout: UInt64 = 5_000_000_000,
                     every interval: DispatchTimeInterval = .milliseconds(250),
                     stalled: @escaping () -> Void) -> DispatchSourceTimer {
    let queue = DispatchQueue(label: "hearwire.tap.watchdog", qos: .userInitiated)
    let timer = DispatchSource.makeTimerSource(queue: queue)
    timer.schedule(deadline: .now() + interval, repeating: interval)
    timer.setEventHandler {
        if progress.stale(now: monotonicNow(), after: timeout) { stalled() }
    }
    timer.resume()
    return timer
}

func watchdogExitStatus(quitting: Bool, stopPath: String) -> Int32 {
    quitting || access(stopPath, F_OK) == 0 ? 0 : 1
}

enum ProbeResult<Value> {
    case pending, expired, ready(Value)
}

/// Only the control thread starts and polls a probe. A wedged syscall can occupy
/// its worker indefinitely. Its result expires and no further work is enqueued
/// on that worker until it actually returns.
final class BackgroundProbe<Value> {
    private let queue: DispatchQueue
    private let lock = NSLock()
    private let clock: () -> UInt64
    private var started: UInt64?
    private var result: (value: Value, finished: UInt64)?

    init(_ name: String, clock: @escaping () -> UInt64 = monotonicNow) {
        queue = DispatchQueue(label: "hearwire.tap." + name, qos: .utility)
        self.clock = clock
    }

    @discardableResult
    func start(now: UInt64, _ work: @escaping () -> Value) -> Bool {
        guard started == nil else { return false }
        started = now
        queue.async { [self] in
            let value = work()
            let finished = clock()
            lock.lock()
            result = (value, finished)
            lock.unlock()
        }
        return true
    }

    func poll(now: UInt64, budget: UInt64) -> ProbeResult<Value> {
        guard let start = started else { return .pending }
        let deadline = start + budget
        if lock.try() {
            let completed = result
            result = nil
            lock.unlock()
            if let completed {
                started = nil
                return completed.finished >= deadline ? .expired : .ready(completed.value)
            }
        }
        return now >= deadline ? .expired : .pending
    }
}

struct SpeakerBinding: Equatable {
    let pid: pid_t
    let object: UInt32
}

func speakerPID(at path: String) -> pid_t? {
    guard let text = try? String(contentsOfFile: path, encoding: .utf8),
          let first = text.split(whereSeparator: { $0.isWhitespace }).first,
          let pid = pid_t(first), pid > 0 else { return nil }
    return pid
}

func speakerCommandMatches(_ args: [String], script: String) -> Bool {
    args.count >= 3 && args[args.count - 2] == script && args.last == "run"
}

final class SpeakerDiscovery {
    private let file: BackgroundProbe<SpeakerBinding?>
    private let scan: BackgroundProbe<SpeakerBinding?>
    private let fromFile: (UInt64) -> SpeakerBinding?
    private let fallback: (UInt64) -> SpeakerBinding?
    private let interval: UInt64
    private let budget: UInt64
    private let bindingGrace: UInt64 = 2_000_000_000
    private var nextFile: UInt64 = 0, nextScan: UInt64 = 0
    private var scanDelay: UInt64
    private var fileMissing = false, scanCurrent = false
    private var retainUntil: UInt64?
    private var primary: SpeakerBinding?, scanned: SpeakerBinding?

    init(interval: UInt64 = 1_000_000_000, budget: UInt64 = 750_000_000,
         clock: @escaping () -> UInt64 = monotonicNow,
         fromFile: @escaping (UInt64) -> SpeakerBinding?, fallback: @escaping (UInt64) -> SpeakerBinding?) {
        file = BackgroundProbe("speaker-pid", clock: clock)
        scan = BackgroundProbe("speaker-scan", clock: clock)
        self.interval = interval
        scanDelay = interval
        self.budget = budget
        self.fromFile = fromFile
        self.fallback = fallback
    }

    func poll(now: UInt64) -> SpeakerBinding? {
        let deadline = now + budget
        switch file.poll(now: now, budget: budget) {
        case .ready(let value):
            primary = value
            retainUntil = nil
            fileMissing = value == nil
            if !fileMissing {
                scanned = nil
                scanCurrent = false
                nextScan = 0
                scanDelay = interval
            }
        case .expired:
            // A timeout says nothing about whether the last speaker is gone.
            fileMissing = false
            scanCurrent = false
            if retainUntil == nil { retainUntil = now + bindingGrace }
        case .pending: break
        }
        if let retainUntil, now >= retainUntil {
            primary = nil
            scanned = nil
        }
        if now >= nextFile, file.start(now: now, { [work = fromFile] in work(deadline) }) {
            nextFile = now + interval
        }

        switch scan.poll(now: now, budget: budget) {
        case .ready(let value): scanned = scanCurrent && fileMissing ? value : nil
        case .expired: scanned = nil
        case .pending: break
        }
        if fileMissing && now >= nextScan,
           scan.start(now: now, { [work = fallback] in work(deadline) }) {
            scanCurrent = true
            nextScan = now + scanDelay
            scanDelay = scanDelay == interval ? 2 * interval : 5 * interval
        }
        return primary ?? scanned
    }
}

func excludedProcesses(tap: UInt32, speaker: SpeakerBinding?) -> [UInt32] {
    [tap, speaker?.object ?? 0].filter { $0 != 0 }
}

/// Measure the current size again after ENOMEM. The kernel process table can grow
/// between calls. The capacity passed to the fetch is the actual typed allocation.
func sysctlValues<T>(initial: T, headroom: Int = 0, maxBytes: Int, deadline: UInt64 = .max,
                     read: (UnsafeMutableRawPointer?, inout Int) -> Int32) -> [T]? {
    let stride = MemoryLayout<T>.stride
    for _ in 0..<3 {
        var size = 0
        guard monotonicNow() < deadline, read(nil, &size) == 0,
              monotonicNow() < deadline, size > 0, size <= maxBytes else { return nil }
        let count = min(maxBytes / stride, (size + stride - 1) / stride + headroom)
        let capacity = count * stride
        guard capacity >= size else { return nil }
        var storage = [T](repeating: initial, count: count)
        guard monotonicNow() < deadline else { return nil }
        size = capacity
        let error = storage.withUnsafeMutableBufferPointer { buffer in
            read(UnsafeMutableRawPointer(buffer.baseAddress!), &size)
        }
        if error == ENOMEM { continue }
        guard monotonicNow() < deadline, error == 0, size >= 0, size <= capacity, size % stride == 0 else { return nil }
        return Array(storage.prefix(size / stride))
    }
    return nil
}
