import Darwin
import Foundation

final class FixtureClock {
    private let lock = NSLock()
    private var now: UInt64

    init(_ now: UInt64) { self.now = now }

    func set(_ now: UInt64) {
        lock.lock()
        self.now = now
        lock.unlock()
    }

    func read() -> UInt64 {
        lock.lock()
        defer { lock.unlock() }
        return now
    }
}

@main
enum TapLivenessFixture {
    static func waitForBinding(_ discovery: SpeakerDiscovery, at now: UInt64, _ binding: SpeakerBinding) {
        let deadline = monotonicNow() + 4_000_000_000
        repeat {
            if discovery.poll(now: now) == binding { return }
            Thread.sleep(forTimeInterval: 0.005)
        } while monotonicNow() < deadline
        fatalError("expected speaker \(binding) at \(now)")
    }

    static func checkLateCollectionAndFileGrace() {
        let base: UInt64 = 1_000_000_000_000
        let second = base + 1_000_000_000
        let third = second + 1_000_000_000
        let clock = FixtureClock(base)
        let finished = DispatchSemaphore(value: 0)
        let blocked = DispatchSemaphore(value: 0)
        let resume = DispatchSemaphore(value: 0)
        let first = SpeakerBinding(pid: 101, object: 1101)
        let next = SpeakerBinding(pid: 202, object: 1202)
        let discovery = SpeakerDiscovery(clock: {
            let time = clock.read()
            finished.signal()
            return time
        }, fromFile: { deadline in
            if deadline == third + 750_000_000 {
                blocked.signal()
                resume.wait()
            }
            return deadline < second ? first : next
        }, fallback: { _ in fatalError("a PID-file timeout must not start the table scan") })

        waitForBinding(discovery, at: base, first)
        precondition(finished.wait(timeout: .now()) == .success)
        clock.set(second)
        precondition(discovery.poll(now: second) == first)
        precondition(finished.wait(timeout: .now() + .seconds(4)) == .success)
        let collected = second + 800_000_000
        clock.set(collected)
        // The worker finished promptly. Take its answer despite a slow control tick.
        waitForBinding(discovery, at: collected, next)

        clock.set(third)
        precondition(discovery.poll(now: third) == next)
        precondition(blocked.wait(timeout: .now() + .seconds(4)) == .success)
        let expired = third + 750_000_000
        clock.set(expired)
        precondition(discovery.poll(now: expired) == next)
        let graceEnd = expired + 2_000_000_000
        clock.set(graceEnd - 1)
        precondition(discovery.poll(now: graceEnd - 1) == next)
        clock.set(graceEnd)
        precondition(discovery.poll(now: graceEnd) == nil)
        resume.signal()
        precondition(finished.wait(timeout: .now() + .seconds(4)) == .success)
    }

    static func checkScanBackoff(_ pidFile: URL) throws {
        let second: UInt64 = 1_000_000_000
        let budget: UInt64 = 750_000_000
        let base = 1_000 * second
        let clock = FixtureClock(base)
        let times: [UInt64] = [0, 1, 3, 8, 13, 15]
        var scans = 0 // Accessed only by the fallback worker.
        let discovery = SpeakerDiscovery(budget: budget, clock: clock.read, fromFile: { _ in
            speakerPID(at: pidFile.path).map { SpeakerBinding(pid: $0, object: UInt32($0)) }
        }, fallback: { deadline in
            precondition(scans < times.count && deadline == base + times[scans] * second + budget)
            scans += 1
            return SpeakerBinding(pid: 100 + Int32(scans), object: 100 + UInt32(scans))
        })

        for (index, time) in times.dropLast().enumerated() {
            let now = base + time * second
            if index > 0 {
                clock.set(now - 1)
                precondition(discovery.poll(now: now - 1)?.pid == 100 + Int32(index))
            }
            clock.set(now)
            let pid = 101 + Int32(index)
            waitForBinding(discovery, at: now, SpeakerBinding(pid: pid, object: UInt32(pid)))
        }

        try "220".write(to: pidFile, atomically: true, encoding: .utf8)
        clock.set(base + 14 * second)
        waitForBinding(discovery, at: base + 14 * second, SpeakerBinding(pid: 220, object: 220))
        try FileManager.default.removeItem(at: pidFile)
        clock.set(base + 15 * second)
        waitForBinding(discovery, at: base + 15 * second, SpeakerBinding(pid: 106, object: 106))
    }

