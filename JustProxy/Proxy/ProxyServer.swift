import Darwin
import Foundation
import Network

enum ProcessFileLimits {
    static func raiseSoftLimit(preferred: Int = 2048) -> Int {
        var limit = rlimit()
        guard getrlimit(RLIMIT_NOFILE, &limit) == 0 else { return 256 }
        let hardLimit = min(limit.rlim_max, rlim_t(OPEN_MAX))
        let desired = min(rlim_t(preferred), hardLimit)
        if limit.rlim_cur < desired {
            for candidate in [desired, min(rlim_t(1024), hardLimit), min(rlim_t(512), hardLimit)]
                where candidate > limit.rlim_cur
            {
                var updated = limit
                updated.rlim_cur = candidate
                if setrlimit(RLIMIT_NOFILE, &updated) == 0 {
                    limit = updated
                    break
                }
            }
        }
        return Int(min(limit.rlim_cur, rlim_t(Int.max)))
    }

    static func recommendedMaxPeers(fileDescriptorLimit: Int) -> Int {
        // Each peer holds up to two sockets plus headroom for listener, DNS, and system descriptors.
        let reserve = min(96, fileDescriptorLimit / 4)
        let budget = max(1, (fileDescriptorLimit - reserve) / 3)
        return min(512, budget)
    }
}

struct ProxyTraffic: Equatable, Sendable {
    struct Connection: Identifiable, Equatable, Sendable {
        let id: UUID
        let method: String
        let host: String
        let port: UInt16
        var bytes: Int64 = 0
    }

    var uploaded: Int64 = 0
    var downloaded: Int64 = 0
    var connections: [Connection] = []
}

// Only start(), stop(), validateListener(), and markSuspended() cross into this object from another queue.
final class ProxyServer: @unchecked Sendable {
    struct Configuration: Sendable {
        var maxPeers: Int? = nil
        var evictableIdleAge: Duration = .seconds(10)
        var timeouts = ProxyConnection.Timeouts()
        var suspensionGap: Duration = .seconds(15)
    }

    enum Event: Sendable {
        case ready(UInt16)
        case recovering
        case traffic(ProxyTraffic)
        case stopped(ProxyTraffic, failure: String?)
    }

    private let address: NWEndpoint.Host
    private let interface: String?
    private let port: UInt16
    private let configuration: Configuration
    private let maxPeers: Int
    private let report: @Sendable (Event) -> Void
    private let queue = DispatchQueue(
        label: "JustProxy.listener",
        qos: .userInitiated,
        autoreleaseFrequency: .workItem
    )
    private var listener: NWListener?
    private var boundPort: UInt16?
    private var timer: DispatchSourceTimer?
    private var pendingRebind: UUID?
    private var peers: [UUID: ProxyConnection] = [:]
    private var traffic = ProxyTraffic()
    private var trafficChanged = false
    private var suspendedAt: ContinuousClock.Instant?
    private var rebinding = false
    private var rebindAttempts = 0
    private var lastTick = ContinuousClock.now
    private var stopped = false

    init(
        address: NWEndpoint.Host,
        interface: String? = nil,
        port: UInt16,
        configuration: Configuration = .init(),
        report: @escaping @Sendable (Event) -> Void
    ) {
        self.address = address
        self.interface = interface
        self.port = port
        self.configuration = configuration
        let fdLimit = ProcessFileLimits.raiseSoftLimit()
        self.maxPeers = max(1, configuration.maxPeers ?? ProcessFileLimits.recommendedMaxPeers(fileDescriptorLimit: fdLimit))
        self.report = report
    }

    func start() {
        queue.async { self.listen(targetPort: self.port) }
    }

    func stop() {
        queue.async { self.finish(failure: nil) }
    }

    func markSuspended() {
        let now = ContinuousClock.now
        queue.async {
            guard !self.stopped else { return }
            self.suspendedAt = now
        }
    }

    func validateListener() {
        queue.async {
            guard !self.stopped else { return }
            guard self.addressIsAssigned else {
                self.finish(failure: String(localized: "The current network address is no longer available."))
                return
            }
            if self.suspendedAt != nil {
                self.recoverListener()
                return
            }
            if self.rebinding { return }
            guard let listener = self.listener else {
                if self.boundPort != nil {
                    self.recoverListener()
                }
                return
            }
            switch listener.state {
            case .ready:
                if let port = listener.port { self.report(.ready(port.rawValue)) }
            case .setup:
                break
            default:
                if self.boundPort != nil {
                    self.recoverListener()
                } else {
                    self.finish(failure: String(localized: "The proxy listener has stopped. Start the proxy again."))
                }
            }
        }
    }

