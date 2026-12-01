"""Exercise the outgoing connection without ESP32 hardware."""
import socket
import time

from ..src.connector import IoTAgentConnector
from ..src.protocol import MSG_TYPE_EVENT, MessageFrame


def test_outbound_reconnects_and_rejects_wrong_device():
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        listener.settimeout(3)
        transport = IoTAgentConnector("127.0.0.1", listener.getsockname()[1], "test-token", "0123456789ab")
        received = []
        transport.set_event_callback(received.append)
        transport.start()
        try:
            for identity in (b"000000000000", b"0123456789ab", b"0123456789ab"):
                with listener.accept()[0] as peer:
                    peer.settimeout(3)
                    with peer.makefile("rb") as stream:
                        assert stream.readline() == b"ROSE/1 test-token\n"
                    peer.sendall(b"ROSE/1 " + identity + b"\n")
                    if identity == b"000000000000":
                        assert peer.recv(1) == b""
                        assert not transport.is_connected()
                        continue
                    frame = MessageFrame(1, MSG_TYPE_EVENT, 1, len(received), 0, b"\xfe")
                    peer.sendall(frame.to_bytes())
                    deadline = time.monotonic() + 2
                    while len(received) <= frame.cmd_id and time.monotonic() < deadline:
                        time.sleep(0.01)
                    assert received[-1] == frame
        finally:
            transport.stop()
        assert transport.generation == 2
        assert not transport.is_connected()
