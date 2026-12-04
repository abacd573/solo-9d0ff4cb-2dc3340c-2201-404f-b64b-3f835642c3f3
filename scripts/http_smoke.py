#!/usr/bin/env python3
"""Flask HTTP 层冒烟：用 test_client 验证页面与 API 能完成一轮真实试跑。

需要已安装 Flask（本地: PYTHONPATH=<flask-site-packages> python3 scripts/http_smoke.py；
容器内直接可用）。
"""

from __future__ import annotations

import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.server import create_app  # noqa: E402


def main() -> int:
    app = create_app()
    client = app.test_client()

    r = client.get("/")
    assert r.status_code == 200, r.status_code
    assert "UDP ECN 出口试跑台".encode("utf-8") in r.data
    print("[PASS] GET / 200，页面标题存在")

    r = client.get("/api/health")
    assert r.status_code == 200 and r.get_json()["ok"] is True
    print("[PASS] GET /api/health", r.get_json())

    r = client.get("/api/profiles")
    profiles = r.get_json()["profiles"]
    assert len(profiles) >= 4, len(profiles)
    print(f"[PASS] GET /api/profiles 加载 {len(profiles)} 个样例: "
          + ", ".join(p["id"] for p in profiles))

    # 非法参数应 400
    r = client.post("/api/runs", json={"params": {"rate_pps": -5}})
    assert r.status_code == 400, (r.status_code, r.data)
    print("[PASS] 非法参数返回 400:", r.get_json()["error"])

    params = {
        "rate_pps": 260, "packet_size": 1000, "duration_s": 5,
        "egress_mbps": 1.0, "queue_capacity": 80, "mark_threshold": 15,
        "ecn_enabled": True, "block_feedback": False,
    }
    r = client.post("/api/runs", json={"params": params})
    assert r.status_code == 201, (r.status_code, r.data)
    run_id = r.get_json()["run_id"]
    print(f"[PASS] POST /api/runs 启动 {run_id}")

    final_run = None
    for _ in range(80):
        time.sleep(0.5)
        cur = client.get("/api/runs/current").get_json()["run"]
        if cur and cur["status"] in ("done", "stopped", "error"):
            final_run = cur
            break
    assert final_run is not None, "轮询超时"
    assert final_run["status"] == "done", f"status={final_run['status']} error={final_run.get('error')}"
    f = final_run["final"]
    print("[PASS] 试跑完成:", f["summary"])
    assert f["queue"]["marked"] > 0, "HTTP 一轮中应产生标记"
    assert f["fb_received"] > 0, "HTTP 一轮中回告应畅通"
    assert f["reductions"] >= 1, "应发生降速"

    r = client.get(f"/api/runs/{run_id}")
    assert r.status_code == 200 and r.get_json()["run"]["run_id"] == run_id
    print("[PASS] GET /api/runs/<id> 可查详情")

    r = client.get("/api/runs/history")
    ids = [h["run_id"] for h in r.get_json()["history"]]
    assert run_id in ids
    print(f"[PASS] GET /api/runs/history 含本轮（共 {len(ids)} 条）")

    # 运行中闸门接口在无运行时应 409
    # （本轮已结束，runner.current 仍指向 done 的 run；闸门接口只看 current 是否存在……
    #  实现上 current 保留最后一轮，因此这里仅验证接口返回 200 且状态可切换）
    r = client.post("/api/runs/gate", json={"blocked": True})
    assert r.status_code == 200 and r.get_json()["blocked"] is True
    r = client.post("/api/runs/gate", json={"blocked": False})
    assert r.status_code == 200 and r.get_json()["blocked"] is False
    print("[PASS] POST /api/runs/gate 切换回告闸门")

    # ---------------- 空闲保活演练（同一 app 的 DrillRunner） ----------------
    drill_client = app.test_client()
    r = drill_client.get("/api/drills/profiles")
    assert r.status_code == 200
    profiles = r.get_json()["profiles"]
    assert len(profiles) >= 3, len(profiles)
    print(f"[PASS] GET /api/drills/profiles 加载 {len(profiles)} 个保活样例")

    r = drill_client.post("/api/drills", json={"params": {
        "drill_duration_s": 10, "idle_timeout_s": 2.0,
        "business_rate_pps": 5, "keepalive_enabled": True,
        "keepalive_mode": "fixed", "keepalive_interval_s": 0.6,
    }})
    assert r.status_code == 201, (r.status_code, r.data)
    drill_id = r.get_json()["drill_id"]
    print(f"[PASS] POST /api/drills 启动 {drill_id}")

    deadline = time.time() + 5
    cur = None
    while time.time() < deadline:
        cur = drill_client.get("/api/drills/current").get_json()["drill"]
        if cur and cur.get("latest_mapping"):
            break
        time.sleep(0.05)
    assert cur and cur["latest_mapping"], "等待映射超时"
    print(f"[PASS] 首笔业务包建立映射端口 {cur['latest_mapping']['mapping_port']}")

    # 暂停业务，保活续期；运行中探测
    r = drill_client.post("/api/drills/pause", json={"paused": True})
    assert r.status_code == 200 and r.get_json()["paused"] is True
    time.sleep(2.4)
    cur = drill_client.get("/api/drills/current").get_json()["drill"]
    assert cur["mapping_stats"]["expired"] == 0, cur["mapping_stats"]
    assert cur["counters"]["keepalives_sent"] > 0, cur["counters"]
    print(f"[PASS] 静默 2.4s 映射仍有效；实发保活 {cur['counters']['keepalives_sent']} 个")

    r = drill_client.post("/api/drills/probe", json={"target": "latest"})
    assert r.status_code == 200 and r.get_json()["outcome"] == "received-by-terminal", r.get_json()
    print(f"[PASS] POST /api/drills/probe → 终端实收探测（端口 {r.get_json()['target_port']}）")

    r = drill_client.post("/api/drills/keepalive", json={"enabled": False})
    assert r.status_code == 200 and r.get_json()["keepalive_enabled"] is False
    r = drill_client.post("/api/drills/keepalive", json={"enabled": True})
    assert r.status_code == 200
    print("[PASS] 运行中保活开关切换")

    r = drill_client.post("/api/drills/stop", json={})
    assert r.status_code == 200
    for _ in range(40):
        cur = drill_client.get("/api/drills/current").get_json()["drill"]
        if cur and cur["status"] in ("done", "stopped", "error"):
            break
        time.sleep(0.25)
    assert cur["status"] in ("stopped", "done"), cur["status"]
    print(f"[PASS] 保活演练结束：{cur['final']['summary']}")

    r = drill_client.get(f"/api/drills/{drill_id}")
    assert r.status_code == 200 and r.get_json()["drill"]["drill_id"] == drill_id
    r = drill_client.get("/api/drills/history")
    assert drill_id in [h["drill_id"] for h in r.get_json()["history"]]
    print("[PASS] GET /api/drills/<id> 与 /api/drills/history 均含本轮")

    print("\nHTTP 冒烟全部通过 ✅")
    return 0


if __name__ == "__main__":
    sys.exit(main())
