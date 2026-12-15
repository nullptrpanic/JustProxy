import Foundation
import Network

@main
struct ProxyHarness {
    static func main() {
        let arguments = Array(CommandLine.arguments.dropFirst())
        switch arguments.first {
        case "--sessions":
            printSessionTransitions()
            return
        case "--listener-addresses":
            printListenerAddresses()
            return
        case "--cellular-selection":
            printCellularSelection()
            return
        case "--cellular-liveness":
            printCellularLiveness()
            return
        case "--ipv6-selection":
            printIPv6Selection()
            return
        case "--fd-limit":
            printFileDescriptorLimits()
            return
        default:
            break
        }

        var useIPv6 = false
        var explicitInterface: String?
        var explicitPort: UInt16 = 0
        var configuration = ProxyServer.Configuration()

        var index = 0
        while index < arguments.count {
            let arg = arguments[index]
            switch arg {
            case "--ipv6":
                useIPv6 = true
            case "--interface" where index + 1 < arguments.count:
                index += 1
                explicitInterface = arguments[index]
            case "--max-peers" where index + 1 < arguments.count:
                index += 1
                configuration.maxPeers = Int(arguments[index])
            case "--evict-idle-ms" where index + 1 < arguments.count:
                index += 1
                if let ms = Int(arguments[index]) { configuration.evictableIdleAge = .milliseconds(ms) }
            case "--pre-ready-ms" where index + 1 < arguments.count:
                index += 1
                if let ms = Int(arguments[index]) { configuration.timeouts.preReady = .milliseconds(ms) }
            case "--half-close-ms" where index + 1 < arguments.count:
                index += 1
                if let ms = Int(arguments[index]) { configuration.timeouts.halfClosed = .milliseconds(ms) }
            case "--idle-ms" where index + 1 < arguments.count:
                index += 1
                if let ms = Int(arguments[index]) { configuration.timeouts.idle = .milliseconds(ms) }
            case "--suspension-gap-ms" where index + 1 < arguments.count:
                index += 1
                if let ms = Int(arguments[index]) { configuration.suspensionGap = .milliseconds(ms) }
            default:
                if let port = UInt16(arg) { explicitPort = port }
            }
            index += 1
        }

        let started = DispatchSemaphore(value: 0)
        let stopped = DispatchSemaphore(value: 0)
        let loopback = useIPv6 ? "::1" : "127.0.0.1"
        guard let localAddress = LocalAddress.addresses().first(where: { "\($0.address)" == loopback })?.address else {
            write("UNAVAILABLE \(loopback)")
            return
        }
        let interface =
            explicitInterface
            ?? LocalAddress.addresses().first { $0.address == localAddress }?.interface
        let server = ProxyServer(
            address: localAddress, interface: interface, port: explicitPort, configuration: configuration
        ) { event in
            switch event {
            case .ready(let port):
                write("READY \(port)")
                started.signal()
            case .recovering:
                write("RECOVERING")
            case .traffic(let snapshot):
                if arguments.contains("--snapshots") {
                    let rows = snapshot.connections.map { "\($0.method):\($0.bytes)" }.joined(separator: ",")
                    write("TRAFFIC \(snapshot.uploaded) \(snapshot.downloaded) \(rows)")
                }
            case .stopped(let traffic, let failure):
                write(
                    "STOPPED \(traffic.uploaded) \(traffic.downloaded) \(traffic.connections.count) \(failure ?? "-")")
                started.signal()
                stopped.signal()
            }
        }
        server.start()
        started.wait()
        while let command = readLine(), !command.isEmpty {
            switch command {
            case "check":
                server.validateListener()
            case "suspend":
                server.markSuspended()
                write("SUSPENDED")
            default:
                break
            }
        }
        server.stop()
        stopped.wait()
    }

    private static func write(_ line: String) {
        FileHandle.standardOutput.write(Data((line + "\n").utf8))
    }

    @MainActor
    private static func printSessionTransitions() {
        let wifi = LocalAddress(interface: "en5", address: "192.168.42.19")
        let listener = ListenerAddress(kind: .wifi, local: wifi, dataServiceID: nil)
        let session = ProxySession()
        let first = session.begin(on: listener)
        let traffic = ProxyTraffic(uploaded: 21, downloaded: 34)
        _ = session.receive(.ready(8080), for: first)
        _ = session.receive(.traffic(traffic), for: first)
        _ = session.receive(.recovering, for: first)
        write("recovery \(session.state.endpoint == nil) \(session.state != .off)")
        _ = session.receive(.ready(8080), for: first)
        write("resumed \(session.state.endpoint?.text ?? "-") \(session.traffic == traffic)")
        _ = session.receive(.recovering, for: first)
        session.requestStop()
        _ = session.receive(.ready(8080), for: first)
        write("stopping \(session.state == .stopping)")
        _ = session.receive(.stopped(traffic, failure: nil), for: first)
        let second = session.begin(on: listener)
        _ = session.receive(.stopped(ProxyTraffic(), failure: "bind failed"), for: second)
        write("failed \(session.state == .off) \(session.traffic == traffic)")
        let third = session.begin(on: listener)
        _ = session.receive(.ready(8080), for: third)
        let accepted = session.receive(.stopped(traffic, failure: nil), for: first)
        write("new \(accepted) \(session.state.endpoint != nil) \(session.traffic == ProxyTraffic())")
    }

    private static func printFileDescriptorLimits() {
        let raised = ProcessFileLimits.raiseSoftLimit()
        let recommended = [64, 128, 256, 1024, 2048].map {
            String(ProcessFileLimits.recommendedMaxPeers(fileDescriptorLimit: $0))
        }.joined(separator: ",")
        write("\(raised)")
        write(recommended)
    }

