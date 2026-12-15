import Foundation
import Observation

// Session events are delivered on the main actor, independently of UIKit and network discovery.
@MainActor
@Observable
final class ProxySession {
    struct Endpoint: Equatable {
        let listener: ListenerAddress
        let port: UInt16

        var text: String { "\(listener.local.address.httpAuthorityHost):\(port)" }
    }

    enum State: Equatable {
        case off
        case starting
        case running(Endpoint)
        case recovering
        case stopping

        var title: String {
            switch self {
            case .off: String(localized: "Proxy is off")
            case .starting: String(localized: "Starting…")
            case .running: String(localized: "Proxy is running")
            case .recovering: String(localized: "Restoring proxy…")
            case .stopping: String(localized: "Stopping…")
            }
        }

        var endpoint: Endpoint? {
            if case .running(let endpoint) = self { return endpoint }
            return nil
        }

        var canStop: Bool { endpoint != nil || self == .recovering }
        var active: Bool { self == .starting || canStop }
        var isBusy: Bool { self == .starting || self == .stopping }
    }

    private(set) var state: State = .off
    private(set) var traffic = ProxyTraffic()
    private(set) var hasSession = false
    private(set) var listener: ListenerAddress?
    @ObservationIgnored private var id: UUID?
    @ObservationIgnored private var started = false

    func begin(on listener: ListenerAddress) -> UUID {
        let id = UUID()
        self.id = id
        self.listener = listener
        state = .starting
        return id
    }

    func requestStop() {
        if state != .off { state = .stopping }
    }

    // A stale event must not release a newer session's platform resources.
    func receive(_ event: ProxyServer.Event, for id: UUID) -> Bool {
        guard self.id == id, let listener else { return false }
        switch event {
        case .ready(let port):
            guard state == .starting || state == .recovering else { return false }
            if !started {
                traffic = ProxyTraffic()
                started = true
                hasSession = true
            }
            state = .running(Endpoint(listener: listener, port: port))
        case .recovering:
            guard state.endpoint != nil else { return false }
            state = .recovering
        case .traffic(let snapshot):
            if started { traffic = snapshot }
        case .stopped(let snapshot, _):
            if started { traffic = snapshot }
            self.id = nil
            self.listener = nil
            started = false
            state = .off
        }
        return true
    }
}
