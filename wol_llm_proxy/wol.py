"""Wake-on-LAN magic packet. Ported from PaperlessBrain `services/wol.py`."""

from __future__ import annotations

import re
import socket


def broadcast_for(server_url: str) -> str:
    """`http://192.168.1.20:11434` → `192.168.1.255`; unknown → limited broadcast.

    Only a fallback: the config names the broadcast address explicitly."""
    m = re.search(r"(\d+\.\d+\.\d+)\.\d+", server_url or "")
    return f"{m.group(1)}.255" if m else "255.255.255.255"


def magic_packet(mac: str) -> bytes:
    raw = bytes.fromhex(mac.replace(":", "").replace("-", ""))
    if len(raw) != 6:
        raise ValueError(f"not a MAC address: {mac!r}")
    return b"\xff" * 6 + raw * 16


def send_magic_packet(mac: str, broadcast: str, port: int = 9) -> None:
    packet = magic_packet(mac)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.sendto(packet, (broadcast, port))
