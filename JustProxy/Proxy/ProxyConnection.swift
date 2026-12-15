import dnssd
import Foundation
import Network

extension NWParameters {
    static func proxyTCP(allowLocalEndpointReuse: Bool = false, connectionTimeout: Int? = nil) -> NWParameters {
        let tcp = NWProtocolTCP.Options()
        tcp.noDelay = true
        tcp.enableKeepalive = true
        tcp.keepaliveIdle = 30
        tcp.keepaliveInterval = 10
        tcp.keepaliveCount = 3
        if let connectionTimeout {
            tcp.connectionTimeout = connectionTimeout
        }
        let parameters = NWParameters(tls: nil, tcp: tcp)
        parameters.allowLocalEndpointReuse = allowLocalEndpointReuse
        return parameters
    }
}

// The server owns each peer on one serial queue. Network delivers all callbacks on
// that same queue. Check queue confinement at the entry points used by the server.
final class ProxyConnection: @unchecked Sendable {
    enum Direction {
        case upload
        case download
    }

    struct Timeouts: Sendable {
        var preReady: Duration = .seconds(20)
        var idle: Duration = .seconds(180)
        var halfClosed: Duration = .seconds(15)
        var waitingGrace: Duration = .seconds(8)
    }

    private enum Rejection: String {
        case badRequest = "400 Bad Request"
        case headerTooLarge = "431 Request Header Fields Too Large"
        case unsupported = "501 Not Implemented"
        case badGateway = "502 Bad Gateway"
    }

    private let client: NWConnection
    private let queue: DispatchQueue
    private let listenAddress: NWEndpoint.Host
    private let listenPort: UInt16
    private let timeouts: Timeouts
    private let connected: (HTTPProxyRequest) -> Void
    private let transferred: (Direction, Int) -> Void
    private let completed: () -> Void
    private var upstream: NWConnection?
    private var waitingTimer: DispatchSourceTimer?
    private var buffer = Data()
    private var requestBody: HTTPBody?
    private var response: HTTPResponseStream?
    private var upstreamReady = false
    private var uploadEnded = false
    private var downloadEnded = false
    private var pendingClientWrites = 0
    private var pendingUpstreamWrites = 0
    private var closing = false
    private var finished = false
    private let acceptedAt = ContinuousClock.now
    private var lastActivity = ContinuousClock.now

    var isHalfClosed: Bool {
        dispatchPrecondition(condition: .onQueue(queue))
        return uploadEnded != downloadEnded
    }

    var canEvictWhenIdle: Bool {
        dispatchPrecondition(condition: .onQueue(queue))
        // A quiet HTTP origin or a backpressured send still has work in progress.
        return !closing && response == nil && pendingClientWrites == 0 && pendingUpstreamWrites == 0
            && (upstream == nil || upstreamReady)
    }

    func hasActivity(after instant: ContinuousClock.Instant) -> Bool {
        dispatchPrecondition(condition: .onQueue(queue))
        return lastActivity > instant
    }

    private var finalResponseStarted: Bool {
        // A ready CONNECT tunnel has no HTTP response parser. Interim 1xx replies are not final.
        guard let response else { return upstreamReady }
        return response.finalStatus != nil
    }

    init(
        client: NWConnection,
        queue: DispatchQueue,
        listenAddress: NWEndpoint.Host,
        listenPort: UInt16,
        timeouts: Timeouts = .init(),
        connected: @escaping (HTTPProxyRequest) -> Void,
        transferred: @escaping (Direction, Int) -> Void,
        completed: @escaping () -> Void
    ) {
        self.client = client
        self.queue = queue
        self.listenAddress = listenAddress
        self.listenPort = listenPort
        self.timeouts = timeouts
        self.connected = connected
        self.transferred = transferred
        self.completed = completed
    }

    func start() {
        dispatchPrecondition(condition: .onQueue(queue))
        client.stateUpdateHandler = { [weak self] state in
            guard let self else { return }
            switch state {
            case .ready:
                // I/O completions must drain buffered bytes before closing an established connection.
                self.client.stateUpdateHandler = nil
                self.readHeader()
            case .failed, .cancelled:
                self.finish()
            default:
                break
            }
        }
        client.start(queue: queue)
    }

