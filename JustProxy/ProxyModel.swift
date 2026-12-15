import CoreTelephony
import Foundation
import Network
import Observation
import UIKit

@MainActor
@Observable
final class ProxyModel {
    let session = ProxySession()
    var state: ProxySession.State { session.state }
    private(set) var failure: String?
    private(set) var networks = ListenerNetworks()
    private(set) var selection: ListenerAddress?

    @ObservationIgnored private let cellularMonitor = NWPathMonitor(requiredInterfaceType: .cellular)
    @ObservationIgnored private let telephony = CTTelephonyNetworkInfo()
    @ObservationIgnored private let backgroundExecution: BackgroundExecution
    @ObservationIgnored private let setIdleTimerDisabled: @MainActor (Bool) -> Void
    @ObservationIgnored private var server: ProxyServer?

    init() {
        let application = UIApplication.shared
        setIdleTimerDisabled = { application.isIdleTimerDisabled = $0 }
        backgroundExecution = BackgroundExecution(
            beginTask: { expiration in
                let identifier = application.beginBackgroundTask(
                    withName: "JustProxy", expirationHandler: expiration)
                return identifier == .invalid ? nil : identifier.rawValue
            },
            endTask: { application.endBackgroundTask(UIBackgroundTaskIdentifier(rawValue: $0)) }
        )
        backgroundExecution.onExpiration = { [weak self] in
            self?.server?.markSuspended()
        }
        cellularMonitor.pathUpdateHandler = { [weak self] _ in
            DispatchQueue.main.async { [weak self] in
                guard let self, self.state == .off else { return }
                self.refreshNetworks()
            }
        }
        cellularMonitor.start(queue: DispatchQueue(label: "JustProxy.cellular"))
    }

    deinit {
        cellularMonitor.cancel()
    }

    func didBecomeActive() {
        refreshNetworks()
        guard state.active else { return }
        setIdleTimerDisabled(true)
        server?.validateListener()
        backgroundExecution.renew()
    }

    func didEnterBackground() {
        guard state.active else { return }
        backgroundExecution.begin()
    }

    var shouldWatchNetworks: Bool {
        isListeningOnCellular || (state == .off && selectionWarning != nil)
    }

    private var isListeningOnCellular: Bool {
        state.active && session.listener?.kind == .cellular
    }

    var selectionWarning: String? {
        guard let selection, networks.resolve(selection) == nil else { return nil }
        return invalidatedMessage(for: selection)
    }

    func select(_ listener: ListenerAddress?) -> Bool {
        guard state == .off else { return false }
        refreshNetworks()
        guard listener == nil || networks.resolve(listener) != nil else { return false }
        selection = listener
        failure = nil
        return true
    }

    func refreshNetworks() {
        let local = LocalAddress.addresses()
        let cellularInterface = cellularMonitor.currentPath.availableInterfaces.first { $0.type == .cellular }?.name
        let snapshot = ListenerNetworks(
            local: local, wifiInterfaces: LocalAddress.wifiInterfaces(in: local), cellularInterface: cellularInterface,
            dataServiceID: telephony.dataServiceIdentifier,
            cellularGenerations: (telephony.serviceCurrentRadioAccessTechnology ?? [:]).mapValues(Self.generation)
        )
        if snapshot != networks {
            let previousWarning = selectionWarning
            networks = snapshot
            if let previousWarning, failure == previousWarning, selectionWarning == nil { failure = nil }
        }
        if isListeningOnCellular, let listener = session.listener, !snapshot.isCurrentCellularBinding(listener) {
            failure = invalidatedMessage(for: listener)
            stop()
        }
    }

    func watchNetworks() async {
        while !Task.isCancelled {
            refreshNetworks()
            try? await Task.sleep(for: .seconds(1))
        }
    }

    func toggle() {
        switch state {
        case .off:
            refreshNetworks()
            guard let listener = networks.resolve(selection) else {
                failure = selectionWarning ?? String(localized: "No listening address is available. Check your network.")
                return
            }
            start(listener: listener)
        case .running, .recovering:
            stop()
        case .starting, .stopping:
            break
        }
    }

    func stop() {
        guard let server, state != .stopping else { return }
        session.requestStop()
        server.stop()
    }

    private func start(listener: ListenerAddress) {
        let id = session.begin(on: listener)
        failure = nil
        let server = ProxyServer(address: listener.local.address, interface: listener.local.interface, port: 8080) {
            [weak self] event in
            DispatchQueue.main.async { [weak self] in
                self?.receive(event, session: id, listener: listener)
            }
        }
        self.server = server
        setIdleTimerDisabled(true)
        backgroundExecution.begin()
        server.start()
    }

    private func receive(_ event: ProxyServer.Event, session id: UUID, listener: ListenerAddress) {
        guard session.receive(event, for: id), case .stopped(_, let failure) = event else { return }
        backgroundExecution.end()
        setIdleTimerDisabled(false)
        server = nil
        if let failure, self.failure == nil {
            refreshNetworks()
            self.failure = networks.resolve(listener) == nil ? invalidatedMessage(for: listener) : failure
        }
    }

    private func invalidatedMessage(for listener: ListenerAddress) -> String {
        if listener.kind == .cellular {
            return selection == nil
                ? String(localized: "The previous cellular address is no longer available. Start the proxy again.")
                : String(localized: "The previous cellular address is no longer available. Choose another address.")
        }
        return selection == nil
            ? String(localized: "The previous listening address is no longer available. Start the proxy again.")
            : String(localized: "The previous listening address is no longer available. Choose another address.")
    }

    private static func generation(_ technology: String) -> String {
        switch technology {
        case CTRadioAccessTechnologyNR, CTRadioAccessTechnologyNRNSA: "5G"
        case CTRadioAccessTechnologyLTE: "4G"
        case CTRadioAccessTechnologyWCDMA, CTRadioAccessTechnologyHSDPA, CTRadioAccessTechnologyHSUPA,
            CTRadioAccessTechnologyCDMAEVDORev0, CTRadioAccessTechnologyCDMAEVDORevA,
            CTRadioAccessTechnologyCDMAEVDORevB, CTRadioAccessTechnologyeHRPD:
            "3G"
        case CTRadioAccessTechnologyGPRS, CTRadioAccessTechnologyEdge, CTRadioAccessTechnologyCDMA1x: "2G"
        default: ""
        }
    }
}
