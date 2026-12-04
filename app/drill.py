"""空闲保活演练编排：真实 UDP 的“样例终端 / 出口映射 / 采集端探测”。

拓扑（全部 127.0.0.1 真实 UDP，端口动态分配）::

    样例终端 terminal                 出口映射 egress                采集端 collector
    业务包/保活包 --UDP:终端源端口--> 入口 socket 收到后按“实收时刻”续期
    源端口可换（重建时）              每代映射绑定一个映射端口 M
         ^                            探测到达 M 时判断该映射是否仍有效
         |                            有效才 sendto 转发给终端
         +------ 终端从终端 socket 读探测（probe_id 原样读回）<----- 网页发 PRB1 到 M

关键语义（与需求逐条对应）：

1. 只有“首个业务包”建立映射；保活包只续期、不建立（``MappingStore``）。
2. 续期只用出口**实收**上行报文的 monotonic 时刻；探测转发、终端自记的
   “已发送”都不续期。
3. 映射空闲达到 ``idle_timeout_s`` 即失效；``MappingStore.expire_due`` 记录
   精确到期时刻供页面/自测核对。
4. 映射失效后，终端静默满一个空闲时限就换源端口；下一笔业务包以新地址
   建立新一代映射（分配新的映射端口）。
5. 采集端探测的每个目标端口都保留一个出口 socket：映射仍有效则转发给
   终端并计数，失效则拒绝转发并计数——页面据此显示“出口是否转发、终端
   是否实收”。
6. “暂停”只停业务包，保活照常发（暂停正是演练保活的场景）；保活开关可
   在运行中切换。

本模块只做编排；映射/保活计时策略在 :mod:`app.keepalive`，可脱离 socket
用假时钟单测（tests/test_keepalive.py）。
"""

from __future__ import annotations

import json
import logging
import os
import socket
import threading
import time
from dataclasses import dataclass, field
from typing import Optional

from . import ka_protocol as KP
from .config import DRILL_DATA_DIR
from .ecn import DEFAULT_BIND_HOST, enable_recv_tos, recv_udp_with_tos
from .keepalive import Mapping, MappingStore, keepalive_gap, should_send_keepalive

log = logging.getLogger("drill-runner")

EVENT_LIMIT = 80
PROBE_WAIT_S = 0.5


class DrillCounters:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self.business_sent = 0                 # 终端成功发出的业务包
        self.keepalives_sent = 0               # 终端成功发出的保活包（实发）
        self.business_received = 0             # 出口实收业务包（仅这些可建映射/续期）
        self.keepalives_received = 0           # 出口实收保活包
        self.orphan_keepalives = 0             # 无有效映射时收到的保活包
        self.probes_sent = 0                   # 采集端发出
        self.probes_forwarded = 0              # 出口判断映射有效并转发
        self.probes_rejected = 0               # 目标端口映射失效，出口拒绝
        self.probes_received_by_terminal = 0   # 终端实收并回读 probe_id
        self.thread_errors = 0

    def bump(self, name: str, count: int = 1) -> None:
        with self._lock:
            setattr(self, name, getattr(self, name) + count)

    def snapshot(self) -> dict:
        with self._lock:
            return {k: v for k, v in self.__dict__.items() if not k.startswith("_")}


@dataclass
class Drill:
    drill_id: str
    wire_drill_id: int
    params: dict
    started_wall: float
    t0_monotonic: float = 0.0
    status: str = "starting"  # starting|running|stopping|done|stopped|error
    error: Optional[str] = None
    errors: list = field(default_factory=list)
    counters: DrillCounters = field(default_factory=DrillCounters)
    store: Optional[MappingStore] = None
    ingress_port: int = 0
    terminal_port: int = 0
    slots: dict = field(default_factory=dict)       # generation -> {"sock","port"}
    slot_lock: threading.Lock = field(default_factory=threading.Lock)
    terminal_sock: Optional[socket.socket] = None
    ingress_sock: Optional[socket.socket] = None
    keepalive_off: threading.Event = field(default_factory=threading.Event)
    tx_paused: threading.Event = field(default_factory=threading.Event)
    user_stop: threading.Event = field(default_factory=threading.Event)
    shutdown: threading.Event = field(default_factory=threading.Event)
    threads: list = field(default_factory=list)
    events: list = field(default_factory=list)
    probes: dict = field(default_factory=dict)      # probe_id -> 探测记录
    terminal: dict = field(default_factory=dict)    # 终端侧最近上行信息
    uplink_times: list = field(default_factory=list)  # (t_ms, kind, silent_before_s)
    latest: dict = field(default_factory=dict)
    timeline: list = field(default_factory=list)
    final: Optional[dict] = None
    verdict: Optional[dict] = None
    elapsed_s: float = 0.0
    state_lock: threading.RLock = field(default_factory=threading.RLock)


