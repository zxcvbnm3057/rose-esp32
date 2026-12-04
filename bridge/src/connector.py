"""Outbound transport for the existing IoT Agent frame receiver."""
import logging
import re
import socket
import threading
import time

from .server import IoTAgentServer, enable_keepalive

LOGGER = logging.getLogger(__name__)
MAX_RECONNECT_DELAY = 2.0


class IoTAgentConnector(IoTAgentServer):
    def __init__(self, host, port, token, expected_id=None):
        super().__init__(host, port)
        self._wake_r.close()
        self._wake_w.close()
        self._stop = threading.Event()
        self._token = token
        self.device_id = None
        self.generation = 0
        self._expected_id = expected_id

    def start(self):
        if self.running:
            return
        self._stop.clear()
        self.running = True
        if not self.host:
            return
        if not re.fullmatch(r"[!-~]{1,64}", self._token):
            self.running = False
            raise ValueError("Invalid Rose access token")
        self._server_thread = threading.Thread(target=self._server_loop, daemon=True)
        self._server_thread.start()

    def stop(self):
        self.running = False
        self._stop.set()
        with self._lock:
            if self.client_socket:
                try:
                    self.client_socket.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                self._handle_disconnect()
        if self._server_thread:
            self._server_thread.join()
            self._server_thread = None

    def _server_loop(self):
        delay = 0.5
        while self.running:
            try:
                with socket.create_connection((self.host, self.port), timeout=2) as sock:
                    sock.sendall(f"ROSE/1 {self._token}\n".encode("ascii"))
                    response = bytearray()
                    deadline = time.monotonic() + 2
                    for _ in range(20):
                        sock.settimeout(max(0.001, deadline - time.monotonic()))
                        char = sock.recv(1)
                        if not char:
                            break
                        response.extend(char)
                        if char == b"\n":
                            break
                    matched = re.fullmatch(rb"ROSE/1 ([0-9a-f]{12})\n", response)
                    if not matched:
                        raise OSError("ESP32 rejected the handshake")
                    device_id = matched[1].decode("ascii")
                    if self._expected_id and self._expected_id != device_id:
                        raise OSError("Unexpected ESP32 identity")
                    enable_keepalive(sock)
                    with self._lock:
                        if not self.running:
                            break
                        self.device_id = device_id
                        self.generation += 1
                        self.client_socket = sock
                        self.client_address = sock.getpeername()
                        self.connected = True
                    delay = 0.5
                    self._client_handler(sock)
            except OSError as exc:
                LOGGER.debug("Rose TCP %s:%s: %s", self.host, self.port, exc)
            if self._stop.wait(delay):
                break
            delay = min(delay * 2, MAX_RECONNECT_DELAY)