    private func listen(targetPort: UInt16) {
        guard !stopped, listener == nil, let port = NWEndpoint.Port(rawValue: targetPort) else { return }
        let listenAddress: NWEndpoint.Host
        if let interface {
            let scopedAddress = NWEndpoint.Host("\(address)%\(interface)")
            guard addressIsAssigned, scopedAddress.interface?.name == interface else {
                finish(failure: String(localized: "The selected listening address is no longer available."))
                return
            }
            listenAddress = scopedAddress
        } else {
            listenAddress = address
        }
        do {
            let parameters = NWParameters.proxyTCP(allowLocalEndpointReuse: true)
            parameters.requiredInterface = listenAddress.interface
            parameters.requiredLocalEndpoint = .hostPort(host: listenAddress, port: port)
            discardSuspendedPeers()
            let listener = try NWListener(using: parameters)
            self.listener = listener
            listener.newConnectionHandler = { [weak self, weak listener] client in
                guard let self, let listener, self.listener === listener else {
                    client.cancel()
                    return
                }
                self.accept(client)
            }
            listener.stateUpdateHandler = { [weak self, weak listener] state in
                guard let self, let listener, self.listener === listener, !self.stopped else { return }
                switch state {
                case .ready:
                    guard let port = listener.port else {
                        self.finish(failure: String(localized: "The proxy port could not be determined."))
                        return
                    }
                    self.boundPort = port.rawValue
                    self.lastTick = .now
                    self.rebinding = false
                    self.rebindAttempts = 0
                    self.pendingRebind = nil
                    self.startTimer()
                    if self.suspendedAt != nil {
                        self.recoverListener()
                        return
                    }
                    self.report(.ready(port.rawValue))
                case .failed(let error), .waiting(let error):
                    self.handleListenerFailure(
                        String(localized: "Proxy listener failed (\(error.localizedDescription))")
                    )
                case .cancelled:
                    self.handleListenerFailure(
                        String(localized: "The proxy listener has stopped. Start the proxy again.")
                    )
                default:
                    break
                }
            }
            listener.start(queue: queue)
        } catch {
            handleListenerFailure(String(localized: "Proxy listener failed (\(error.localizedDescription))"))
        }
    }

    private func handleListenerFailure(_ message: String) {
        if boundPort != nil, rebindAttempts < 3, addressIsAssigned {
            if let failedListener = listener {
                failedListener.newConnectionHandler = nil
                failedListener.stateUpdateHandler = nil
                failedListener.cancel()
                listener = nil
            }
            beginRecovery()
            rebindAttempts += 1
            let delayMs = 250 * (1 << (rebindAttempts - 1))
            scheduleRebind(after: delayMs)
        } else {
            finish(failure: message)
        }
    }

    private func beginRecovery() {
        guard !rebinding else { return }
        rebinding = true
        lastTick = .now
        if boundPort != nil { report(.recovering) }
    }

    private func discardSuspendedPeers() {
        guard let suspendedAt else { return }
        self.suspendedAt = nil
        // Background task expiration alone does not imply that every socket went stale.
        for peer in Array(peers.values) where !peer.hasActivity(after: suspendedAt) { peer.finish() }
    }

    private func recoverListener() {
        guard !stopped else { return }
        guard addressIsAssigned else {
            finish(failure: String(localized: "The current network address is no longer available. Start the proxy again."))
            return
        }
        discardSuspendedPeers()
        guard !rebinding else { return }
        beginRecovery()
        rebindAttempts = 0
        if let oldListener = listener {
            listener = nil
            scheduleRebind(after: 250, cancelling: oldListener)
        } else {
            listen(targetPort: boundPort ?? port)
        }
    }

    private func scheduleRebind(after milliseconds: Int, cancelling oldListener: NWListener? = nil) {
        let id = UUID()
        pendingRebind = id
        // Cancellation and the fallback deadline may race. Only the current attempt can win.
        let resume: @Sendable () -> Void = { [weak self] in
            guard let self, !self.stopped, self.pendingRebind == id else { return }
            self.pendingRebind = nil
            self.listen(targetPort: self.boundPort ?? self.port)
        }
        if let oldListener {
            oldListener.newConnectionHandler = nil
            oldListener.stateUpdateHandler = { state in
                if case .cancelled = state { resume() }
            }
            oldListener.cancel()
        }
        queue.asyncAfter(deadline: .now() + .milliseconds(milliseconds), execute: resume)
    }