def _new_socket() -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    return sock


class DrillRunner:
    """同一进程内至多一个保活演练；与 ECN 试跑互不共享状态。"""

    def __init__(self, data_dir: str | os.PathLike = DRILL_DATA_DIR) -> None:
        self._lock = threading.RLock()
        self.current: Optional[Drill] = None
        self.history: list[dict] = []
        self.data_dir = str(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self._seq = 0

    # ------------------------------------------------------------------
    # 对外 API
    # ------------------------------------------------------------------
    def start(self, raw_params: dict | None) -> dict:
        from .config import validate_drill_params

        params = validate_drill_params(raw_params)
        with self._lock:
            if self.current and self.current.status in ("starting", "running", "stopping"):
                raise RuntimeError("已有保活演练正在进行，请等待结束或先停止")
            self._seq += 1
            drill = Drill(
                drill_id=time.strftime("%Y%m%d-%H%M%S") + f"-ka-{self._seq:02d}",
                wire_drill_id=int(time.time_ns() & 0xFFFFFFFF),
                params=params,
                started_wall=time.time(),
            )
            if not params["keepalive_enabled"]:
                drill.keepalive_off.set()
            self.current = drill

        # 在返回给调用方（网页/API）之前先把两个入口 socket 绑定好，
        # 这样初始状态里就能显示真实的终端源端口与出口入口端口。
        host = DEFAULT_BIND_HOST
        drill.terminal_sock = _new_socket()
        drill.terminal_sock.bind((host, 0))
        drill.terminal_sock.settimeout(0.02)
        drill.terminal_port = drill.terminal_sock.getsockname()[1]

        drill.ingress_sock = _new_socket()
        enable_recv_tos(drill.ingress_sock)
        drill.ingress_sock.bind((host, 0))
        drill.ingress_sock.settimeout(0.05)
        drill.ingress_port = drill.ingress_sock.getsockname()[1]

        sup = threading.Thread(
            target=self._supervise, args=(drill,),
            name=f"ka-supervisor-{drill.drill_id}", daemon=True,
        )
        drill.threads.append(sup)
        sup.start()
        return self.public_status(drill)

    def request_stop(self) -> dict:
        with self._lock:
            drill = self.current
            if drill is None:
                raise RuntimeError("当前没有保活演练")
            drill.user_stop.set()
            return self.public_status(drill)

    def set_keepalive(self, enabled: bool) -> dict:
        with self._lock:
            drill = self.current
            if drill is None:
                raise RuntimeError("当前没有保活演练")
            if enabled:
                drill.keepalive_off.clear()
            else:
                drill.keepalive_off.set()
            self._event(drill, "keepalive-toggle",
                        "运行中" + ("开启" if enabled else "关闭") + "保活")
            return {"keepalive_enabled": enabled}

    def set_paused(self, paused: bool) -> dict:
        with self._lock:
            drill = self.current
            if drill is None:
                raise RuntimeError("当前没有保活演练")
            if paused:
                drill.tx_paused.set()
            else:
                drill.tx_paused.clear()
            self._event(drill, "pause-toggle",
                        "暂停" if paused else "恢复" + "样例终端业务发包")
            return {"paused": paused}

    def get_current(self) -> Optional[dict]:
        with self._lock:
            return self.public_status(self.current) if self.current else None

    def get_history(self) -> list[dict]:
        with self._lock:
            return [dict(h) for h in self.history]

    def get_drill(self, drill_id: str) -> Optional[dict]:
        with self._lock:
            if self.current and self.current.drill_id == drill_id:
                return self.public_status(self.current)
            for h in self.history:
                if h["drill_id"] == drill_id:
                    return dict(h)
        return None

    def wait_until_finished(self, timeout: float = 120.0, poll: float = 0.1) -> Drill:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            with self._lock:
                drill = self.current
            if drill is None:
                raise RuntimeError("没有正在进行的保活演练")
            if drill.status in ("done", "stopped", "error"):
                time.sleep(0.05)
                return drill
            time.sleep(poll)
        raise TimeoutError(f"保活演练超过 {timeout}s 仍未结束")

    # ------------------------------------------------------------------
    # 下行探测
    # ------------------------------------------------------------------
    def probe(self, target: str = "latest") -> dict:
        """采集端从网页向映射端口发一笔真实下行探测。

        ``target``: ``latest``（最近用过的映射端口）/ ``previous``（重建前的
        旧端口）/ 具体端口号。返回出口是否转发、终端是否实收的即时结果。
        """
        with self._lock:
            drill = self.current
            if drill is None:
                raise RuntimeError("当前没有保活演练")
        if drill.store is None:
            raise RuntimeError("演练尚未完成初始化")
        now = time.monotonic()
        latest = drill.store.latest()
        if latest is None:
            raise RuntimeError("尚没有映射：终端还没有发出业务包")
        if target == "latest":
            mapping = latest
        elif target == "previous":
            mapping = drill.store.previous()
            if mapping is None:
                raise RuntimeError("还没有上一代映射（尚未发生重建）")
        else:
            try:
                port = int(target)
            except (TypeError, ValueError):
                raise ValueError(f"未知的探测目标: {target!r}")
            mapping = drill.store.find_by_port(port)
            if mapping is None:
                raise ValueError(f"没有使用过端口 {port} 的映射")

        probe_id = int(time.time_ns() & 0xFFFFFFFF)
        pkt = KP.encode_probe(
            drill.wire_drill_id, probe_id, int(drill.params["probe_packet_size"])
        )
        state_at_send = "active" if mapping.is_active(now) else "expired"
        with drill.state_lock:
            drill.probes[probe_id] = {
                "probe_id": probe_id,
                "target": target,
                "target_port": mapping.mapping_port,
                "mapping_generation": mapping.generation,
                "mapping_state_at_send": state_at_send,
                "egress_decision": None,
                "terminal_received": False,
                "sent_wall": time.time(),
            }
            if len(drill.probes) > 200:
                for key in list(drill.probes)[:-200]:
                    drill.probes.pop(key, None)

        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.sendto(pkt, (DEFAULT_BIND_HOST, mapping.mapping_port))
            drill.counters.bump("probes_sent")
        except OSError as exc:
            with drill.state_lock:
                drill.probes[probe_id]["egress_decision"] = "send-failed"
                drill.probes[probe_id]["error"] = str(exc)
            raise RuntimeError(f"探测发送失败: {exc}") from exc
        finally:
            sock.close()

        deadline = time.monotonic() + PROBE_WAIT_S
        while time.monotonic() < deadline:
            with drill.state_lock:
                rec = dict(drill.probes.get(probe_id, {}))
            if rec.get("egress_decision") == "rejected":
                break
            if rec.get("terminal_received"):
                break
            time.sleep(0.01)

        with drill.state_lock:
            rec = dict(drill.probes.get(probe_id, {}))
        decision = rec.get("egress_decision")
        if decision == "rejected":
            outcome = "rejected"
        elif rec.get("terminal_received"):
            outcome = "received-by-terminal"
        elif decision == "forwarded":
            outcome = "forwarded-not-received"
        elif decision is None:
            outcome = "no-egress-record"
        else:
            outcome = str(decision)
        return {
            **rec,
            "outcome": outcome,
            "target_mapping_state": (
                "active"
                if drill.store.find_by_port(mapping.mapping_port)
                and drill.store.find_by_port(mapping.mapping_port).is_active(time.monotonic())
                else "expired"
            ),
        }

    # ------------------------------------------------------------------
    # 状态序列化
    # ------------------------------------------------------------------
    def public_status(self, drill: Drill) -> dict:
        now = time.monotonic()
        t0 = drill.t0_monotonic or now
        with drill.state_lock:
            store_snap = (
                drill.store.snapshot(now, t0) if drill.store is not None else
                {"mappings": [], "latest": None, "previous": None, "created": 0,
                 "expired": 0, "rebuilds": 0, "orphan_keepalives": 0,
                 "active_count": 0}
            )
            probe_log = [dict(v) for k, v in sorted(drill.probes.items(),
                                                    key=lambda kv: kv[1]["sent_wall"])[-12:]]
            out = {
                "drill_id": drill.drill_id,
                "status": drill.status,
                "error": drill.error,
                "errors": list(drill.errors),
                "params": drill.params,
                "started_at": drill.started_wall,
                "elapsed_s": round(drill.elapsed_s, 2),
                "terminal_port": drill.terminal_port,
                "ingress_port": drill.ingress_port,
                "keepalive_enabled": not drill.keepalive_off.is_set(),
                "paused": drill.tx_paused.is_set(),
                "mappings": store_snap["mappings"],
                "latest_mapping": store_snap["latest"],
                "previous_mapping": store_snap["previous"],
                "mapping_stats": {
                    "created": store_snap["created"],
                    "expired": store_snap["expired"],
                    "rebuilds": store_snap["rebuilds"],
                    "active_count": store_snap["active_count"],
                    "orphan_keepalives": store_snap["orphan_keepalives"],
                },
                "terminal": {
                    "last_uplink_kind": drill.terminal.get("kind"),
                    "last_uplink_ms": (
                        round((drill.terminal["at"] - t0) * 1000.0, 1)
                        if drill.terminal.get("at") is not None else None
                    ),
                    "events": drill.events[-30:],
                    "uplinks": drill.uplink_times[-60:],
                },
                "counters": drill.counters.snapshot(),
                "probes": probe_log,
                "latest": drill.latest,
                "timeline": drill.timeline[-600:],
                "final": drill.final,
                "verdict": drill.verdict,
            }
        return out

    # ------------------------------------------------------------------
    # 生命周期
    # ------------------------------------------------------------------
    def _event(self, drill: Drill, kind: str, text: str) -> None:
        t0 = drill.t0_monotonic or time.monotonic()
        with drill.state_lock:
            drill.events.append({
                "at_ms": round((time.monotonic() - t0) * 1000.0, 1),
                "kind": kind,
                "text": text,
            })
            drill.events[:] = drill.events[-EVENT_LIMIT:]

    def _note_uplink_event(self, drill: Drill, at: float, kind: str,
                           silent_before: float | None = None) -> None:
        """记录终端一次实际上行时刻（供页面/自测核对保活间隔）。"""
        with drill.state_lock:
            drill.uplink_times.append({
                "t_ms": round((at - drill.t0_monotonic) * 1000.0, 1),
                "kind": kind,
                "silent_before_s": (
                    round(silent_before, 2) if silent_before is not None else None
                ),
            })
            if len(drill.uplink_times) > 400:
                drill.uplink_times = drill.uplink_times[-400:]

    def _spawn(self, drill: Drill, name: str, target, *args) -> None:
        def guarded() -> None:
            try:
                target(drill, *args)
            except Exception as exc:  # noqa: BLE001
                log.exception("drill worker %s crashed", name)
                drill.errors.append(f"{name}: {type(exc).__name__}: {exc}")
                drill.counters.bump("thread_errors")

        thread = threading.Thread(target=guarded, name=name, daemon=True)
        drill.threads.append(thread)
        thread.start()

    def _supervise(self, drill: Drill) -> None:
        try:
            drill.t0_monotonic = time.monotonic()
            # 两个入口 socket 已在 start() 里绑定，这里直接交给工作线程
            terminal_sock = drill.terminal_sock
            ingress_sock = drill.ingress_sock
            assert terminal_sock is not None and ingress_sock is not None

            drill.store = MappingStore(
                idle_timeout_s=float(drill.params["idle_timeout_s"]),
                port_factory=lambda gen: self._create_slot(drill, gen),
            )

            self._spawn(drill, "terminal", self._terminal_loop, terminal_sock)
            self._spawn(drill, "egress-ingress", self._egress_ingress_loop, ingress_sock)
            self._spawn(drill, "egress-expiry", self._expiry_loop)
            self._spawn(drill, "sampler", self._sampler_loop)

            drill.status = "running"
            deadline = drill.t0_monotonic + float(drill.params["drill_duration_s"])
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if drill.user_stop.wait(timeout=min(0.2, remaining)):
                    break

            drill.status = "stopping"
            drill.shutdown.set()
            for thread in list(drill.threads):
                if thread is threading.current_thread():
                    continue
                thread.join(timeout=2.0)
            for slot in self._slot_snapshot(drill):
                try:
                    slot["sock"].close()
                except OSError:
                    pass
            drill.elapsed_s = time.monotonic() - drill.t0_monotonic
            self._finalize(drill)
            drill.status = "stopped" if drill.user_stop.is_set() else "done"
        except Exception as exc:  # noqa: BLE001
            log.exception("drill supervisor failed")
            drill.error = f"{type(exc).__name__}: {exc}"
            drill.status = "error"
            drill.shutdown.set()
            self._slot_close_all(drill)
            try:
                self._finalize(drill)
            except Exception:
                log.exception("drill finalize failed")

    def _slot_snapshot(self, drill: Drill) -> list[dict]:
        with drill.slot_lock:
            return [dict(s) for s in drill.slots.values()]

    def _slot_close_all(self, drill: Drill) -> None:
        for slot in self._slot_snapshot(drill):
            try:
                slot["sock"].close()
            except OSError:
                pass

    def _create_slot(self, drill: Drill, generation: int) -> int:
        """为新一代映射创建出口转发/探测 socket（由 MappingStore 回调）。"""
        sock = _new_socket()
        try:
            sock.bind((DEFAULT_BIND_HOST, 0))
            sock.settimeout(0.05)
            enable_recv_tos(sock)
        except OSError:
            sock.close()
            raise
        port = sock.getsockname()[1]
        with drill.slot_lock:
            drill.slots[generation] = {"sock": sock, "port": port}
        return port

    # ------------------------------------------------------------------
    # 终端
    # ------------------------------------------------------------------
    def _terminal_loop(self, drill: Drill, t_sock: socket.socket) -> None:
        """样例终端：实发业务包/保活包；实收下行探测；静默到期后换源端口。"""
        p = drill.params
        ingress = (DEFAULT_BIND_HOST, drill.ingress_port)
        idle_timeout = float(p["idle_timeout_s"])
        gap = keepalive_gap(
            p["keepalive_mode"], p["keepalive_interval_s"], idle_timeout,
            p["keepalive_lead_s"],
        )
        rate = max(0.2, float(p["business_rate_pps"]))

        seq = 0
        next_business = time.perf_counter()
        last_uplink_at: Optional[float] = None  # 终端侧“实发上行”时刻，只用于排程
        has_mapping = False

        try:
            while not drill.shutdown.is_set():
                now_m = time.monotonic()
                now_p = time.perf_counter()

                # —— 实收下行探测（出口转发过来的 PRB1）——
                try:
                    data, src_addr, _tos = recv_udp_with_tos(t_sock, 65535)
                except socket.timeout:
                    data = None
                except OSError:
                    break
                if data is not None:
                    prb = KP.decode_probe(data)
                    if prb and prb["drill_id"] == drill.wire_drill_id:
                        drill.counters.bump("probes_received_by_terminal")
                        with drill.state_lock:
                            rec = drill.probes.get(prb["probe_id"])
                            if rec is not None:
                                rec["terminal_received"] = True
                                rec["terminal_received_at_ms"] = round(
                                    (now_m - drill.t0_monotonic) * 1000.0, 1)
                        self._event(drill, "probe-received",
                                    f"终端实收探测 #{prb['probe_id']}（来自端口 {src_addr[1]}）")
                # —— 静默达到空闲时限：映射应已到期，换源端口待重建 ——
                if (has_mapping and last_uplink_at is not None
                        and now_m - last_uplink_at >= idle_timeout):
                    has_mapping = False
                    last_uplink_at = None
                    t_sock.close()
                    t_sock = _new_socket()
                    t_sock.bind((DEFAULT_BIND_HOST, 0))
                    t_sock.settimeout(0.02)
                    drill.terminal_port = t_sock.getsockname()[1]
                    self._event(
                        drill, "terminal-port-changed",
                        f"映射到期，终端换源端口为 {drill.terminal_port}；"
                        "下一笔业务包将重建映射",
                    )

                # —— 业务包（暂停时只停这一路，保活不受影响）——
                if not drill.tx_paused.is_set():
                    if now_p >= next_business:
                        pkt = KP.encode_uplink(
                            drill.wire_drill_id, seq, KP.KIND_SERVICE,
                            p["business_packet_size"])
                        try:
                            t_sock.sendto(pkt, ingress)
                            drill.counters.bump("business_sent")
                            seq += 1
                            last_uplink_at = now_m
                            has_mapping = True
                            drill.terminal = {"kind": "business", "at": now_m}
                            self._note_uplink_event(drill, now_m, "business")
                        except OSError:
                            pass
                        next_business += 1.0 / rate
                        if next_business < now_p - 1.0 / rate:
                            next_business = now_p
                else:
                    # 恢复后立即恢复业务节拍，不补发暂停期间的包
                    next_business = now_p

                # —— 保活：仅在有映射且开启时；按“最近一次上行”排程 ——
                if (has_mapping and last_uplink_at is not None
                        and not drill.keepalive_off.is_set()):
                    if should_send_keepalive(now_m, last_uplink_at, gap,
                                             idle_timeout, has_mapping):
                        prev_uplink = last_uplink_at
                        pkt = KP.encode_uplink(
                            drill.wire_drill_id, seq, KP.KIND_KEEPALIVE,
                            p["business_packet_size"])
                        try:
                            t_sock.sendto(pkt, ingress)
                            drill.counters.bump("keepalives_sent")
                            seq += 1
                            last_uplink_at = now_m
                            drill.terminal = {"kind": "keepalive", "at": now_m}
                            self._event(
                                drill, "keepalive-sent",
                                f"终端实发保活（{p['keepalive_mode']}，静默 {now_m - prev_uplink:.2f}s 后发）",
                            )
                            self._note_uplink_event(drill, now_m, "keepalive", now_m - prev_uplink)
                        except OSError:
                            pass

                time.sleep(0.02)
        finally:
            try:
                t_sock.close()
            except OSError:
                pass

    # ------------------------------------------------------------------
    # 出口映射入口
    # ------------------------------------------------------------------
    def _egress_ingress_loop(self, drill: Drill, sock: socket.socket) -> None:
        store = drill.store
        assert store is not None
        try:
            while not drill.shutdown.is_set():
                try:
                    data, addr, _tos = recv_udp_with_tos(sock, 65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                now = time.monotonic()
                up = KP.decode_uplink(data)
                if up is None or up["drill_id"] != drill.wire_drill_id:
                    continue

                if up["kind"] == KP.KIND_SERVICE:
                    drill.counters.bump("business_received")
                    mapping, created = store.on_business(addr, now)
                    if created:
                        # 新映射：为该映射端口起一个探测监听/转发线程
                        self._spawn_probe_slot(drill, mapping)
                        self._event(
                            drill, "mapping-created",
                            f"首笔业务包建立第 {mapping.generation} 代映射："
                            f"终端 {addr[1]} → 映射端口 {mapping.mapping_port}",
                        )
                    else:
                        self._event(
                            drill, "mapping-renewed-business",
                            f"业务包续期第 {mapping.generation} 代映射（端口 "
                            f"{mapping.mapping_port}）",
                        )
                else:
                    mapping = store.on_keepalive(addr, now)
                    if mapping is None:
                        drill.counters.bump("orphan_keepalives")
                        self._event(
                            drill, "orphan-keepalive",
                            f"保活包到达但无有效映射（源端口 {addr[1]}）：不建立、不续期",
                        )
                    else:
                        drill.counters.bump("keepalives_received")
                        self._event(
                            drill, "mapping-renewed-keepalive",
                            f"保活包续期第 {mapping.generation} 代映射（端口 "
                            f"{mapping.mapping_port}）",
                        )
        finally:
            sock.close()

    def _spawn_probe_slot(self, drill: Drill, mapping: Mapping) -> None:
        with drill.slot_lock:
            slot = drill.slots.get(mapping.generation)
        if slot is None:
            return
        self._spawn(drill, f"probe-slot-{mapping.generation}",
                    self._probe_slot_loop, mapping, slot)

    def _probe_slot_loop(self, drill: Drill, mapping: Mapping, slot: dict) -> None:
        """监听映射端口：探测到达时按“当下该映射是否仍有效”决定转发/拒绝。"""
        sock: socket.socket = slot["sock"]
        try:
            while not drill.shutdown.is_set():
                try:
                    data, addr, _tos = recv_udp_with_tos(sock, 65535)
                except socket.timeout:
                    continue
                except OSError:
                    break
                prb = KP.decode_probe(data)
                if prb is None or prb["drill_id"] != drill.wire_drill_id:
                    continue
                now = time.monotonic()
                active = mapping.is_active(now)
                with drill.state_lock:
                    rec = drill.probes.get(prb["probe_id"])
                    if rec is None:
                        rec = {
                            "probe_id": prb["probe_id"],
                            "target": "unnamed",
                            "target_port": mapping.mapping_port,
                            "mapping_generation": mapping.generation,
                            "terminal_received": False,
                            "sent_wall": time.time(),
                        }
                        drill.probes[prb["probe_id"]] = rec
                    rec["egress_decision"] = "forwarded" if active else "rejected"
                    rec["egress_decision_at_ms"] = round(
                        (now - drill.t0_monotonic) * 1000.0, 1)
                    rec["mapping_state_at_egress"] = "active" if active else "expired"
                if active:
                    mapping.probes_forwarded += 1
                    drill.counters.bump("probes_forwarded")
                    try:
                        sock.sendto(data, mapping.terminal_addr)
                    except OSError:
                        pass
                    self._event(drill, "probe-forwarded",
                                f"出口转发探测 #{prb['probe_id']} 到终端 "
                                f"{mapping.terminal_addr[1]}（映射有效）")
                else:
                    mapping.probes_rejected += 1
                    drill.counters.bump("probes_rejected")
                    self._event(drill, "probe-rejected",
                                f"出口拒绝探测 #{prb['probe_id']}：端口 "
                                f"{mapping.mapping_port} 的映射已失效，不转发")
        finally:
            try:
                sock.close()
            except OSError:
                pass

    def _expiry_loop(self, drill: Drill) -> None:
        store = drill.store
        assert store is not None
        while not drill.shutdown.is_set():
            newly = store.expire_due(time.monotonic())
            for mapping in newly:
                self._event(
                    drill, "mapping-expired",
                    f"第 {mapping.generation} 代映射到期（端口 "
                    f"{mapping.mapping_port}，空闲 ≥ {mapping.idle_timeout_s}s）",
                )
            if drill.shutdown.wait(timeout=0.05):
                break

    def _sampler_loop(self, drill: Drill) -> None:
        interval = 0.25
        while not drill.shutdown.is_set():
            if drill.shutdown.wait(timeout=interval):
                break
            now = time.monotonic()
            store = drill.store
            c = drill.counters.snapshot()
            snap = store.snapshot(now, drill.t0_monotonic) if store else {}
            sample = {
                "t": round(now - drill.t0_monotonic, 3),
                "active_mappings": snap.get("active_count", 0),
                "created": snap.get("created", 0),
                "expired": snap.get("expired", 0),
                "keepalives_sent": c["keepalives_sent"],
                "keepalives_received": c["keepalives_received"],
                "probes_forwarded": c["probes_forwarded"],
                "probes_rejected": c["probes_rejected"],
                "probes_received_by_terminal": c["probes_received_by_terminal"],
            }
            with drill.state_lock:
                drill.timeline.append(sample)
                if len(drill.timeline) > 1200:
                    drill.timeline = drill.timeline[-1200:]
                drill.latest = sample
            drill.elapsed_s = now - drill.t0_monotonic

    # ------------------------------------------------------------------
    # 收尾
    # ------------------------------------------------------------------
    def _finalize(self, drill: Drill) -> None:
        c = drill.counters.snapshot()
        now = time.monotonic()
        snap = drill.store.snapshot(now, drill.t0_monotonic) if drill.store else {}
        mappings = snap.get("mappings", [])
        probe_rows = [dict(v) for v in drill.probes.values()]
        forwarded = [p for p in probe_rows if p.get("egress_decision") == "forwarded"]
        rejected = [p for p in probe_rows if p.get("egress_decision") == "rejected"]
        received = [p for p in probe_rows if p.get("terminal_received")]

        verdict = self._build_verdict(drill, c, snap, forwarded, rejected, received)
        drill.verdict = verdict
        final = {
            "duration_s": round(drill.elapsed_s, 2),
            "stopped_early": drill.user_stop.is_set(),
            "terminal_port_final": drill.terminal_port,
            "mapping_ports": [
                {
                    "generation": m["generation"],
                    "port": m["mapping_port"],
                    "state": m["state"],
                    "terminal_port": m["terminal_port"],
                    "business_received": m["business_received"],
                    "keepalives_received": m["keepalives_received"],
                    "probes_forwarded": m["probes_forwarded"],
                    "probes_rejected": m["probes_rejected"],
                }
                for m in mappings
            ],
            "mapping_stats": {
                "created": snap.get("created", 0),
                "expired": snap.get("expired", 0),
                "rebuilds": snap.get("rebuilds", 0),
            },
            "counters": c,
            "probes_total": len(probe_rows),
            "probes_forwarded": len(forwarded),
            "probes_rejected": len(rejected),
            "probes_received_by_terminal": len(received),
            "summary": (
                f"映射 {snap.get('created', 0)} 代（到期 {snap.get('expired', 0)}、"
                f"重建 {snap.get('rebuilds', 0)}），实发保活 {c['keepalives_sent']} 个，"
                f"探测 转发 {len(forwarded)}/拒绝 {len(rejected)}，"
                f"终端实收 {len(received)}"
            ),
            "thread_errors": c["thread_errors"],
        }
        drill.final = final
        summary = {
            "drill_id": drill.drill_id,
            "started_at": drill.started_wall,
            "status": drill.status,
            "params": drill.params,
            "final": final,
            "verdict": verdict,
        }
        with self._lock:
            self.history.insert(0, summary)
            del self.history[30:]

        try:
            path = os.path.join(self.data_dir, f"{drill.drill_id}.json")
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(
                    {
                        "drill_id": drill.drill_id,
                        "status": drill.status,
                        "params": drill.params,
                        "final": final,
                        "verdict": verdict,
                        "mappings": mappings,
                        "probes": probe_rows,
                        "timeline": drill.timeline,
                        "events": drill.events,
                    },
                    fh, ensure_ascii=False, indent=2,
                )
        except OSError:
            log.warning("persist drill %s failed", drill.drill_id, exc_info=True)

    def _build_verdict(self, drill, c: dict, snap: dict, forwarded: list,
                       rejected: list, received: list) -> dict:
        p = drill.params
        created = snap.get("created", 0)
        expired = snap.get("expired", 0)
        rebuilds = snap.get("rebuilds", 0)
        if drill.error or c["thread_errors"] > 0:
            return {
                "level": "error",
                "title": "保活演练线程异常",
                "lines": [drill.error or "存在工作线程异常，请查看服务日志。"]
                + drill.errors[-3:],
            }

        lines = [
            f"映射：建立 {created} 代，到期 {expired} 代，重建 {rebuilds} 次；"
            f"终端最终源端口 {drill.terminal_port}。",
            f"保活：终端实发 {c['keepalives_sent']} 个，出口实收 "
            f"{c['keepalives_received']} 个（无有效映射的孤立保活 "
            f"{c['orphan_keepalives']} 个）。",
            f"探测：发出 {c['probes_sent']}，出口转发 {c['probes_forwarded']}、"
            f"拒绝 {c['probes_rejected']}，终端实收 {c['probes_received_by_terminal']}。",
        ]
        # —— 依据本轮实际观测到的证据给出结论，而不是只看启动参数 ——
        keepalive_on = not drill.keepalive_off.is_set()
        ka_sent = c["keepalives_sent"]
        active_now = snap.get("active_count", 0)
        old_rejected = [x for x in rejected if x.get("mapping_generation", 1) < created]
        new_received = [
            x for x in received
            if x.get("mapping_generation", 1) == created and created >= 1
        ]

        if expired > 0 and rebuilds > 0:
            detail = []
            if old_rejected:
                detail.append(
                    f"旧端口探测 {len(old_rejected)} 笔被出口拒绝（映射已失效，不转发）"
                )
            if new_received:
                detail.append(
                    f"新端口探测 {len(new_received)} 笔被转发并在终端实收"
                )
            return {
                "level": "ok" if (old_rejected or new_received) else "info",
                "title": "映射到期后由下一笔业务包换端口重建",
                "lines": lines + [
                    "终端静默超过空闲时限后映射失效，终端换源端口；恢复后的首笔业务包"
                    "在新地址上建立新一代映射（新映射端口）。"
                    + ("；".join(detail) + "。" if detail
                       else "探测规则已就绪：对旧/新端口各发一次探测即可核对。"),
                ],
            }

        if ka_sent > 0 and expired == 0 and active_now >= 1:
            mode_text = (
                "固定周期发送" if p["keepalive_mode"] == "fixed"
                else "按最近一次上行推迟到临近到期才发"
            )
            forwarded_n = len([x for x in forwarded if x.get("terminal_received")])
            return {
                "level": "ok",
                "title": "开保活：终端静默期间映射保持有效",
                "lines": lines + [
                    f"保活方式为{mode_text}；保活包被出口实收后按到达时刻续期，"
                    f"映射在静默期内未到期"
                    + (f"；有 {forwarded_n} 笔探测经映射端口转发并在终端实收。"
                       if forwarded_n else "。"),
                ],
            }

        if expired > 0 and rebuilds == 0:
            return {
                "level": "warn",
                "title": "映射已到期，但尚未观测到重建",
                "lines": lines + [
                    "旧映射端口探测应被出口拒绝；恢复业务发包后终端会换源端口，"
                    "下一笔业务包将建立新映射。"
                ],
            }

        if ka_sent == 0 and keepalive_on:
            return {
                "level": "info",
                "title": "开保活：本轮没有进入静默期，尚未实发保活包",
                "lines": lines + ["暂停业务发包即可观察保活包与映射续期。"],
            }

        return {"level": "info", "title": "保活演练完成", "lines": lines}