    static func main() throws {
        if CommandLine.arguments[1] == "--stall" {
            let stopPath = CommandLine.arguments[2]
            let progress = ControlProgress()
            progress.complete(now: monotonicNow(), ducking: true)
            let watchdog = controlWatchdog(progress, after: ControlProgress.audioLease + 100_000_000,
                                           every: .milliseconds(10)) {
                if progress.ducking(now: monotonicNow()) { _exit(74) }
                _exit(watchdogExitStatus(quitting: CommandLine.arguments.contains("--quit"), stopPath: stopPath))
            }
            withExtendedLifetime(watchdog) { Thread.sleep(forTimeInterval: 5) }
            fatalError("watchdog did not exit after the main thread stopped advancing")
        }

        let root = URL(fileURLWithPath: CommandLine.arguments[1])
        let pidFile = root.appendingPathComponent("speaker.pid")
        let heartbeat = root.appendingPathComponent("tap-heartbeat")
        let scanStarted = DispatchSemaphore(value: 0)
        let resumeScan = DispatchSemaphore(value: 0)
        let scanFinished = DispatchSemaphore(value: 0)
        let budget: UInt64 = 1_000_000_000
        let discovery = SpeakerDiscovery(interval: 20_000_000, budget: budget, fromFile: { _ in
            speakerPID(at: pidFile.path).map { SpeakerBinding(pid: $0, object: UInt32($0) + 1000) }
        }, fallback: { _ in
            scanStarted.signal()
            resumeScan.wait()
            scanFinished.signal()
            return SpeakerBinding(pid: 101, object: 1101)
        })
        let progress = ControlProgress()
        var lastExclusions: [UInt32] = []
        var beats: UInt64 = 0

        func step() throws {
            let binding = discovery.poll(now: monotonicNow())
            lastExclusions = excludedProcesses(tap: 10, speaker: binding)
            beats += 1
            try String(beats).write(to: heartbeat, atomically: true, encoding: .utf8)
            progress.complete(now: monotonicNow(), ducking: binding != nil)
        }

        func until(_ condition: () -> Bool) throws {
            let deadline = monotonicNow() + 6_000_000_000
            repeat {
                try step()
                if condition() { return }
                Thread.sleep(forTimeInterval: 0.005)
            } while monotonicNow() < deadline
            fatalError("control loop did not reach fixture state, exclusions \(lastExclusions)")
        }

        try "101".write(to: pidFile, atomically: true, encoding: .utf8)
        try until { lastExclusions == [10, 1101] }
        precondition(scanStarted.wait(timeout: .now()) == .timedOut)

        try FileManager.default.removeItem(at: pidFile)
        try until { lastExclusions == [10] && scanStarted.wait(timeout: .now()) == .success }
        precondition(!progress.ducking(now: monotonicNow()))
        let oldBeat = beats
        let expires = monotonicNow() + budget
        try until { beats >= oldBeat + 10 && monotonicNow() >= expires }
        let written = try String(contentsOf: heartbeat, encoding: .utf8)
        precondition(UInt64(written) == beats && beats > oldBeat && lastExclusions == [10])
        precondition(scanStarted.wait(timeout: .now()) == .timedOut) // One wedged worker, zero queued scans.

        try "202\n".write(to: pidFile, atomically: true, encoding: .utf8)
        try until { lastExclusions == [10, 1202] }
        try FileManager.default.removeItem(at: pidFile)
        try until { lastExclusions == [10] }
        // The nine-minute case is compressed here. Discard its old result even with no current PID.
        resumeScan.signal()
        precondition(scanFinished.wait(timeout: .now() + .seconds(2)) == .success)
        let afterCompletion = beats + 10
        try until {
            precondition(lastExclusions == [10])
            return beats >= afterCompletion
        }
        try "303".write(to: pidFile, atomically: true, encoding: .utf8)
        try until { lastExclusions == [10, 1303] }

        checkLateCollectionAndFileGrace()
        try checkScanBackoff(root.appendingPathComponent("scan-speaker.pid"))
        let script = "/path with space/speaker.py"
        precondition(speakerCommandMatches(["python", script, "run"], script: script))
        precondition(!speakerCommandMatches(["python", "/other/speaker.py", "run"], script: script))
        precondition(!speakerCommandMatches(["python", script, "restart"], script: script))

        let now = monotonicNow()
        progress.complete(now: now, ducking: true)
        precondition(progress.ducking(now: now + 500_000_000))
        precondition(progress.ducking(now: now + 1_499_999_999))
        precondition(!progress.ducking(now: now + 1_500_000_000))

        var sizes = 0, fetches = 0
        let table = sysctlValues(initial: UInt32(0), headroom: 1, maxBytes: 32) { buffer, size in
            guard let buffer else {
                sizes += 1
                size = sizes == 1 ? 4 : 12
                return 0
            }
            fetches += 1
            precondition(size == (fetches == 1 ? 8 : 16))
            if fetches == 1 { return ENOMEM }
            buffer.storeBytes(of: UInt32(42), as: UInt32.self)
            size = 4
            return 0
        }
        precondition(sizes == 2 && fetches == 2 && table == [42])
        var attempts = 0
        let cannotFit = sysctlValues(initial: UInt32(0), maxBytes: 32) { buffer, size in
            if buffer == nil { size = 4; return 0 }
            attempts += 1
            return ENOMEM
        }
        precondition(cannotFit == nil && attempts == 3)
        let expired = sysctlValues(initial: UInt32(0), maxBytes: 32, deadline: 0) { _, _ in
            fatalError("expired probes should not make another syscall")
        }
        precondition(expired == nil)
    }
}