    private func accept(_ client: NWConnection) {
        guard !stopped, let port = listener?.port?.rawValue else {
            client.cancel()
            return
        }
        if peers.count >= maxPeers, !evictIdlePeer(at: .now) {
            client.cancel()
            return
        }
        let id = UUID()
        let peer = ProxyConnection(
            client: client, queue: queue, listenAddress: address, listenPort: port,
            timeouts: configuration.timeouts,
            connected: { [weak self] request in
                self?.record(id: id, request: request)
            },
            transferred: { [weak self] direction, count in
                self?.record(id: id, direction: direction, count: count)
            },
            completed: { [weak self] in
                self?.peers.removeValue(forKey: id)
            }
        )
        peers[id] = peer
        peer.start()
    }

    private func evictIdlePeer(at now: ContinuousClock.Instant) -> Bool {
        for peer in Array(peers.values) { peer.expireIfIdle(at: now) }
        if peers.count < maxPeers { return true }

        let halfClosedGrace = min(configuration.evictableIdleAge, .seconds(2))
        let idle = peers.values.filter(\.canEvictWhenIdle)
        let candidate =
            idle
            .filter { $0.isHalfClosed && $0.idleDuration(at: now) >= halfClosedGrace }
            .max { $0.idleDuration(at: now) < $1.idleDuration(at: now) }
            ?? idle
            .filter { $0.idleDuration(at: now) >= configuration.evictableIdleAge }
            .max { $0.idleDuration(at: now) < $1.idleDuration(at: now) }

        guard let victim = candidate else { return false }
        victim.finish()
        return peers.count < maxPeers
    }

    private func record(id: UUID, request: HTTPProxyRequest) {
        traffic.connections.insert(.init(id: id, method: request.method, host: request.host, port: request.port), at: 0)
        if traffic.connections.count > 50 { traffic.connections.removeLast() }
        trafficChanged = true
    }

    private func record(id: UUID, direction: ProxyConnection.Direction, count: Int) {
        let bytes = Int64(count)
        switch direction {
        case .upload: traffic.uploaded += bytes
        case .download: traffic.downloaded += bytes
        }
        if let index = traffic.connections.firstIndex(where: { $0.id == id }) {
            traffic.connections[index].bytes += bytes
        }
        trafficChanged = true
    }

    private func startTimer() {
        guard timer == nil else { return }
        let timer = DispatchSource.makeTimerSource(queue: queue)
        timer.schedule(deadline: .now() + .seconds(1), repeating: .seconds(1))
        timer.setEventHandler { [weak self] in self?.tick() }
        self.timer = timer
        timer.resume()
    }

    private func tick() {
        guard !stopped else { return }
        let now = ContinuousClock.now
        let elapsed = lastTick.duration(to: now)
        lastTick = now
        guard addressIsAssigned else {
            finish(failure: String(localized: "The current network address is no longer available. Start the proxy again."))
            return
        }
        if trafficChanged {
            trafficChanged = false
            report(.traffic(traffic))
        }
        for peer in Array(peers.values) { peer.expireIfIdle(at: now) }
        if !rebinding, elapsed >= configuration.suspensionGap {
            // Timer coalescing in Low Power Mode or background can delay tick() while traffic is still flowing.
            let hasRecentTraffic = peers.values.contains { $0.idleDuration(at: now) < configuration.suspensionGap }
            if !hasRecentTraffic {
                // A late timer can justify rebinding, but is not evidence of a broken tunnel.
                recoverListener()
            }
        }
    }

    private var addressIsAssigned: Bool {
        LocalAddress.addresses().contains { $0.address == address && (interface == nil || $0.interface == interface) }
    }

    private func finish(failure: String?) {
        guard !stopped else { return }
        stopped = true
        timer?.cancel()
        timer = nil
        pendingRebind = nil
        listener?.newConnectionHandler = nil
        listener?.stateUpdateHandler = nil
        listener?.cancel()
        listener = nil
        for peer in Array(peers.values) { peer.finish() }
        report(.stopped(traffic, failure: failure))
    }
}