    private static func printListenerAddresses() {
        let wifi = LocalAddress(interface: "en5", address: NWEndpoint.Host("192.168.42.19"))
        let hotspot = LocalAddress(interface: "bridge100", address: NWEndpoint.Host("192.0.0.1"))
        let cellular = LocalAddress(interface: "pdp_ip0", address: NWEndpoint.Host("100.64.10.3"))
        let vpn = LocalAddress(interface: "utun3", address: NWEndpoint.Host("10.8.0.2"))
        let unconfiguredWiFi = LocalAddress(interface: wifi.interface, address: .ipv4(.any))
        let loopback = LocalAddress(interface: "lo0", address: .ipv4(.loopback))
        let networks = [
            [cellular, wifi], [wifi, hotspot, cellular], [cellular, vpn, unconfiguredWiFi], [vpn, loopback],
        ]
        for local in networks {
            let snapshot = ListenerNetworks(
                local: local, wifiInterfaces: [wifi.interface], cellularInterface: cellular.interface)
            write(snapshot.resolve(nil).map { "\($0.local.address)" } ?? "-")
        }
    }

    private static func printCellularSelection() {
        let wifi = LocalAddress(interface: "en5", address: NWEndpoint.Host("192.168.42.19"))
        let primary = LocalAddress(interface: "pdp_ip2", address: NWEndpoint.Host("100.64.10.3"))
        let secondary = LocalAddress(interface: "pdp_ip0", address: NWEndpoint.Host("100.64.20.4"))
        let local = [secondary, primary, wifi]
        let radios = ["first": "5G", "second": "4G"]
        let initial = ListenerNetworks(
            local: local, wifiInterfaces: [wifi.interface], cellularInterface: primary.interface,
            dataServiceID: "first", cellularGenerations: radios
        )
        let switched = ListenerNetworks(
            local: local, wifiInterfaces: [wifi.interface], cellularInterface: secondary.interface,
            dataServiceID: "second", cellularGenerations: radios
        )
        let reusedAddress = ListenerNetworks(
            local: local, cellularInterface: primary.interface, dataServiceID: "second")
        let noIPv4 = ListenerNetworks(local: local, cellularInterface: "pdp_ip8", dataServiceID: "first")
        let selectedCellular = initial.cellularAddress!
        let selectedWiFi = initial.resolve(nil)!

        write(initial.addresses.map { "\($0.local.address)" }.joined(separator: ","))
        write(initial.standbyServiceIDs.joined(separator: ","))
        write(switched.addresses.map { "\($0.local.address)" }.joined(separator: ","))
        write(switched.standbyServiceIDs.joined(separator: ","))
        write(switched.resolve(selectedCellular).map { "\($0.local.address)" } ?? "-")
        write(switched.resolve(selectedWiFi).map { "\($0.local.address)" } ?? "-")
        write(reusedAddress.resolve(selectedCellular).map { "\($0.local.address)" } ?? "-")
        write(noIPv4.resolve(nil).map { "\($0.local.address)" } ?? "-")
    }

    private static func printCellularLiveness() {
        let bound = LocalAddress(interface: "pdp_ip0", address: "2001:db8:1::2")
        let other = LocalAddress(interface: "pdp_ip0", address: "2001:db8:1::3")
        let v4 = LocalAddress(interface: "pdp_ip0", address: "100.64.10.3")
        let selection = ListenerAddress(kind: .cellular, local: bound, dataServiceID: "first")
        for (local, interface, sim) in [
            ([other, bound], "pdp_ip0", "first"), ([v4, bound], "pdp_ip0", "first"),
            ([v4], "pdp_ip0", "first"), ([bound], "pdp_ip1", "first"), ([bound], "pdp_ip0", "second"),
        ] {
            let snapshot = ListenerNetworks(local: local, cellularInterface: interface, dataServiceID: sim)
            write(snapshot.isCurrentCellularBinding(selection) ? "active" : "lost")
        }
    }

    private static func printIPv6Selection() {
        let wifi = LocalAddress(interface: "en5", address: "2001:db8:1::2")
        let ipv4 = LocalAddress(interface: "en5", address: "192.168.42.19")
        let ipv4LinkLocal = LocalAddress(interface: "en5", address: "169.254.10.2")
        let cellular = LocalAddress(interface: "pdp_ip0", address: "2001:db8:2::2")
        let hotspot = LocalAddress(interface: "bridge100", address: "fd00:1::1")
        let vpn = LocalAddress(interface: "utun3", address: "2001:db8:3::2")
        let unusable = ["::", "::1", "fe80::1", "ff02::1", "::ffff:192.0.2.1"].map {
            LocalAddress(interface: "en5", address: .ipv6(IPv6Address($0)!))
        }
        for local in [
            [vpn, cellular, wifi] + unusable,
            [wifi, ipv4, cellular],
            [ipv4LinkLocal, wifi],
            [ipv4LinkLocal],
            [ipv4LinkLocal, ipv4],
            [ipv4, ipv4LinkLocal],
            [ipv4LinkLocal, wifi, ipv4],
            [cellular, hotspot, wifi],
            [vpn, cellular] + unusable,
            [vpn] + unusable,
        ] {
            let networks = ListenerNetworks(
                local: local, wifiInterfaces: [wifi.interface], cellularInterface: cellular.interface)
            write(networks.addresses.map { "\($0.local.address)" }.joined(separator: ","))
            write(networks.resolve(nil).map { "\($0.local.address.httpAuthorityHost):8080" } ?? "-")
        }
    }
}
