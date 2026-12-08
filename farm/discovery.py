"""Find the boss on the local network without typing an address.

The worker broadcasts a question; the boss answers by unicast. Windows Firewall accepts
a unicast reply to a broadcast the machine itself just sent, so workers need no inbound
rule and no administrator rights. Networks that drop broadcasts can still pin the
address with "boss" in worker.json.
"""

import json
import socket
import threading
import time

PORT = 47811
ASK = b"CATIA-FARM-WHERE-IS-BOSS?"


def local_ip(target="10.255.255.255"):
    """The address of the interface that would reach `target` (no packet is sent)."""
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        s.connect((target, 1))
        return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"
    finally:
        s.close()


def serve(http_port, stop=None, port=PORT):
    """Boss side: answer every question with the HTTP address reachable from the asker."""
    stop = stop or threading.Event()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind(("", port))
    sock.settimeout(0.5)
    try:
        while not stop.is_set():
            try:
                data, addr = sock.recvfrom(512)
            except socket.timeout:
                continue
            if data.strip() != ASK:
                continue
            url = f"http://{local_ip(addr[0])}:{http_port}"
            sock.sendto(json.dumps({"farm": "catia", "url": url}).encode(), addr)
    finally:
        sock.close()


def find(timeout=3.0, port=PORT, targets=("255.255.255.255", "<broadcast>")):
    """Worker side: return the boss URL or None."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.3)
    try:
        until = time.monotonic() + timeout
        while time.monotonic() < until:
            for target in targets:
                try:
                    sock.sendto(ASK, (target, port))
                except OSError:
                    continue
            try:
                data, _ = sock.recvfrom(512)
                answer = json.loads(data)
                if answer.get("farm") == "catia":
                    return answer["url"]
            except (socket.timeout, ValueError):
                continue
        return None
    finally:
        sock.close()