    func finish() {
        dispatchPrecondition(condition: .onQueue(queue))
        guard !finished else { return }
        finished = true
        cancelWaitingTimer()
        client.stateUpdateHandler = nil
        upstream?.stateUpdateHandler = nil
        client.cancel()
        upstream?.cancel()
        completed()
    }

    func idleDuration(at now: ContinuousClock.Instant) -> Duration {
        dispatchPrecondition(condition: .onQueue(queue))
        return lastActivity.duration(to: now)
    }

    func expireIfIdle(at now: ContinuousClock.Instant) {
        dispatchPrecondition(condition: .onQueue(queue))
        // Partial header reads must not keep a connection slot forever.
        let since = upstream == nil ? acceptedAt : lastActivity
        let limit = upstreamReady ? (isHalfClosed ? timeouts.halfClosed : timeouts.idle) : timeouts.preReady
        if since.duration(to: now) >= limit { finish() }
    }

    private func readHeader() {
        read(from: client) { [weak self] data, eof, failed in
            guard let self else { return }
            if failed {
                self.finish()
                return
            }
            self.buffer.append(data)
            do {
                if let head = try HTTPMessageHead.read(from: &self.buffer) {
                    let request = try HTTPProxyRequest(head, localEndpoint: (self.listenAddress, self.listenPort))
                    try self.connect(request, eof: eof)
                } else if eof {
                    if self.buffer.isEmpty { self.finish() } else { self.reject(.badRequest) }
                } else {
                    self.readHeader()
                }
            } catch HTTPMessageError.headerTooLarge {
                self.reject(.headerTooLarge)
            } catch HTTPMessageError.unsupported {
                self.reject(.unsupported)
            } catch {
                self.reject(.badRequest)
            }
        }
    }

    private func connect(_ request: HTTPProxyRequest, eof: Bool) throws {
        if request.maxForwards == 0 {
            // Act as the final recipient; local OPTIONS/TRACE handling is unsupported.
            reject(.unsupported)
            return
        }
        if NWEndpoint.Host(request.host) == listenAddress, request.port == listenPort {
            guard request.path != nil else { throw HTTPMessageError.malformed }
            if request.method == "GET" || request.method == "HEAD" {
                guard request.body.finished else { throw HTTPMessageError.malformed }
            }
            buffer.removeAll()
            closing = true
            let reply = ConnectionGuide.response(to: request, address: listenAddress, port: listenPort)
            write(reply, to: client, final: true)
            return
        }
        guard let port = NWEndpoint.Port(rawValue: request.port) else { throw HTTPMessageError.malformed }

        let initialData = buffer
        buffer.removeAll()
        let destination = NWConnection(
            host: NWEndpoint.Host(request.host), port: port,
            using: .proxyTCP(connectionTimeout: 15)
        )
        upstream = destination
        destination.stateUpdateHandler = { [weak self, weak destination] state in
            guard let self, let destination, !self.finished, !self.closing else { return }
            switch state {
            case .ready where !self.upstreamReady:
                self.cancelWaitingTimer()
                // Check the resolved peer before forwarding headers or acknowledging a tunnel.
                if let endpoint = destination.currentPath?.remoteEndpoint,
                    case .hostPort(let host, let port) = endpoint,
                    port.rawValue == self.listenPort,
                    host.ipAddress?.rawValue == self.listenAddress.ipAddress?.rawValue {
                    self.reject(.badRequest)
                    return
                }
                // A terminal state can precede delivery of buffered data and the read-side EOF.
                destination.stateUpdateHandler = nil
                self.upstreamReady = true
                self.lastActivity = .now
                self.connected(request)
                if let head = request.forwardHead {
                    self.startHTTP(request, head: head, initialData: initialData, eof: eof, upstream: destination)
                } else {
                    self.startTunnel(initialData, eof: eof, upstream: destination)
                }
            case .waiting(let error):
                if Self.isImmediateUpstreamFailure(error) {
                    self.upstreamFailed()
                } else {
                    self.scheduleWaitingTimeout()
                }
            case .failed:
                self.upstreamFailed()
            default:
                break
            }
        }
        destination.start(queue: queue)
    }

