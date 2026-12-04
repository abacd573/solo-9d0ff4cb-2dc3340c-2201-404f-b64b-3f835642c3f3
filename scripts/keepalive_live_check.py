#!/usr/bin/env python3
"""对已启动的 Flask 服务做“空闲保活演练”真实 HTTP 验证（TCP 回环 + JSON）。

前置：先启动服务，然后：
    python3 scripts/keepalive_live_check.py [BASE_URL]

流程（全部经网页同款 API，服务端真实发 UDP）：
  1. 启动演练（开保活，固定周期）；
  2. 暂停业务发包，静默超过空闲时限 → 映射应保持有效，实发保活数增长；
  3. 探测最近映射端口 → 出口转发、终端实收；
  4. 运行中关闭保活并继续静默 → 映射到期；
  5. 探测旧端口 → 出口拒绝；
  6. 恢复业务 → 终端换源端口、下一笔业务包重建第 2 代映射；
  7. 探测新端口（latest）→ 转发且终端实收；探测 previous → 拒绝；
  8. 停止演练，打印最终摘要。
"""

from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"


def call(method: str, path: str, body: dict | None = None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(
        BASE + path, data=data, method=method,
        headers={"Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            return resp.status, json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read().decode("utf-8"))


def current() -> dict:
    _st, data = call("GET", "/api/drills/current")
    return data.get("drill")


def wait_for(pred, timeout: float, label: str, poll: float = 0.1) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        d = current()
        if d and pred(d):
            return d
        time.sleep(poll)
    raise AssertionError(f"等待超时: {label}")


def state_line(tag: str, d: dict) -> None:
    m = d["latest_mapping"] or {}
    c = d["counters"]
    print(
        f"  [{tag}] t={d['elapsed_s']:5.1f}s 映射代={m.get('generation','-')} "
        f"端口={m.get('mapping_port','-')}({m.get('state','-')}) "
        f"终端端口={d['terminal_port']} 保活实发/实收={c['keepalives_sent']}/"
        f"{c['keepalives_received']} 到期={d['mapping_stats']['expired']} "
        f"重建={d['mapping_stats']['rebuilds']}"
    )


def probe(target: str, expect: str, label: str) -> dict:
    st, p = call("POST", "/api/drills/probe", {"target": target})
    assert st == 200, (st, p)
    ok = p["outcome"] == expect
    print(f"  [探测] {label}: target={target} → 端口 {p['target_port']} "
          f"结果={p['outcome']} 出口决策={p.get('egress_decision')} "
          f"终端实收={p.get('terminal_received')}")
    assert ok, f"{label}: 期望 {expect}，实际 {p['outcome']}"
    return p


def main() -> int:
    _st, health = call("GET", "/api/health")
    assert health.get("ok") is True, health
    print(f"[health] {health}")

    _st, prof = call("GET", "/api/drills/profiles")
    print(f"[profiles] {[p['id'] for p in prof['profiles']]}")

    st, d = call("POST", "/api/drills", {"params": {
        "drill_duration_s": 30, "idle_timeout_s": 2.0,
        "business_rate_pps": 5, "business_packet_size": 64,
        "keepalive_enabled": True, "keepalive_mode": "fixed",
        "keepalive_interval_s": 0.5, "keepalive_lead_s": 0.5,
    }})
    assert st == 201, (st, d)
    print(f"[启动] {d['drill_id']} 终端端口 {d['terminal_port']}")
    d = wait_for(lambda x: x.get("latest_mapping"), 5, "首个映射")
    state_line("建映射", d)
    gen1_port = d["latest_mapping"]["mapping_port"]
    gen1_terminal = d["terminal_port"]

    print("\n[开保活] 暂停业务发包，静默 2.6s（> 空闲时限 2s）…")
    call("POST", "/api/drills/pause", {"paused": True})
    time.sleep(2.6)
    d = current()
    state_line("静默中", d)
    assert d["mapping_stats"]["expired"] == 0, d["mapping_stats"]
    assert d["latest_mapping"]["state"] == "active", d["latest_mapping"]
    assert d["counters"]["keepalives_sent"] >= 4, d["counters"]
    print(f"  [核对] 静默 {2.6}s 后映射仍有效，实发保活 "
          f"{d['counters']['keepalives_sent']} 个，出口实收 "
          f"{d['counters']['keepalives_received']} 个 ✅")
    probe("latest", "received-by-terminal", "静默期探测最近映射端口")

    print("\n[关保活] 运行中关闭保活，继续静默 2.6s → 映射应到期…")
    call("POST", "/api/drills/keepalive", {"enabled": False})
    time.sleep(2.6)
    d = current()
    state_line("静默到期", d)
    assert d["mapping_stats"]["expired"] == 1, d["mapping_stats"]
    assert d["latest_mapping"]["state"] == "expired", d["latest_mapping"]
    probe("latest", "rejected", "到期后探测旧端口")
    old_port = d["latest_mapping"]["mapping_port"]

    print("\n[恢复] 恢复业务发包 → 终端换源端口，下一笔业务包重建…")
    call("POST", "/api/drills/pause", {"paused": False})
    d = wait_for(lambda x: x["latest_mapping"]["generation"] >= 2, 6, "第 2 代映射")
    state_line("已重建", d)
    new_port = d["latest_mapping"]["mapping_port"]
    assert new_port != gen1_port, (new_port, gen1_port)
    assert d["terminal_port"] != gen1_terminal, (d["terminal_port"], gen1_terminal)
    assert d["previous_mapping"]["mapping_port"] == old_port
    print(f"  [核对] 旧映射端口 {old_port} → 新映射端口 {new_port}；"
          f"终端源端口 {gen1_terminal} → {d['terminal_port']} ✅")

    probe("latest", "received-by-terminal", "重建后探测新端口")
    probe("previous", "rejected", "重建后探测旧端口(previous)")

    call("POST", "/api/drills/keepalive", {"enabled": True})
    call("POST", "/api/drills/stop", {})
    d = wait_for(lambda x: x["status"] in ("done", "stopped", "error"), 10, "演练结束")
    print(f"\n[结束] status={d['status']}  {d['final']['summary']}")
    print(f"[结论] {d['verdict']['title']}")
    assert d["status"] in ("done", "stopped")
    print("\n真实 HTTP 空闲保活演练验证全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
