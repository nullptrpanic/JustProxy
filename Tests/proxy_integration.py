from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
import resource
import select
import shutil
import socket
import struct
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


def receive_until(sock, delimiter):
    data = b""
    while delimiter not in data:
        chunk = sock.recv(4096)
        if not chunk:
            raise AssertionError(f"Connection closed before {delimiter!r}: {data!r}")
        data += chunk
    return data


def receive_all(sock):
    chunks = []
    while True:
        chunk = sock.recv(4096)
        if not chunk:
            return b"".join(chunks)
        chunks.append(chunk)


class ProxyIntegrationTests(unittest.TestCase):
    binary = None
    family = socket.AF_INET
    host = "127.0.0.1"
    authority_host = "127.0.0.1"
    arguments = []

    def setUp(self):
        self.origin = socket.socket(self.family)
        self.addCleanup(self.origin.close)
        self.origin.bind((self.host, 0))
        self.origin.listen(1)
        self.origin.settimeout(4)
        self.target = f"{self.authority_host}:{self.origin.getsockname()[1]}".encode()

        self.proxy = subprocess.Popen(
            [self.binary, *self.arguments], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        self.addCleanup(self.cleanup_proxy)
        self.pending_output = b""
        ready = self.proxy_line()
        self.assertTrue(ready.startswith("READY "), ready)
        self.port = int(ready.split()[1])

    def proxy_line(self):
        # A recovery notification and the next ready event may arrive in one pipe read.
        while b"\n" not in self.pending_output:
            readable, _, _ = select.select([self.proxy.stdout], [], [], 5)
            self.assertTrue(readable, "Proxy did not report its state")
            data = os.read(self.proxy.stdout.fileno(), 4096)
            self.assertTrue(data, "Proxy exited without reporting its state")
            self.pending_output += data
        line, self.pending_output = self.pending_output.split(b"\n", 1)
        return line.decode()

    def cleanup_proxy(self):
        if self.proxy.poll() is None:
            self.proxy.kill()
        self.proxy.wait(timeout=5)
        self.proxy.stdin.close()
        self.proxy.stdout.close()

    def client(self):
        connection = socket.create_connection((self.host, self.port), timeout=4)
        self.addCleanup(connection.close)
        return connection

    def upstream(self):
        connection, _ = self.origin.accept()
        connection.settimeout(4)
        self.addCleanup(connection.close)
        return connection

    def stop_proxy(self):
        self.proxy.stdin.write("\n")
        self.proxy.stdin.flush()
        result = self.proxy_line()
        self.assertEqual(self.proxy.wait(timeout=5), 0)
        return result

    def test_http_routes_by_absolute_target_and_strips_hop_headers(self):
        client = self.client()
        client.sendall(b"GET http://" + self.target + b"/status?q=a%2Fb HTTP/1.1\r\n"
                       b"Host: wrong.invalid\r\nConnection: X-Hop\r\nX-Hop: local\r\n"
                       b"Proxy-Authorization: local-credentials\r\n\r\n")
        upstream = self.upstream()
        self.assertEqual(receive_until(upstream, b"\r\n\r\n"),
                         b"GET /status?q=a%2Fb HTTP/1.1\r\nHost: " + self.target
                         + b"\r\nConnection: close\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n"
                         b"Connection: X-Origin-Hop\r\nX-Origin-Hop: local\r\n\r\nok")
        response = receive_all(client)
        self.assertTrue(response.endswith(b"\r\n\r\nok"), response)
        self.assertIn(b"Connection: close\r\n", response)
        self.assertNotIn(b"X-Origin-Hop", response)

    def test_http_10_client_receives_decoded_content_without_interim_or_chunk_framing(self):
        client = self.client()
        client.sendall(b"GET http://" + self.target + b"/ HTTP/1.0\r\n\r\n")
        upstream = self.upstream()
        receive_until(upstream, b"\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 200 OK\r\n"
                         b"Transfer-Encoding: chunked\r\nTrailer: X-End\r\n\r\n3\r\nabc\r\n")
        head = receive_until(client, b"abc")
        self.assertTrue(head.startswith(b"HTTP/1.1 200 "), head)
        self.assertNotIn(b"Transfer-Encoding", head)
        self.assertNotIn(b"Trailer:", head)
        upstream.sendall(b"2;tag=1\r\nde\r\n0\r\nX-End: done\r\n\r\n")
        self.assertEqual(receive_all(client), b"de")

    def test_fixed_upload_does_not_forward_a_pipelined_request(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/upload HTTP/1.1\r\n"
                       b"Host: " + self.target + b"\r\nContent-Length: 4\r\n\r\n"
                       b"bodyGET http://wrong.invalid/ HTTP/1.1\r\nHost: wrong.invalid\r\n\r\n")
        upstream = self.upstream()
        request = receive_until(upstream, b"\r\n\r\nbody")
        self.assertEqual(request.split(b"\r\n\r\n", 1)[1], b"body")
        upstream.settimeout(0.2)
        try:
            self.assertEqual(upstream.recv(4096), b"")
        except socket.timeout:
            pass
        upstream.sendall(b"HTTP/1.1 201 Created\r\nContent-Length: 0\r\n\r\n")
        self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 201"))

    def test_informational_response_does_not_replace_final_error(self):
        for status, final in [(b"100 Continue", b""), (b"103 Early Hints", b"invalid\r\n\r\n")]:
            with self.subTest(status=status):
                client = self.client()
                client.sendall(b"GET http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
                upstream = self.upstream()
                receive_until(upstream, b"\r\n\r\n")
                interim = b"HTTP/1.1 " + status + b"\r\n\r\n"
                upstream.sendall(interim)
                self.assertEqual(receive_until(client, b"\r\n\r\n"), interim)
                upstream.sendall(final)
                upstream.shutdown(socket.SHUT_WR)
                self.assertEqual(receive_all(client),
                                 b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    def test_continue_allows_upload_then_final_response(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\nExpect: 100-continue\r\nContent-Length: 4\r\n\r\n")
        upstream = self.upstream()
        receive_until(upstream, b"\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        self.assertEqual(receive_until(client, b"\r\n\r\n"), b"HTTP/1.1 100 Continue\r\n\r\n")
        client.sendall(b"body")
        self.assertEqual(receive_until(upstream, b"body"), b"body")
        upstream.sendall(b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 201 Created\r\nContent-Length: 2\r\n\r\nok")
        self.assertEqual(receive_all(client),
                         b"HTTP/1.1 103 Early Hints\r\n\r\nHTTP/1.1 201 Created\r\n"
                         b"Content-Length: 2\r\nConnection: close\r\n\r\nok")

    def test_short_upload_after_continue_returns_final_bad_request(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\nExpect: 100-continue\r\nContent-Length: 4\r\n\r\n")
        upstream = self.upstream()
        receive_until(upstream, b"\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 100 Continue\r\n\r\n")
        self.assertEqual(receive_until(client, b"\r\n\r\n"), b"HTTP/1.1 100 Continue\r\n\r\n")
        client.shutdown(socket.SHUT_WR)
        self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 400 "))

    def test_early_error_drains_response_after_upload_stops(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\nContent-Length: 4096\r\n\r\n")
        upstream = self.upstream()
        forwarded = receive_until(upstream, b"\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 413 Content Too Large\r\nContent-Length: 5\r\n\r\nab")
        head = receive_until(client, b"\r\n\r\nab")
        self.assertTrue(head.startswith(b"HTTP/1.1 413 "))
        client.sendall(b"late")
        client.shutdown(socket.SHUT_WR)
        if select.select([upstream], [], [], 0.15)[0]:
            self.assertEqual(upstream.recv(64), b"")
        upstream.sendall(b"cde")
        self.assertEqual(receive_all(client), b"cde")
        self.assertEqual(self.stop_proxy(), f"STOPPED {len(forwarded)} {len(head) + 3} 1 -")

    def test_chunked_trailers_filter_hop_fields_in_both_directions(self):
        client = self.client()
        headers = (b"Transfer-Encoding: chunked\r\nConnection: X-Hop\r\n"
                   b"Trailer: X-End, X-Hop, Keep-Alive\r\n\r\n")
        chunks = b"2\r\nok\r\n0\r\nKeep-Alive: timeout=1\r\nX-Hop: local\r\nX-End: yes\r\n\r\n"
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\n" + headers + chunks)
        upstream = self.upstream()
        request = receive_until(upstream, b"X-End: yes\r\n\r\n")
        upstream.sendall(b"HTTP/1.1 200 OK\r\n" + headers + chunks)
        response = receive_all(client)
        for message in [request, response]:
            self.assertIn(b"\r\nTrailer: X-End\r\n", message)
            self.assertNotIn(b"X-Hop", message)
            self.assertNotIn(b"Keep-Alive", message)
            self.assertTrue(message.endswith(b"2\r\nok\r\n0\r\nX-End: yes\r\n\r\n"))

    def test_fragmented_chunked_upload_and_chunked_response(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\nTransfer-Encoding: chunked\r\nTrailer: X-End\r\n\r")
        for fragment in (b"\n3\r", b"\nabc\r", b"\n0\r\nX-End: yes\r\n\r", b"\n"):
            client.sendall(fragment)
        upstream = self.upstream()
        self.assertTrue(receive_until(upstream, b"X-End: yes\r\n\r\n")
                        .endswith(b"3\r\nabc\r\n0\r\nX-End: yes\r\n\r\n"))
        upstream.sendall(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
                         b"2\r\nok\r\n0\r\n\r\nEXTRA")
        self.assertTrue(receive_all(client).endswith(b"2\r\nok\r\n0\r\n\r\n"))

    def test_connect_preserves_early_bytes_and_tcp_half_close(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r")
        client.sendall(b"\nearly-tunnel-data")
        client.shutdown(socket.SHUT_WR)
        upstream = self.upstream()
        self.assertEqual(receive_all(upstream), b"early-tunnel-data")
        upstream.sendall(b"tunnel-response")
        upstream.shutdown(socket.SHUT_WR)
        response = receive_all(client)
        self.assertTrue(response.startswith(b"HTTP/1.1 200 "), response)
        self.assertEqual(response.split(b"\r\n\r\n", 1)[1], b"tunnel-response")
        self.assertEqual(self.stop_proxy(), "STOPPED 17 15 1 -")

    def transfer_after_half_close(self, sender, receiver):
        payload = bytes(range(256)) * (32 * 1024)

        def send():
            sender.sendall(payload)
            sender.shutdown(socket.SHUT_WR)

        with ThreadPoolExecutor(max_workers=1) as pool:
            sending = pool.submit(send)
            received = receive_all(receiver)
            sending.result(timeout=10)
        self.assertEqual(len(received), len(payload))
        self.assertEqual(hashlib.sha256(received).digest(), hashlib.sha256(payload).digest())
        return len(payload)

    def test_connect_drains_large_response_after_client_half_close(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target
                       + b"\r\n\r\nrequest")
        client.shutdown(socket.SHUT_WR)
        upstream = self.upstream()
        self.assertEqual(receive_all(upstream), b"request")
        self.assertEqual(receive_until(client, b"\r\n\r\n"),
                         b"HTTP/1.1 200 Connection Established\r\n\r\n")
        count = self.transfer_after_half_close(upstream, client)
        self.assertEqual(self.stop_proxy(), f"STOPPED 7 {count} 1 -")

    def test_connect_drains_large_upload_after_server_half_close(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        upstream.sendall(b"reply")
        upstream.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(client), b"HTTP/1.1 200 Connection Established\r\n\r\nreply")
        count = self.transfer_after_half_close(client, upstream)
        self.assertEqual(self.stop_proxy(), f"STOPPED {count} 5 1 -")

    def test_connect_upstream_reset_closes_client_after_delivered_bytes(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        self.assertEqual(receive_until(client, b"\r\n\r\n"),
                         b"HTTP/1.1 200 Connection Established\r\n\r\n")
        upstream.sendall(b"delivered")
        self.assertEqual(receive_until(client, b"delivered"), b"delivered")
        upstream.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        upstream.close()
        self.assertEqual(receive_all(client), b"")
        self.assertEqual(self.stop_proxy(), "STOPPED 0 9 1 -")

    def test_connect_client_reset_closes_upstream(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        self.assertEqual(receive_until(client, b"\r\n\r\n"),
                         b"HTTP/1.1 200 Connection Established\r\n\r\n")
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.close()
        self.assertEqual(receive_all(upstream), b"")
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 1 -")

    def test_upstream_connection_failure_returns_bad_gateway(self):
        self.origin.close()
        client = self.client()
        client.sendall(b"GET http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        self.assertEqual(receive_all(client),
                         b"HTTP/1.1 502 Bad Gateway\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")

    def test_hostname_self_target_does_not_forward_or_open_a_tunnel(self):
        aliases = [("localhost", (400, 400, 400))]
        if self.family == socket.AF_INET:
            # Network normalizes mapped literals to IPv4; preserve local guide handling.
            aliases.append(("[::ffff:127.0.0.1]", (405, 200, 400)))
        for alias, statuses in aliases:
            target = f"{alias}:{self.port}".encode()
            requests = (b"OPTIONS *", b"GET http://" + target + b"/", b"CONNECT " + target)
            for request, status in zip(requests, statuses):
                with self.subTest(request=request):
                    client = self.client()
                    client.sendall(request + b" HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
                    self.assertTrue(receive_until(client, b"\r\n\r\n").startswith(f"HTTP/1.1 {status} ".encode()))
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_options_and_trace_with_zero_max_forwards_are_answered_locally(self):
        for method in (b"OPTIONS", b"TRACE"):
            with self.subTest(method=method):
                client = self.client()
                client.sendall(method + b" http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                               + b"\r\nMax-Forwards: 0\r\n\r\n")
                self.assertFalse(select.select([self.origin], [], [], 0.1)[0], "Zero-hop request reached the origin")
                self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 501 "))
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_options_and_trace_decrement_max_forwards(self):
        for method in (b"OPTIONS", b"TRACE"):
            with self.subTest(method=method):
                client = self.client()
                client.sendall(method + b" http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                               + b"\r\nMax-Forwards: 2\r\n\r\n")
                upstream = self.upstream()
                request = receive_until(upstream, b"\r\n\r\n")
                self.assertIn(b"\r\nMax-Forwards: 1\r\n", request)
                self.assertNotIn(b"\r\nMax-Forwards: 2\r\n", request)
                upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 0\r\n\r\n")
                self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 200 "))

    def test_invalid_or_repeated_max_forwards_is_rejected(self):
        for limit in (b"-1", b"invalid", b"18446744073709551616", b"1\r\nMax-Forwards: 2"):
            with self.subTest(limit=limit):
                client = self.client()
                client.sendall(b"OPTIONS http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                               + b"\r\nMax-Forwards: " + limit + b"\r\n\r\n")
                self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 400 "))
        self.assertFalse(select.select([self.origin], [], [], 0.1)[0])
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_rejects_conflicting_body_framing(self):
        client = self.client()
        client.sendall(b"POST http://" + self.target + b"/ HTTP/1.1\r\nHost: " + self.target
                       + b"\r\nTransfer-Encoding: chunked\r\nContent-Length: 5\r\n\r\n0\r\n\r\n")
        self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 400 "))

    def test_stop_closes_listener_and_active_tunnel(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        self.assertTrue(receive_until(client, b"\r\n\r\n").startswith(b"HTTP/1.1 200 "))
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 1 -")
        self.assertEqual(client.recv(1), b"")
        self.assertEqual(upstream.recv(1), b"")
        with self.assertRaises(OSError):
            self.client()

    def test_listener_state_can_be_rechecked_without_stopping_the_proxy(self):
        self.proxy.stdin.write("check\n")
        self.proxy.stdin.flush()
        self.assertEqual(self.proxy_line(), f"READY {self.port}")
        client = self.client()
        client.sendall(b"INVALID\r\n\r\n")
        self.assertTrue(receive_all(client).startswith(b"HTTP/1.1 400 "))
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")
        self.assertEqual(client.recv(1), b"")

    def guide_request(self, method="GET", target="/", headers=None, body=b""):
        client = self.client()
        if headers is None:
            headers = f"Host: {self.authority_host}:{self.port}\r\n"
        client.sendall(f"{method} {target} HTTP/1.1\r\n{headers}\r\n".encode() + body)
        head, content = receive_all(client).split(b"\r\n\r\n", 1)
        lines = head.decode().split("\r\n")
        fields = dict(line.split(": ", 1) for line in lines[1:])
        return lines[0], fields, content

    def test_direct_guide_uses_real_endpoint_without_recording_proxy_traffic(self):
        status, headers, content = self.guide_request()
        self.assertEqual(status, "HTTP/1.1 200 OK")
        self.assertEqual(headers["Content-Type"], "text/html; charset=utf-8")
        self.assertEqual(int(headers["Content-Length"]), len(content))
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Connection"], "close")
        self.assertIn(f"{self.authority_host}:{self.port}".encode(), content)
        self.assertIn("服务器地址".encode(), content)
        self.assertNotIn(b"192.168.1.23", content)
        self.assertNotIn(b"{{", content)
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_absolute_self_request_also_serves_the_guide_without_reflecting_host(self):
        status, _, content = self.guide_request(
            target=f"http://{self.authority_host}:{self.port}/?from=browser",
            headers="Host: attacker.invalid\r\n")
        self.assertEqual(status, "HTTP/1.1 200 OK")
        self.assertIn(f"{self.authority_host}:{self.port}".encode(), content)
        self.assertNotIn(b"attacker.invalid", content)

    def test_guide_head_returns_get_length_without_body(self):
        get_status, get_headers, _ = self.guide_request()
        status, headers, content = self.guide_request(method="HEAD")
        self.assertEqual(get_status, "HTTP/1.1 200 OK")
        self.assertEqual(status, get_status)
        self.assertEqual(headers["Content-Length"], get_headers["Content-Length"])
        self.assertEqual(content, b"")

    def test_guide_unknown_path_and_unsupported_method_return_local_errors(self):
        status, _, _ = self.guide_request(target="/missing")
        self.assertEqual(status, "HTTP/1.1 404 Not Found")
        status, headers, _ = self.guide_request(method="POST")
        self.assertEqual(status, "HTTP/1.1 405 Method Not Allowed")
        self.assertEqual(headers["Allow"], "GET, HEAD")
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_guide_does_not_accept_invalid_hosts_bodies_or_a_self_tunnel(self):
        local = f"Host: {self.authority_host}:{self.port}\r\n"
        cases = [
            ("GET", "/", "", b""),
            ("GET", "/", "Host: other.invalid\r\n", b""),
            ("GET", "/", local + local, b""),
            ("GET", "/", local + "Content-Length: 1\r\n", b"x"),
            ("GET", "/", local + "Content-Length: 0\r\nTransfer-Encoding: chunked\r\n", b"0\r\n\r\n"),
            ("CONNECT", f"{self.authority_host}:{self.port}", local, b""),
        ]
        for method, target, headers, body in cases:
            with self.subTest(method=method, target=target, headers=headers):
                status, _, _ = self.guide_request(method, target, headers, body)
                self.assertEqual(status, "HTTP/1.1 400 Bad Request")

    def test_external_absolute_target_is_not_replaced_by_guide_for_local_host(self):
        client = self.client()
        client.sendall(b"GET http://" + self.target + b"/ HTTP/1.1\r\n"
                       + f"Host: {self.authority_host}:{self.port}\r\n\r\n".encode())
        upstream = self.upstream()
        self.assertIn(b"Host: " + self.target + b"\r\n", receive_until(upstream, b"\r\n\r\n"))
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 6\r\n\r\norigin")
        self.assertTrue(receive_all(client).endswith(b"\r\n\r\norigin"))

    def test_idle_connect_tunnels_at_128_do_not_break_new_requests(self):
        # This process owns both loopback ends in addition to the proxy's own sockets.
        soft, hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        if soft < 320:
            if hard < 320:
                self.skipTest("128 loopback tunnels require 320 available file descriptors")
            resource.setrlimit(resource.RLIMIT_NOFILE, (320, hard))
            self.addCleanup(resource.setrlimit, resource.RLIMIT_NOFILE, (soft, hard))
        self.origin.listen(256)
        tunnels = []
        upstreams = []
        for _ in range(128):
            client = self.client()
            client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
            upstream = self.upstream()
            self.assertEqual(receive_until(client, b"\r\n\r\n"),
                             b"HTTP/1.1 200 Connection Established\r\n\r\n")
            tunnels.append(client)
            upstreams.append(upstream)

        extra = self.client()
        extra.sendall(b"GET http://" + self.target + b"/after-128 HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        extra_upstream = self.upstream()
        self.assertIn(b"GET /after-128 HTTP/1.1\r\n", receive_until(extra_upstream, b"\r\n\r\n"))
        extra_upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.assertTrue(receive_all(extra).endswith(b"\r\n\r\nok"))

    def suspend(self):
        self.proxy.stdin.write("suspend\n")
        self.proxy.stdin.flush()
        self.assertEqual(self.proxy_line(), "SUSPENDED")

    def resume(self):
        self.proxy.stdin.write("check\n")
        self.proxy.stdin.flush()
        self.assertEqual(self.proxy_line(), "RECOVERING")
        self.assertEqual(self.proxy_line(), f"READY {self.port}")

    def test_recovery_preserves_tunnel_with_activity_since_expiration(self):
        client = self.client()
        client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        receive_until(client, b"\r\n\r\n")
        self.suspend()
        client.sendall(b"live")
        self.assertEqual(receive_until(upstream, b"live"), b"live")
        self.resume()
        upstream.sendall(b"tail")
        self.assertEqual(receive_until(client, b"tail"), b"tail")
        self.assertEqual(self.stop_proxy(), "STOPPED 4 4 1 -")

    def test_listener_recovery_after_suspension_rebinds_same_port_and_accepts_traffic(self):
        old_client = self.client()
        old_client.sendall(b"CONNECT " + self.target + b" HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        old_upstream = self.upstream()
        self.assertEqual(receive_until(old_client, b"\r\n\r\n"),
                         b"HTTP/1.1 200 Connection Established\r\n\r\n")

        self.suspend()
        self.resume()
        self.assertEqual(receive_all(old_client), b"")
        self.assertEqual(receive_all(old_upstream), b"")

        client = self.client()
        client.sendall(b"GET http://" + self.target + b"/recovered HTTP/1.1\r\nHost: " + self.target + b"\r\n\r\n")
        upstream = self.upstream()
        forwarded = receive_until(upstream, b"\r\n\r\n")
        self.assertIn(b"GET /recovered HTTP/1.1\r\n", forwarded)
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        response = receive_all(client)
        self.assertTrue(response.endswith(b"\r\n\r\nok"))
        self.assertEqual(self.stop_proxy(), f"STOPPED {len(forwarded)} {len(response)} 2 -")




class IPv6ProxyIntegrationTests(ProxyIntegrationTests):
    family = socket.AF_INET6
    host = "::1"
    authority_host = "[::1]"
    arguments = ["--ipv6"]

    def test_expanded_ipv6_host_matches_the_listener_without_a_self_connection(self):
        status, _, content = self.guide_request(headers=f"Host: [0:0:0:0:0:0:0:1]:{self.port}\r\n")
        self.assertEqual(status, "HTTP/1.1 200 OK")
        self.assertIn(f"[::1]:{self.port}".encode(), content)
        self.assertIn(b'class="jp-help-host">::1</dd>', content)
        self.assertEqual(self.stop_proxy(), "STOPPED 0 0 0 -")

    def test_http_10_guide_without_host_uses_a_bracketed_ipv6_endpoint(self):
        client = self.client()
        client.sendall(b"GET / HTTP/1.0\r\n\r\n")
        response = receive_all(client)
        self.assertTrue(response.startswith(b"HTTP/1.1 200 OK\r\n"), response[:100])
        self.assertIn(f"[::1]:{self.port}".encode(), response)

    def test_ipv6_listener_forwards_hostname_targets(self):
        client = self.client()
        target = f"localhost:{self.origin.getsockname()[1]}".encode()
        client.sendall(b"GET http://" + target + b"/ HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
        upstream = self.upstream()
        self.assertIn(b"Host: " + target + b"\r\n", receive_until(upstream, b"\r\n\r\n"))
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.assertTrue(receive_all(client).endswith(b"\r\n\r\nok"))


class HTTPBodyTests(unittest.TestCase):
    binary = None

    def test_chunk_size_rejects_padding_except_before_extensions(self):
        output = subprocess.check_output([self.binary, "chunk-size"], text=True, timeout=5).splitlines()
        self.assertEqual(output, ["malformed", "malformed", "malformed", "true", "true"])

    def test_chunk_line_limit_is_independent_of_crlf_fragmentation(self):
        output = subprocess.check_output([self.binary, "chunk-boundary"], text=True, timeout=5).splitlines()
        self.assertEqual(output, ["true", "true", "true", "true", "too large", "too large"])

    def test_fixed_body_memory_stays_bounded_as_transfer_grows(self):
        peaks = []
        for mib in [1, 128]:
            output = subprocess.check_output([self.binary, "stream", str(mib)], text=True, timeout=10).split()
            self.assertEqual(output[:2], [str(mib * 1024 * 1024), "true"])
            peaks.append(int(output[2]))
        self.assertLess(peaks[1] - peaks[0], 32 * 1024 * 1024,
                        "A streaming body must not retain memory proportional to its total size")

    def test_fixed_body_preserves_fragments_and_excludes_pipelined_bytes(self):
        output = subprocess.check_output([self.binary, "fragments"], text=True, timeout=5).splitlines()
        self.assertEqual(output, ["0 false", "ab false", "cde true", "0 true"])

    def test_large_single_chunk_memory_stays_bounded_as_transfer_grows(self):
        peaks = []
        for mib, wire_bytes in [(1, 1048591), (128, 134217744)]:
            output = subprocess.check_output([self.binary, "chunked-stream", str(mib)], text=True, timeout=10).split()
            self.assertEqual(output[:2], [str(wire_bytes), "true"])
            peaks.append(int(output[2]))
        self.assertLess(peaks[1] - peaks[0], 32 * 1024 * 1024,
                        "A single chunk must not retain already-forwarded payload as it grows")

    def test_fixed_body_rejects_early_eof(self):
        output = subprocess.check_output([self.binary, "early-eof"], text=True, timeout=5).strip()
        self.assertEqual(output, "malformed")


class BackgroundExecutionTests(unittest.TestCase):
    binary = None

    def run_scenario(self, scenario):
        return subprocess.check_output([self.binary, scenario], text=True, timeout=5).splitlines()

    def test_repeated_start_and_stop_balance_one_background_task(self):
        self.assertEqual(self.run_scenario("stop"), ["1", "1"])

    def test_expiration_ends_the_task_without_automatically_starting_another(self):
        self.assertEqual(self.run_scenario("expiration"), ["1", "1"])

    def test_a_late_expiration_cannot_end_a_renewed_foreground_task(self):
        self.assertEqual(self.run_scenario("renew"), ["1", "2", "1,2"])

    def test_unavailable_background_time_does_not_end_an_invalid_task(self):
        self.assertEqual(self.run_scenario("unavailable"), ["1", ""])

    def test_immediate_expiration_does_not_leak_the_returned_task(self):
        self.assertEqual(self.run_scenario("immediate-expiration"), ["1", "1", "1", "1"])

    def test_releasing_the_owner_ends_the_background_task(self):
        self.assertEqual(self.run_scenario("release"), ["1", "1"])

    def test_expiration_notifies_callback_once(self):
        self.assertEqual(self.run_scenario("expiration-callback"), ["1", "1", "1"])

    def test_late_expiration_after_renew_does_not_notify_callback(self):
        self.assertEqual(self.run_scenario("renew-callback"), ["0", "2", "1,2"])


class ProxyReliabilityTests(unittest.TestCase):
    def start_proxy(self, *args):
        origin = socket.socket(socket.AF_INET)
        self.addCleanup(origin.close)
        origin.bind(("127.0.0.1", 0))
        origin.listen(32)
        origin.settimeout(4)
        target = f"127.0.0.1:{origin.getsockname()[1]}".encode()

        proxy = subprocess.Popen(
            [ProxyIntegrationTests.binary, *args], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        def cleanup():
            if proxy.poll() is None:
                proxy.kill()
            proxy.wait(timeout=5)
            proxy.stdin.close()
            proxy.stdout.close()
        self.addCleanup(cleanup)
        readable, _, _ = select.select([proxy.stdout], [], [], 5)
        self.assertTrue(readable, "Proxy did not report ready")
        ready = proxy.stdout.readline().rstrip()
        self.assertTrue(ready.startswith("READY "), ready)
        port = int(ready.split()[1])
        return origin, target, proxy, port

    def connect(self, port):
        conn = socket.create_connection(("127.0.0.1", port), timeout=4)
        self.addCleanup(conn.close)
        return conn

    def accept(self, origin):
        conn, _ = origin.accept()
        conn.settimeout(4)
        self.addCleanup(conn.close)
        return conn

    def open_tunnel(self, origin, target, port):
        client = self.connect(port)
        client.sendall(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
        upstream = self.accept(origin)
        self.assertEqual(receive_until(client, b"\r\n\r\n"),
                         b"HTTP/1.1 200 Connection Established\r\n\r\n")
        return client, upstream

    def test_capacity_evicts_oldest_idle_tunnel_while_preserving_active_tunnel(self):
        origin, target, _, port = self.start_proxy("--max-peers", "2", "--evict-idle-ms", "150")
        idle_client, idle_upstream = self.open_tunnel(origin, target, port)
        time.sleep(0.2)
        active_client, active_upstream = self.open_tunnel(origin, target, port)
        active_client.sendall(b"ping")
        self.assertEqual(receive_until(active_upstream, b"ping"), b"ping")

        fresh = self.connect(port)
        fresh.sendall(b"GET http://" + target + b"/ok HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
        fresh_upstream = self.accept(origin)
        self.assertIn(b"GET /ok HTTP/1.1\r\n", receive_until(fresh_upstream, b"\r\n\r\n"))
        fresh_upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        self.assertTrue(receive_all(fresh).endswith(b"\r\n\r\nok"))

        self.assertEqual(receive_all(idle_client), b"")
        self.assertEqual(receive_all(idle_upstream), b"")

        active_upstream.sendall(b"pong")
        self.assertEqual(receive_until(active_client, b"pong"), b"pong")

    def test_half_closed_idle_tunnel_expires_sooner_than_full_idle_tunnel(self):
        origin, target, _, port = self.start_proxy("--half-close-ms", "200", "--idle-ms", "60000")
        full_client, full_upstream = self.open_tunnel(origin, target, port)
        half_client, half_upstream = self.open_tunnel(origin, target, port)
        half_client.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(half_upstream), b"")

        half_client.settimeout(3)
        self.assertEqual(receive_all(half_client), b"")

        full_client.sendall(b"alive")
        self.assertEqual(receive_until(full_upstream, b"alive"), b"alive")

    def test_capacity_preserves_pending_http_response(self):
        origin, target, _, port = self.start_proxy("--max-peers", "1", "--evict-idle-ms", "150")
        client = self.connect(port)
        client.sendall(b"GET http://" + target + b"/slow HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
        upstream = self.accept(origin)
        receive_until(upstream, b"\r\n\r\n")
        time.sleep(0.25)
        self.assert_at_capacity(port)
        upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 4\r\n\r\ndone")
        self.assertTrue(receive_all(client).endswith(b"\r\n\r\ndone"))

    def assert_at_capacity(self, port):
        extra = self.connect(port)
        try:
            extra.sendall(f"GET / HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n\r\n".encode())
            self.assertEqual(extra.recv(1), b"")
        except (ConnectionResetError, BrokenPipeError):
            pass

    def test_new_half_close_has_its_own_grace_at_capacity(self):
        origin, target, _, port = self.start_proxy("--max-peers", "1", "--evict-idle-ms", "400")
        client, upstream = self.open_tunnel(origin, target, port)
        time.sleep(0.55)
        client.shutdown(socket.SHUT_WR)
        self.assertEqual(receive_all(upstream), b"")
        self.assert_at_capacity(port)
        upstream.sendall(b"tail")
        self.assertEqual(receive_until(client, b"tail"), b"tail")

    def test_header_deadline_is_not_extended_by_partial_reads(self):
        _, _, _, port = self.start_proxy("--pre-ready-ms", "500")
        client = self.connect(port)
        for fragment in [b"GET ", b"http", b"://", b"127"]:
            client.sendall(fragment)
            time.sleep(0.22)
        self.assertTrue(select.select([client], [], [], 0.65)[0])
        self.assertEqual(client.recv(1), b"")

    def test_timer_gap_alone_does_not_close_a_quiet_tunnel(self):
        origin, target, _, port = self.start_proxy("--suspension-gap-ms", "500")
        client, upstream = self.open_tunnel(origin, target, port)
        self.assertFalse(select.select([client], [], [], 1.3)[0])
        upstream.sendall(b"tail")
        self.assertEqual(receive_until(client, b"tail"), b"tail")

    def test_session_recovery_preserves_totals_and_ignores_stale_events(self):
        output = subprocess.check_output([ProxyIntegrationTests.binary, "--sessions"], text=True, timeout=5)
        self.assertEqual(output.splitlines(), [
            "recovery true true", "resumed 192.168.42.19:8080 true", "stopping true",
            "failed true true", "new false true true",
        ])

    def test_snapshot_retains_latest_50_and_counts_older_active_traffic(self):
        origin, target, proxy, port = self.start_proxy("--snapshots")
        oldest, peer = self.open_tunnel(origin, target, port)
        uploaded, downloaded = 0, 0
        rows = []
        for i in range(50):
            method = f"M{i}"
            with self.connect(port) as client:
                client.sendall(method.encode() + b" http://" + target + b"/ HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
                with self.accept(origin) as upstream:
                    request = receive_until(upstream, b"\r\n\r\n")
                    upstream.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    response = receive_all(client)
                self.assertTrue(response.endswith(b"\r\n\r\nok"))
                uploaded += len(request)
                downloaded += len(response)
                rows.insert(0, f"{method}:{len(request) + len(response)}")
        oldest.sendall(b"live")
        self.assertEqual(receive_until(peer, b"live"), b"live")
        expected = f"TRAFFIC {uploaded + 4} {downloaded} " + ",".join(rows)
        for _ in range(4):
            self.assertTrue(select.select([proxy.stdout], [], [], 3)[0])
            snapshot = proxy.stdout.readline().rstrip()
            if snapshot == expected:
                break
        self.assertEqual(snapshot, expected)

    def test_file_descriptor_limit_helper_preserves_and_sizes_peer_capacity(self):
        output = subprocess.check_output(
            [ProxyIntegrationTests.binary, "--fd-limit"], text=True, timeout=5
        ).splitlines()
        self.assertEqual(len(output), 2, output)
        self.assertGreaterEqual(int(output[0]), 256)
        self.assertEqual(output[1], "16,32,64,309,512")

    def test_concurrent_large_downloads_do_not_drop_foreground_requests(self):
        origin, target, _, port = self.start_proxy()
        origin.listen(64)
        payload = bytes(range(256)) * (16 * 1024)  # 4 MiB per download stream
        expected = hashlib.sha256(payload).digest()

        def serve_origin(expected_connections):
            def handle(conn):
                try:
                    conn.settimeout(10)
                    first = conn.recv(2, socket.MSG_WAITALL)
                    if first == b"GE":
                        receive_until(conn, b"\r\n\r\n")
                        conn.sendall(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
                    else:
                        self.assertEqual(first, b"DL")
                        conn.sendall(payload)
                        conn.shutdown(socket.SHUT_WR)
                finally:
                    conn.close()

            with ThreadPoolExecutor(max_workers=24) as pool:
                accepted = []
                for _ in range(expected_connections):
                    conn, _ = origin.accept()
                    accepted.append(pool.submit(handle, conn))
                for fut in accepted:
                    fut.result(timeout=15)

        def download_stream():
            conn = socket.create_connection(("127.0.0.1", port), timeout=10)
            try:
                conn.sendall(b"CONNECT " + target + b" HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
                head = receive_until(conn, b"\r\n\r\n")
                _, rest = head.split(b"\r\n\r\n", 1)
                conn.sendall(b"DL")
                data = rest + receive_all(conn)
                conn.shutdown(socket.SHUT_WR)
                self.assertEqual(len(data), len(payload))
                self.assertEqual(hashlib.sha256(data).digest(), expected)
            finally:
                conn.close()

        def foreground_request():
            conn = socket.create_connection(("127.0.0.1", port), timeout=10)
            try:
                conn.sendall(b"GET http://" + target + b"/fg HTTP/1.1\r\nHost: " + target + b"\r\n\r\n")
                self.assertTrue(receive_all(conn).endswith(b"\r\n\r\nok"))
            finally:
                conn.close()

        downloads = 4
        requests = 20
        with ThreadPoolExecutor(max_workers=26) as pool:
            server_future = pool.submit(serve_origin, downloads + requests)
            work = [pool.submit(download_stream) for _ in range(downloads)]
            work += [pool.submit(foreground_request) for _ in range(requests)]
            for fut in work:
                fut.result(timeout=15)
            server_future.result(timeout=15)

    def test_timer_delay_does_not_kill_actively_transferring_tunnel(self):
        # A 500ms gap threshold forces the 1s tick to observe elapsed >= suspensionGap
        # (simulating iOS timer coalescing) while the tunnel is actively sending data.
        origin, target, _, port = self.start_proxy("--suspension-gap-ms", "500")
        client, upstream = self.open_tunnel(origin, target, port)
        for i in range(9):
            token = f"msg-{i}".encode()
            client.sendall(token)
            self.assertEqual(receive_until(upstream, token), token)
            upstream.sendall(token)
            self.assertEqual(receive_until(client, token), token)
            time.sleep(0.15)


class InterfaceTypeTests(unittest.TestCase):
    binary = None

    def is_wifi(self, interface):
        return subprocess.check_output([self.binary, interface], text=True, timeout=5).strip()

    def test_vpn_tunnels_are_not_wifi_even_when_their_underlying_transport_is_wifi(self):
        for interface in ["utun3", "ipsec0"]:
            with self.subTest(interface=interface):
                self.assertEqual(self.is_wifi(interface), "0")

    def test_only_infrastructure_wifi_is_classified_as_wifi(self):
        for interface, expected in [("en5", "1"), ("pdp_ip0", "0"), ("awdl0", "0")]:
            with self.subTest(interface=interface):
                self.assertEqual(self.is_wifi(interface), expected)

    def test_failed_interface_queries_do_not_produce_wifi_choices(self):
        for interface in ["flags-failed", "type-failed"]:
            with self.subTest(interface=interface):
                self.assertEqual(self.is_wifi(interface), "0")


class ListenerAddressTests(unittest.TestCase):
    def test_ipv6_only_networks_keep_interface_priority_and_exclude_vpn_and_unusable_addresses(self):
        choices = subprocess.check_output(
            [ProxyIntegrationTests.binary, "--ipv6-selection"], text=True, timeout=5
        ).splitlines()
        self.assertEqual(choices, [
            "2001:db8:1::2,2001:db8:2::2", "[2001:db8:1::2]:8080",
            "192.168.42.19,2001:db8:2::2", "192.168.42.19:8080",
            "2001:db8:1::2", "[2001:db8:1::2]:8080",
            "169.254.10.2", "169.254.10.2:8080",
            "192.168.42.19", "192.168.42.19:8080",
            "192.168.42.19", "192.168.42.19:8080",
            "192.168.42.19", "192.168.42.19:8080",
            "fd00:1::1,2001:db8:1::2,2001:db8:2::2", "[fd00:1::1]:8080",
            "2001:db8:2::2", "[2001:db8:2::2]:8080",
            "", "-",
        ])

    def test_automatic_listener_prefers_hotspot_then_wifi_then_cellular(self):
        addresses = subprocess.check_output(
            [ProxyIntegrationTests.binary, "--listener-addresses"], text=True, timeout=5
        ).splitlines()
        self.assertEqual(addresses, ["192.168.42.19", "192.0.0.1", "100.64.10.3", "-"])

    def test_cellular_listener_survives_address_reordering_on_the_same_sim(self):
        output = subprocess.check_output(
            [ProxyIntegrationTests.binary, "--cellular-liveness"], text=True, timeout=5
        ).splitlines()
        self.assertEqual(output, ["active", "active", "lost", "lost", "lost"])

    def test_switching_data_lines_invalidates_only_the_old_cellular_selection(self):
        choices = subprocess.check_output(
            [ProxyIntegrationTests.binary, "--cellular-selection"], text=True, timeout=5
        ).splitlines()
        self.assertEqual(choices, [
            "192.168.42.19,100.64.10.3", "second",
            "192.168.42.19,100.64.20.4", "first",
            "-", "192.168.42.19", "-", "-",
        ])

    def test_start_rejects_an_interface_without_the_selected_address(self):
        non_loopback = next(name for _, name in socket.if_nameindex() if not name.startswith("lo"))
        for interface in [non_loopback, "jp_missing"]:
            with self.subTest(interface=interface):
                output = subprocess.check_output(
                    [ProxyIntegrationTests.binary, "--interface", interface], input="\n", text=True, timeout=5
                ).splitlines()
                self.assertEqual(len(output), 1, output)
                self.assertTrue(output[0].startswith("STOPPED 0 0 0 "), output)
                self.assertFalse(output[0].endswith(" -"), output)


if __name__ == "__main__":
    root = Path(__file__).resolve().parent.parent
    test_output = root / "build" / "Tests"
    test_output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="justproxy-tests-", dir=test_output) as temp:
        binary = Path(temp) / "ProxyHarness"
        sources = sorted((root / "JustProxy" / "Proxy").glob("*.swift"))
        subprocess.run(["xcrun", "swiftc", "-parse-as-library", *sources, root / "Tests" / "ProxyHarness.swift",
                        "-o", binary], check=True)
        ProxyIntegrationTests.binary = binary
        shutil.copyfile(root / "JustProxy" / "Proxy" / "ConnectionGuide.html", Path(temp) / "ConnectionGuide.html")
        interface_binary = Path(temp) / "InterfaceTypesHarness"
        subprocess.run(["xcrun", "clang", "-Wall", "-Wextra", "-Werror",
                        root / "Tests" / "InterfaceTypesHarness.c", "-o", interface_binary], check=True)
        InterfaceTypeTests.binary = interface_binary
        background_binary = Path(temp) / "BackgroundExecutionHarness"
        subprocess.run(["xcrun", "swiftc", "-parse-as-library",
                        root / "JustProxy" / "BackgroundExecution.swift",
                        root / "Tests" / "BackgroundExecutionHarness.swift", "-o", background_binary], check=True)
        BackgroundExecutionTests.binary = background_binary
        body_binary = Path(temp) / "HTTPBodyHarness"
        subprocess.run(["xcrun", "swiftc", "-parse-as-library",
                        root / "JustProxy" / "Proxy" / "HTTPMessage.swift",
                        root / "JustProxy" / "Proxy" / "LocalAddress.swift",
                        root / "Tests" / "HTTPBodyHarness.swift", "-o", body_binary], check=True)
        HTTPBodyTests.binary = body_binary
        unittest.main(verbosity=2)