    private func startTunnel(_ initialData: Data, eof: Bool, upstream: NWConnection) {
        write(Data("HTTP/1.1 200 Connection Established\r\n\r\n".utf8), to: client) { [weak self] in
            guard let self else { return }
            self.readTunnel(from: upstream, to: self.client, direction: .download)
            self.forwardTunnel(initialData, eof: eof, from: self.client, to: upstream, direction: .upload)
        }
    }

    private func readTunnel(from source: NWConnection, to destination: NWConnection, direction: Direction) {
        read(from: source) { [weak self] data, eof, failed in
            self?.forwardTunnel(
                data, eof: eof, failed: failed, from: source, to: destination, direction: direction
            )
        }
    }

    private func forwardTunnel(
        _ data: Data, eof: Bool, failed: Bool = false,
        from source: NWConnection, to destination: NWConnection, direction: Direction
    ) {
        write(data, to: destination, direction: direction, final: eof && !failed) { [weak self] in
            guard let self else { return }
            if failed {
                if direction == .upload { self.finish() } else { self.upstreamFailed() }
            } else if eof {
                // An empty FIN starts a new grace period for the remaining direction.
                self.lastActivity = .now
                switch direction {
                case .upload: self.uploadEnded = true
                case .download: self.downloadEnded = true
                }
                if self.uploadEnded, self.downloadEnded { self.finish() }
            } else {
                self.readTunnel(from: source, to: destination, direction: direction)
            }
        }
    }

    private func startHTTP(
        _ request: HTTPProxyRequest, head: Data, initialData: Data, eof: Bool, upstream: NWConnection
    ) {
        response = HTTPResponseStream(request: request)
        do {
            var body = request.body
            var message = head
            message.append(try body.consume(initialData, eof: eof))
            requestBody = body
            write(message, to: upstream, direction: .upload) { [weak self] in
                self?.readRequestBody(to: upstream)
            }
            readResponse(from: upstream)
        } catch {
            reject(.badRequest)
        }
    }

    private func readRequestBody(to upstream: NWConnection) {
        guard requestBody?.finished == false else { return }
        read(from: client) { [weak self] data, eof, failed in
            guard let self else { return }
            do {
                guard let body = try self.requestBody?.consume(data, eof: eof) else { return }
                self.write(body, to: upstream, direction: .upload) { [weak self] in
                    guard let self else { return }
                    if failed {
                        self.finish()
                    } else {
                        self.readRequestBody(to: upstream)
                    }
                }
            } catch {
                if failed {
                    self.finish()
                } else if !self.finalResponseStarted {
                    self.reject(.badRequest)
                }
            }
        }
    }

    private func readResponse(from upstream: NWConnection) {
        read(from: upstream) { [weak self] data, eof, failed in
            guard let self else { return }
            do {
                guard let output = try self.response?.consume(data, eof: eof) else { return }
                let final = self.response?.finished == true
                if let status = self.response?.finalStatus, status >= 300, self.requestBody?.finished == false {
                    // Stop a rejected upload, including any outstanding client read, and drain the reply.
                    self.requestBody = nil
                    self.write(Data(), to: upstream, direction: .upload, final: true)
                }
                self.write(output, to: self.client, direction: .download, final: final) { [weak self] in
                    guard let self else { return }
                    if final {
                        self.finish()
                    } else if failed {
                        self.upstreamFailed()
                    } else {
                        self.readResponse(from: upstream)
                    }
                }
            } catch {
                self.upstreamFailed()
            }
        }
    }

