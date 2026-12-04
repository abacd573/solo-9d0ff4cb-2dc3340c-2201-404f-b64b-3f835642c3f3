"""出口映射（NAT 空闲超时）与保活调度的纯逻辑层。

规则（与需求一一对应，可脱离 socket 单测）：

1. **收到首个业务包才建立映射**：``on_business`` 在某个终端源地址第一次
   发来业务包时创建映射；在此之前到达的保活包不会创建映射（``on_keepalive``
   找不到有效映射就返回 None，并由调用方计为孤立保活）。
2. **只有实收到业务包/保活包才续期**：续期只发生在 ``on_business`` /
   ``on_keepalive`` 被调用时，入参 ``now`` 是出口**实际收到**该报文的时刻；
   出口发出探测、终端自己记录“已发送”都不算续期。
3. **空闲到期**：``now - last_activity_at >= idle_timeout_s`` 即失效；
   ``expire_due`` 把到期时刻精确记为 ``last_activity_at + idle_timeout_s``。
4. **到期后由下一笔业务包重建**：旧映射失效后，新的业务包（通常来自终端
   换过的源端口）会生成新一代映射、分配新的映射端口。
5. **探测只在目标端口映射仍有效时转发**：``find_by_port`` + ``is_active``
   由探测处理线程在收到探测的当下判断。

``MappingStore`` 不做 socket 绑定，映射端口由外部 ``port_factory`` 分配；
这样策略与计时可以用假时钟精确测试（见 tests/test_keepalive.py）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass, field
from typing import Callable, Optional

EPSILON = 1e-9


@dataclass
class Mapping:
    generation: int
    terminal_addr: tuple
    mapping_port: int
    idle_timeout_s: float
    created_at: float
    last_activity_at: float
    expired_at: Optional[float] = None
    business_received: int = 0
    keepalives_received: int = 0
    probes_forwarded: int = 0
    probes_rejected: int = 0
    probe_log: list = field(default_factory=list)

    def is_active(self, now: float) -> bool:
        if self.expired_at is not None:
            return False
        return (now - self.last_activity_at) < self.idle_timeout_s - EPSILON

    def expires_at(self) -> float:
        """按最近一次真实收到报文计算的名义到期时刻。"""
        return self.last_activity_at + self.idle_timeout_s

    def renew(self, now: float, kind: str) -> None:
        self.last_activity_at = max(self.last_activity_at, now)
        self.expired_at = None
        if kind == "business":
            self.business_received += 1
        elif kind == "keepalive":
            self.keepalives_received += 1

    def snapshot(self, now: float, t0: float) -> dict:
        st = "active" if self.is_active(now) else "expired"
        expired_at = self.expired_at
        if expired_at is None and st == "expired":
            expired_at = self.expires_at()
        return {
            "generation": self.generation,
            "terminal_port": self.terminal_addr[1],
            "terminal_addr": f"{self.terminal_addr[0]}:{self.terminal_addr[1]}",
            "mapping_port": self.mapping_port,
            "state": st,
            "created_ms": round((self.created_at - t0) * 1000.0, 1),
            "last_activity_ms": round((self.last_activity_at - t0) * 1000.0, 1),
            "expires_in_s": round(max(0.0, self.expires_at() - now), 2),
            "expired_at_ms": (
                round((expired_at - t0) * 1000.0, 1) if expired_at is not None else None
            ),
            "idle_timeout_s": self.idle_timeout_s,
            "business_received": self.business_received,
            "keepalives_received": self.keepalives_received,
            "probes_forwarded": self.probes_forwarded,
            "probes_rejected": self.probes_rejected,
        }


class MappingStore:
    """一个演练内的全部映射（按创建先后保存）。"""

    def __init__(self, idle_timeout_s: float,
                 port_factory: Callable[[int], int]):
        if idle_timeout_s <= 0:
            raise ValueError("idle_timeout_s must be > 0")
        self.idle_timeout_s = float(idle_timeout_s)
        self._port_factory = port_factory
        self._mappings: list[Mapping] = []
        self._lock = threading.RLock()
        self.created = 0
        self.expired = 0
        self.orphan_keepalives = 0
        self.rebuilds = 0

    # ------------------------------------------------------------------
    def on_business(self, terminal_addr: tuple, now: float) -> tuple[Mapping, bool]:
        """收到业务包：有效映射则续期，否则（含已到期）建立新一代映射。"""
        with self._lock:
            mapping = self._find_active_by_addr(terminal_addr, now)
            if mapping is not None:
                mapping.renew(now, "business")
                return mapping, False

            # 是否因旧映射到期而重建，仅用于报告/页面说明
            had_previous = any(m.terminal_addr == terminal_addr for m in self._mappings)
            generation = len(self._mappings) + 1
            port = self._port_factory(generation)
            mapping = Mapping(
                generation=generation,
                terminal_addr=terminal_addr,
                mapping_port=port,
                idle_timeout_s=self.idle_timeout_s,
                created_at=now,
                last_activity_at=now,
                business_received=1,
            )
            self._mappings.append(mapping)
            self.created += 1
            if had_previous or len(self._mappings) > 1:
                self.rebuilds += 1
            return mapping, True

    def on_keepalive(self, terminal_addr: tuple, now: float) -> Optional[Mapping]:
        """收到保活包：只续期已存在的有效映射；绝不创建映射。"""
        with self._lock:
            mapping = self._find_active_by_addr(terminal_addr, now)
            if mapping is None:
                self.orphan_keepalives += 1
                return None
            mapping.renew(now, "keepalive")
            return mapping

    def expire_due(self, now: float) -> list[Mapping]:
        """把已到期的映射标记为 expired，返回本次新到期的列表。"""
        newly = []
        with self._lock:
            for mapping in self._mappings:
                if mapping.expired_at is not None:
                    continue
                if now - mapping.last_activity_at >= self.idle_timeout_s - EPSILON:
                    mapping.expired_at = mapping.expires_at()
                    self.expired += 1
                    newly.append(mapping)
        return newly

    # ------------------------------------------------------------------
    def _find_active_by_addr(self, terminal_addr: tuple, now: float) -> Optional[Mapping]:
        for mapping in reversed(self._mappings):
            if mapping.terminal_addr == terminal_addr and mapping.is_active(now):
                return mapping
        return None

    def find_by_port(self, mapping_port: int) -> Optional[Mapping]:
        with self._lock:
            for mapping in reversed(self._mappings):
                if mapping.mapping_port == int(mapping_port):
                    return mapping
        return None

    def latest(self) -> Optional[Mapping]:
        with self._lock:
            return self._mappings[-1] if self._mappings else None

    def previous(self) -> Optional[Mapping]:
        with self._lock:
            return self._mappings[-2] if len(self._mappings) >= 2 else None

    def all(self) -> list[Mapping]:
        with self._lock:
            return list(self._mappings)

    def active(self, now: float) -> list[Mapping]:
        with self._lock:
            return [m for m in self._mappings if m.is_active(now)]

    def snapshot(self, now: float, t0: float) -> dict:
        with self._lock:
            mappings = [m.snapshot(now, t0) for m in self._mappings]
            latest = mappings[-1] if mappings else None
            previous = mappings[-2] if len(mappings) >= 2 else None
        return {
            "mappings": mappings,
            "latest": latest,
            "previous": previous,
            "created": self.created,
            "expired": self.expired,
            "rebuilds": self.rebuilds,
            "orphan_keepalives": self.orphan_keepalives,
            "active_count": sum(1 for m in mappings if m["state"] == "active"),
        }


# ----------------------------------------------------------------------
# 保活调度（终端侧）：固定周期 vs 推迟到临近到期
# ----------------------------------------------------------------------
KEEPALIVE_MODES = ("fixed", "deferred")
MIN_KEEPALIVE_GAP = 0.15


def keepalive_gap(mode: str, interval_s: float, idle_timeout_s: float,
                  lead_s: float) -> float:
    """返回相邻两次保活包的最小间隔。

    - ``fixed``：按用户设定的固定周期；
    - ``deferred``：距最近一次上行（业务或保活）``idle_timeout - lead`` 秒时
      才发，即把保活推迟到临近到期；``lead`` 是预留的到达余量。
    """
    if mode == "fixed":
        return max(MIN_KEEPALIVE_GAP, float(interval_s))
    if mode == "deferred":
        return max(MIN_KEEPALIVE_GAP, float(idle_timeout_s) - float(lead_s))
    raise ValueError(f"unknown keepalive mode: {mode!r}")


def should_send_keepalive(now: float, last_uplink_at: Optional[float],
                          gap_s: float, idle_timeout_s: float,
                          has_mapping: bool) -> bool:
    """终端是否应在当下发保活。

    前提：已有映射（业务包已发出且未主动放弃）且映射按终端自己的上行记录
    仍应有效；静默时间达到 ``gap_s`` 就发。若静默已超过 ``idle_timeout``，
    说明映射大概率已到期（保活来不及/未开），此时不再补发保活，等下一笔
    业务包重建。
    """
    if not has_mapping or last_uplink_at is None:
        return False
    silent = now - last_uplink_at
    if silent >= idle_timeout_s - EPSILON:
        return False
    return silent >= gap_s - EPSILON
