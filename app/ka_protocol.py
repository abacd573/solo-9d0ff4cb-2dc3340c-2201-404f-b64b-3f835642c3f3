"""空闲保活演练用的报文协议（全部为真实 UDP 数据报）。

上行报文（样例终端 -> 出口映射入口）::

    0   4  magic = b'UPLK'
    4   1  version
    5   1  kind（1=业务包, 2=保活包）
    6   4  drill_id（本次演练编号 uint32）
    10  4  seq
    14  8  send_ns（终端 monotonic 纳秒）
    22  2  body_len
    24  N  body（确定性填充）

下行探测（采集端/网页 -> 映射端口）::

    0   4  magic = b'PRB1'
    4   1  version
    5   4  probe_id（uint32）
    9   4  drill_id
    13  8  send_ns
    21  N  body

探测包里带 probe_id，出口转发后由终端原样读回，页面据此确认
“这一笔探测”是否在终端实收，而不只是出口“尝试转发”。
"""

from __future__ import annotations

import struct

from .protocol import fill_body

UPLINK_MAGIC = b"UPLK"
PROBE_MAGIC = b"PRB1"
PROTOCOL_VERSION = 1

KIND_SERVICE = 1
KIND_KEEPALIVE = 2

UPLINK_HEADER = struct.Struct("!4sBBIIQH")
PROBE_HEADER = struct.Struct("!4sBIIQ")

UPLINK_HEADER_SIZE = UPLINK_HEADER.size  # 24
PROBE_HEADER_SIZE = PROBE_HEADER.size    # 21


def encode_uplink(drill_id: int, seq: int, kind: int, body_len: int = 32,
                  send_ns: int | None = None) -> bytes:
    import time

    body_len = max(0, min(int(body_len), 0xFFFF))
    header = UPLINK_HEADER.pack(
        UPLINK_MAGIC,
        PROTOCOL_VERSION,
        int(kind) & 0xFF,
        int(drill_id) & 0xFFFFFFFF,
        int(seq) & 0xFFFFFFFF,
        send_ns if send_ns is not None else time.monotonic_ns(),
        body_len,
    )
    return header + fill_body(body_len)


def decode_uplink(packet: bytes) -> dict | None:
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < UPLINK_HEADER_SIZE:
        return None
    magic, version, kind, drill_id, seq, send_ns, body_len = UPLINK_HEADER.unpack_from(packet, 0)
    if magic != UPLINK_MAGIC or version != PROTOCOL_VERSION:
        return None
    if kind not in (KIND_SERVICE, KIND_KEEPALIVE):
        return None
    return {
        "kind": kind,
        "drill_id": drill_id,
        "seq": seq,
        "send_ns": send_ns,
        "body_len": body_len,
        "total_len": len(packet),
    }


def encode_probe(drill_id: int, probe_id: int, body_len: int = 32,
                 send_ns: int | None = None) -> bytes:
    import time

    body_len = max(0, min(int(body_len), 0xFFFF))
    header = PROBE_HEADER.pack(
        PROBE_MAGIC,
        PROTOCOL_VERSION,
        int(probe_id) & 0xFFFFFFFF,
        int(drill_id) & 0xFFFFFFFF,
        send_ns if send_ns is not None else time.monotonic_ns(),
    )
    return header + fill_body(body_len)


def decode_probe(packet: bytes) -> dict | None:
    if not isinstance(packet, (bytes, bytearray)) or len(packet) < PROBE_HEADER_SIZE:
        return None
    magic, version, probe_id, drill_id, send_ns = PROBE_HEADER.unpack_from(packet, 0)
    if magic != PROBE_MAGIC or version != PROTOCOL_VERSION:
        return None
    return {
        "probe_id": probe_id,
        "drill_id": drill_id,
        "send_ns": send_ns,
        "total_len": len(packet),
    }
