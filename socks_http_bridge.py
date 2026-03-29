"""
Lokaler HTTP-CONNECT auf 127.0.0.1 → Upstream SOCKS5 mit Auth + rdns (wie socks5h).

Playwright/Chromium unterstützt kein SOCKS5 mit Benutzername/Passwort; der Browser spricht nur
http://127.0.0.1:PORT ohne Auth — hier wird per PySocks zum Decodo-Gate getunnelt.
"""
from __future__ import annotations

import select
import socket
import sys
import threading
from typing import Any, Callable
from urllib.parse import urlparse

try:
    import socks as socks_mod
except ImportError as e:
    raise ImportError("PySocks fehlt: pip install PySocks") from e


def _parse_connect_target(target: str) -> tuple[str, int]:
    target = target.strip()
    if target.startswith("["):
        end = target.index("]")
        host = target[1:end]
        port = int(target[end + 2 :])
        return host, int(port)
    host, port_s = target.rsplit(":", 1)
    return host, int(port_s)


def _tunnel_bidirectional(client: socket.socket, remote: socket.socket) -> None:
    """Bidirektional tunneln bis eine Seite EOF."""
    sockets = [client, remote]
    try:
        while sockets:
            readable, _, _ = select.select(sockets, [], [], 600)
            if not readable:
                break
            for s in readable:
                data = s.recv(65536)
                if not data:
                    return
                other = remote if s is client else client
                other.sendall(data)
    except OSError:
        pass


class SocksHttpBridge:
    """Nur HTTP CONNECT; Upstream SOCKS5."""

    def __init__(self, playwright_proxy: dict[str, Any]) -> None:
        srv = playwright_proxy.get("server") or ""
        low = srv.lower()
        if not low.startswith(("socks5://", "socks4://")):
            raise ValueError("SocksHttpBridge: nur SOCKS5/SOCKS4 in server")
        u = urlparse(srv)
        if not u.hostname:
            raise ValueError("SocksHttpBridge: hostname fehlt")
        self._upstream_host = u.hostname
        self._upstream_port = u.port or 1080
        self._socks5 = "socks5" in low
        self._username = playwright_proxy.get("username")
        self._password = playwright_proxy.get("password") or ""
        self._sock: socket.socket | None = None
        self._running = False
        self.local_port: int = 0
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        self._sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self._sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self._sock.bind(("127.0.0.1", 0))
        self._sock.listen(128)
        self.local_port = self._sock.getsockname()[1]
        self._running = True
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while self._running:
            try:
                self._sock.settimeout(1.0)
                try:
                    client, _ = self._sock.accept()
                except socket.timeout:
                    continue
                client.settimeout(300)
                threading.Thread(target=self._handle_client, args=(client,), daemon=True).start()
            except OSError:
                break

    def _handle_client(self, client: socket.socket) -> None:
        remote: socket.socket | None = None
        try:
            buf = b""
            while b"\r\n\r\n" not in buf and len(buf) < 65536:
                chunk = client.recv(4096)
                if not chunk:
                    return
                buf += chunk
            header_end = buf.index(b"\r\n\r\n")
            first = buf[:header_end].decode("latin-1", errors="replace")
            lines = first.split("\r\n")
            if not lines:
                return
            parts = lines[0].split()
            if len(parts) < 2 or parts[0].upper() != "CONNECT":
                client.sendall(b"HTTP/1.1 405 Method Not Allowed\r\n\r\n")
                return
            dest_host, dest_port = _parse_connect_target(parts[1])

            remote = socks_mod.socksocket(socket.AF_INET, socket.SOCK_STREAM)
            remote.settimeout(120)
            ptype = socks_mod.SOCKS5 if self._socks5 else socks_mod.SOCKS4
            remote.set_proxy(
                ptype,
                self._upstream_host,
                self._upstream_port,
                rdns=True,
                username=self._username,
                password=self._password,
            )
            remote.connect((dest_host, dest_port))
            client.sendall(b"HTTP/1.1 200 Connection established\r\n\r\n")
            _tunnel_bidirectional(client, remote)
        except Exception as e:
            sys.stderr.write(f"[socks-bridge] CONNECT fehlgeschlagen: {e!r}\n")
            try:
                client.sendall(b"HTTP/1.1 502 Bad Gateway\r\n\r\n")
            except OSError:
                pass
        finally:
            try:
                client.close()
            except OSError:
                pass
            if remote:
                try:
                    remote.close()
                except OSError:
                    pass

    def stop(self) -> None:
        self._running = False
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None


def playwright_proxy_from_socks5(cfg: dict[str, Any]) -> tuple[dict[str, Any], Callable[[], None]]:
    bridge = SocksHttpBridge(cfg)
    bridge.start()
    return {"server": f"http://127.0.0.1:{bridge.local_port}"}, bridge.stop
