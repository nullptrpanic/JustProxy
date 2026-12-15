# JustProxy Design

This document describes the current implementation. It records existing behavior and constraints rather than a roadmap or an unlimited-background-execution promise.

## Product scope

JustProxy is an explicit HTTP proxy running inside a universal iPhone and iPad app. Its main screen exposes one power control, listener selection, and a copyable endpoint. A separate traffic screen shows real session statistics. The question mark opens an offline privacy explanation with a link to the public policy.

The build targets both device families so iPad uses a native app window instead of iPhone compatibility mode. iPhone supports portrait orientation; iPad supports all four orientations and window resizing without opting out of multitasking. Existing bounded content widths and scrollable pages adapt to the available window. The listener picker is anchored to its selection control as a popover on iPad and adapts to a sheet on iPhone. The privacy page uses an adaptive system sheet. Cellular device labels and icons follow the actual device family.

Clients must configure the proxy themselves. Personal Hotspot is optional. JustProxy does not implement a VPN, transparent interception, SOCKS, UDP relay, TLS interception, or proxy authentication.

## Components

| Component | Responsibility |
| --- | --- |
| `JustProxyApp` and SwiftUI views | App lifecycle integration, proxy controls, network picker, traffic, and privacy presentation |
| `ProxyModel` | Network discovery, listener selection, and platform resource management |
| `ProxySession` | Main-actor session identity, listener state transitions, and traffic snapshots |
| `LocalAddress` and `InterfaceTypes.h` | Enumerate active IPv4/IPv6 interfaces and identify infrastructure Wi-Fi interfaces |
| `ListenerNetworks` | Classify and order supported listener choices and resolve a selected address |
| `ProxyServer` | Own the listener, accepted peers, session counters, and periodic state validation on a serial queue |
| `ProxyConnection` | Own one client/upstream pair and handle forwarding, completion, half-close, and idle expiry |
| `HTTPMessage` | Parse and validate HTTP headers, routing targets, and message body framing |
| `ConnectionGuide` and its HTML resource | Serve setup instructions when a browser accesses the bound proxy endpoint |
| `BackgroundExecution` | Balance finite UIKit background-task requests across a proxy session |

## Listener and session lifecycle

The model tracks startup, normal operation, listener recovery, shutdown, and the idle state. During recovery, users can stop the session and see current totals. The address reappears when the listener is ready. A listener-ready event is required before showing the proxy as running. Each start creates a new session identity so delayed events from an older session cannot affect a new one.

The server binds to the selected IP address and interface on port `8080`, using `NWEndpoint.Host` for both address families. Automatic selection prefers a detected hotspot, then infrastructure Wi-Fi, then the active cellular interface. On each interface, configured IPv4 choices remain preferred, followed by IPv6 unicast and finally self-assigned IPv4 (`169.254.*`). Hotspot detection uses known interface/address heuristics because there is no public Personal Hotspot interface type.

Unspecified, loopback, multicast, IPv4-mapped IPv6, and IPv6 link-local addresses are excluded from the picker. Link-local IPv6 would require a scope belonging to the client device, so the phone's interface name cannot be shared as a ready-to-use endpoint. IPv6 authorities use brackets around the address; separate server fields in the setup guide show the bare address. Local guide requests compare parsed addresses, including equivalent compressed and expanded IPv6 literals.

The picker excludes loopback addresses and does not classify point-to-point VPN tunnels as Wi-Fi. It does not read SSIDs. Cellular metadata identifies the current data line and radio generation; standby lines do not provide independent listening endpoints.

The server validates that its bound address still exists. A cellular session keeps its bound address when a higher-priority address appears on the same interface and data line. Loss of the address, an interface or data line change, or an unrecoverable listener failure stops the session. Returning to the foreground revalidates the existing listener. Stopping closes the listener and every accepted connection. A fresh app process starts with the proxy off.

## Request flow

1. `NWListener` accepts a TCP client and creates a `ProxyConnection` on the server's serial queue.
2. The connection parses the HTTP header and validates the destination and body framing.
3. Requests addressed to the bound local endpoint are handled by the bundled setup guide. They do not create an upstream connection or increment proxy traffic counters.
4. An ordinary proxy request opens a TCP connection to the requested host and port using system routing. Connection-specific fields are removed from headers and trailers. Informational replies are distinct from the final response. An early rejection stops the upload while the response drains. For HTTP/1.0 clients the proxy suppresses informational replies and decodes chunked bodies as a stream.
5. A CONNECT request receives a successful tunnel response after the upstream connection is ready, then relays bytes in both directions. Early tunnel bytes and TCP half-close are preserved.
6. Send completions control subsequent reads, bounding queued data. Buffered bytes are drained before terminal I/O conditions close a connection.