    private func read(from connection: NWConnection, completion: @escaping @Sendable (Data, Bool, Bool) -> Void) {
        guard !finished, !closing else { return }
        connection.receive(minimumIncompleteLength: 1, maximumLength: 128 * 1024) { [weak self] data, _, eof, error in
            guard let self, !self.finished, !self.closing else { return }
            let failed = error != nil
            // Network may deliver buffered content alongside an error. Forward it before closing.
            if failed, data?.isEmpty != false {
                if connection === self.client { self.finish() } else { self.upstreamFailed() }
                return
            }
            if data?.isEmpty == false { self.lastActivity = .now }
            completion(data ?? Data(), eof, failed)
        }
    }

    private func write(
        _ data: Data,
        to connection: NWConnection,
        direction: Direction? = nil,
        final: Bool = false,
        completion: @escaping @Sendable () -> Void = {}
    ) {
        guard !finished else { return }
        if data.isEmpty, !final {
            completion()
            return
        }
        if connection === client { pendingClientWrites += 1 } else { pendingUpstreamWrites += 1 }
        connection.send(
            content: data.isEmpty ? nil : data,
            contentContext: final ? .finalMessage : .defaultMessage,
            isComplete: true,
            completion: .contentProcessed { [weak self] error in
                guard let self, !self.finished else { return }
                if connection === self.client {
                    self.pendingClientWrites -= 1
                } else {
                    self.pendingUpstreamWrites -= 1
                }
                if error != nil {
                    // An origin may close its read side before its response is delivered.
                    // Once response reads are in flight, only that path decides the HTTP result.
                    if direction == .upload, self.response != nil { return }
                    if connection === self.client { self.finish() } else { self.upstreamFailed() }
                    return
                }
                if !data.isEmpty, let direction {
                    self.lastActivity = .now
                    self.transferred(direction, data.count)
                }
                if self.closing {
                    if self.pendingClientWrites == 0 { self.finish() }
                    return
                }
                completion()
            }
        )
    }

    private func upstreamFailed() {
        guard !closing else { return }
        cancelWaitingTimer()
        if finalResponseStarted {
            closing = true
            upstream?.stateUpdateHandler = nil
            upstream?.cancel()
            // Preserve response bytes already queued for the client, including their traffic counts.
            if pendingClientWrites == 0 { finish() }
        } else {
            reject(.badGateway)
        }
    }

    private func reject(_ status: Rejection) {
        guard !finished, !closing else { return }
        closing = true
        cancelWaitingTimer()
        upstream?.stateUpdateHandler = nil
        upstream?.cancel()
        let message = "HTTP/1.1 \(status.rawValue)\r\nContent-Length: 0\r\nConnection: close\r\n\r\n"
        write(Data(message.utf8), to: client, final: true)
    }

    private func scheduleWaitingTimeout() {
        guard waitingTimer == nil, !finished, !closing, !upstreamReady else { return }
        let timer = DispatchSource.makeTimerSource(queue: queue)
        let milliseconds =
            Int(timeouts.waitingGrace.components.seconds * 1000)
            + Int(timeouts.waitingGrace.components.attoseconds / 1_000_000_000_000_000)
        timer.schedule(deadline: .now() + .milliseconds(max(1, milliseconds)))
        timer.setEventHandler { [weak self] in
            guard let self, !self.upstreamReady else { return }
            self.upstreamFailed()
        }
        waitingTimer = timer
        timer.resume()
    }

    private func cancelWaitingTimer() {
        waitingTimer?.cancel()
        waitingTimer = nil
    }

    private static func isImmediateUpstreamFailure(_ error: NWError) -> Bool {
        switch error {
        case .posix(let code):
            switch code {
            case .ECONNREFUSED, .EHOSTUNREACH, .EHOSTDOWN, .EACCES, .EPERM, .EINVAL, .EAFNOSUPPORT, .EADDRNOTAVAIL:
                return true
            default:
                return false
            }
        case .dns(let code):
            switch Int(code) {
            case kDNSServiceErr_NoSuchRecord, kDNSServiceErr_BadParam, kDNSServiceErr_NameConflict,
                kDNSServiceErr_Invalid:
                return true
            default:
                return false
            }
        default:
            return false
        }
    }
}