Before forwarding a request or acknowledging a CONNECT tunnel, the resolved remote endpoint is checked against the listener to reject hostname aliases that point back to the proxy. OPTIONS and TRACE requests decrement a valid `Max-Forwards` value. A zero value receives a local `501` response because local handling of those methods is unsupported; it is never forwarded.

An ordinary HTTP connection handles one request/response exchange and closes; pipelined bytes are not forwarded as another request. The proxy enforces declared HTTP body boundaries rather than forwarding all received bytes blindly.

Reads use a minimum of one byte and a maximum of 128 KiB. The maximum bounds each receive operation; the connection does not wait to fill 128 KiB before forwarding. Fixed-length and chunked body parsing release consumed data as transfers grow, including when a single HTTP chunk spans many receive operations.

The server raises the process soft file-descriptor limit when permitted and sizes its concurrent connection cap within the available descriptor budget (up to 512 peers). At capacity, the server first reclaims idle half-closed tunnels, then stale tunnels or idle clients awaiting a header. Pending HTTP exchanges, upstream handshakes, and writes in progress keep their normal deadlines. Clients have 20 seconds to finish a header. Upstream setup has its own 20-second idle budget. TCP connections use keepalive and `TCP_NODELAY`. Established connections expire after 180 idle seconds. A half-close starts a fresh 15-second idle interval for the remaining direction.

## Traffic and privacy

The server accumulates bytes passed through its forwarding path and retains the most recent 50 connection records. These are application-level counts, not total device traffic or cellular billing measurements. Changed snapshots are delivered approximately once per second while the process is scheduled.

The main actor consumes immutable snapshots for display. The last session remains visible after stopping, and a new ready session resets the counters. Statistics and recent targets are not persisted to files or uploaded to a developer service.

The app uses a local-network usage description. It has no location permission, SSID entitlement, VPN extension, background audio mode, or Background Fetch mode.

## Background execution

While the proxy is active in the foreground, the app disables the idle screen timer so long transfers are not interrupted by automatic screen lock. Starting the proxy also requests a finite UIKit background task. Switching apps does not intentionally stop the listener. Expiration ends the background task without automatically creating a replacement and marks the session for listener recovery.

iOS may then suspend or terminate the process. Returning to the foreground (or detecting a process-suspension clock jump or transient listener failure while the bound address remains assigned) rebinds the listener on the same port with local endpoint reuse enabled and renews the finite background task. A delayed timer alone leaves existing tunnels intact. After a background task expires, recovery clears stale peers but keeps connections that have since transferred data. This design does not guarantee continuous background availability.

## Public website and project documentation

Native UI and dynamic state/error text use `Localizable.xcstrings`; the Local Network permission description uses `InfoPlist.xcstrings`. Both catalogs provide English and Simplified Chinese. The development language is English, so unsupported language preferences fall back to English. App language selection uses the standard iOS system/per-app preferences without a separate in-app setting.

The bundled guide and public pages select the first supported browser language, or English when none matches. A valid `?lang=en` or `?lang=zh` parameter takes precedence. Language controls and internal website links preserve that selection. Language choice does not depend on location, SIM, VPN, or the proxy host's language. The offline privacy page links to the matching public translation.

The in-app connection guide is bundled at `JustProxy/Proxy/ConnectionGuide.html` and is served by the proxy itself. It is separate from the static support/privacy website in `website/`.

GitHub Pages publishes only `website/` from `master`. The stable support and privacy URLs are also used by App Store Connect and the app. See [website deployment](website-deployment.md) for configuration and verification.

Project documentation belongs in `docs/` and is written in English. Historical local implementation plans may exist under `docs/superpowers/plans/`; that directory is intentionally ignored by Git. Those plans are historical records, while this document describes the current implementation.

## Verification boundaries

`python3 Tests/proxy_integration.py` compiles native harnesses and checks protocol behavior with real IPv4 and IPv6 loopback sockets, along with listener selection, session recovery, traffic retention, and background-task lifecycle cases. Run `node Tests/web_language.js` to check language selection in the bundled guide and public website. All generated files stay under `build/Tests/`.

Physical-device testing is still needed for DNS64/NAT64 Wi-Fi, carrier reachability, hotspot behavior, actual VPN routing, and iOS background suspension. Loopback tests do not establish those behaviors. Follow Apple's [IPv6-only network testing guidance](https://developer.apple.com/support/ipv6/) with cellular data disabled to verify the complete device path.
