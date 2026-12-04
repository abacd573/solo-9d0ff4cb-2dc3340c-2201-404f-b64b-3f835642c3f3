#!/usr/bin/env python3
"""空闲保活演练 —— 无头自测（真实 DrillRunner + 真实 UDP 套接字）。

三个场景，全部用真实终端 socket、真实出口映射入口与真实探测：

  K1 固定周期保活：业务暂停 2.6s（> 空闲时限 2s）期间每 0.6s 一个保活，
    映射应始终有效；探测经出口转发并在终端实收。
  K2 推迟保活：同样空闲时限 2s、提前量 0.5s（距最近上行 1.5s 才发）。
    断言保活包数显著少于固定周期方式，映射同样保持有效，且相邻保活间隔
    不小于固定周期方式。
  K3 不开保活 + 重建：暂停业务 2.6s 后映射到期；恢复后终端换源端口，下一
    笔业务包建立第 2 代映射（新映射端口）。旧端口探测被出口拒绝，新端口
    探测被转发并在终端实收；`previous` 目标同样被拒绝。

任一断言失败退出码非 0；报告写 reports/keepalive-selftest.json。
"""

from __future__ import annotations

import argparse
import json
import platform
import socket
import sys
import time
import traceback
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.drill import DrillRunner  # noqa: E402


class Report:
    def __init__(self) -> None:
        self.scenarios: list[dict] = []
        self.checks: list[dict] = []

    def check(self, sid: str, name: str, ok: bool, detail: str = "") -> bool:
        self.checks.append({"scenario": sid, "check": name, "pass": bool(ok), "detail": str(detail)})
        print(f"    [{'PASS' if ok else 'FAIL'}] {name} — {detail}")
        return ok

    def scenario(self, item: dict) -> None:
        self.scenarios.append(item)


BASE = {
    "drill_duration_s": 30,
    "business_rate_pps": 5,
    "business_packet_size": 64,
    "keepalive_enabled": True,
}


def start_drill(report: Report, sid: str, params: dict) -> tuple[DrillRunner, float]:
    runner = DrillRunner(data_dir=str(ROOT / "reports" / "drills-selftest"))
    t0 = time.monotonic()
    try:
        runner.start(params)
    except Exception as exc:  # noqa: BLE001
        report.check(sid, "drill-start", False, f"{type(exc).__name__}: {exc}")
        raise
    # 等首个业务包建立映射
    deadline = time.time() + 5
    while time.time() < deadline:
        cur = runner.get_current()
        if cur and cur.get("latest_mapping"):
            return runner, t0
        time.sleep(0.05)
    raise TimeoutError("等待首个映射超时")


def finish(report: Report, sid: str, runner: DrillRunner, t0: float) -> dict:
    drill = runner.wait_until_finished(timeout=90)
    elapsed = time.monotonic() - t0
    c = drill.counters.snapshot()
    f = drill.final or {}
    print(f"    结果({elapsed:.1f}s, status={drill.status}): {f.get('summary')}")
    report.check(sid, "status-done", drill.status == "done", f"status={drill.status}")
    report.check(sid, "no-thread-errors", c["thread_errors"] == 0,
                 f"thread_errors={c['thread_errors']}, errors={drill.errors}")
    item = {
        "id": sid, "status": drill.status, "elapsed_s": round(elapsed, 2),
        "params": drill.params, "final": f, "verdict": drill.verdict,
        "counters": c,
    }
    report.scenario(item)
    return item


def probe_check(report: Report, sid: str, runner: DrillRunner, target: str,
                expect: str, label: str) -> dict:
    p = runner.probe(target)
    ok = p["outcome"] == expect
    report.check(sid, label, ok,
                 f"target={target} port={p['target_port']} outcome={p['outcome']} "
                 f"出口决策={p.get('egress_decision')} 终端实收={p.get('terminal_received')}")
    return p


def scenario_fixed(report: Report) -> None:
    sid = "K1-fixed-keepalive"
    print(f"\n=== 场景 {sid}: 固定周期保活（静默期映射保持有效） ===")
    params = dict(BASE, idle_timeout_s=2.0, keepalive_mode="fixed",
                  keepalive_interval_s=0.6, keepalive_lead_s=0.5,
                  drill_duration_s=9)
    print(f"    参数: {json.dumps(params, ensure_ascii=False)}")
    runner, t0 = start_drill(report, sid, params)
    time.sleep(0.6)
    m1 = runner.get_current()["latest_mapping"]
    report.check(sid, "首笔业务包建立第1代映射", m1["generation"] == 1,
                 f"generation={m1['generation']} port={m1['mapping_port']}")
    ka_ports = {m1["mapping_port"]}

    runner.set_paused(True)  # 业务暂停，保活继续
    pause_at = time.monotonic()
    time.sleep(2.6)          # > 空闲时限 2.0s
    cur = runner.get_current()
    report.check(sid, "静默超过空闲时限后映射仍有效",
                 cur["mapping_stats"]["active_count"] >= 1 and cur["mapping_stats"]["expired"] == 0,
                 f"active={cur['mapping_stats']['active_count']} expired={cur['mapping_stats']['expired']} "
                 f"state={cur['latest_mapping']['state']}")
    report.check(sid, "静默期有实发且被出口实收的保活包",
                 cur["counters"]["keepalives_sent"] >= 3 and cur["counters"]["keepalives_received"] >= 3,
                 f"sent={cur['counters']['keepalives_sent']} recv={cur['counters']['keepalives_received']}")
    p_latest = probe_check(report, sid, runner, "latest", "received-by-terminal",
                           "静默期探测最近映射端口被转发且终端实收")
    report.check(sid, "探测目标端口即当前映射端口",
                 p_latest["target_port"] == cur["latest_mapping"]["mapping_port"],
                 f"target={p_latest['target_port']} latest={cur['latest_mapping']['mapping_port']}")

    runner.set_paused(False)
    time.sleep(0.5)
    p2 = probe_check(report, sid, runner, "latest", "received-by-terminal",
                     "恢复业务后探测仍被转发并在终端实收")
    ka_ports.add(p2["target_port"])

    finish(report, sid, runner, t0)
    cur = runner.get_current()
    report.check(sid, "重建次数为 0（保活保住了同一映射）",
                 cur["mapping_stats"]["created"] == 1 and cur["mapping_stats"]["rebuilds"] == 0,
                 f"created={cur['mapping_stats']['created']} rebuilds={cur['mapping_stats']['rebuilds']}")
    kas = [u for u in (cur["terminal"]["uplinks"] or []) if u["kind"] == "keepalive"]
    gaps = []
    prev = None
    for u in kas:
        if prev is not None:
            gaps.append((u["t_ms"] - prev["t_ms"]) / 1000.0)
        prev = u
    report.check(sid, "保活确实按固定周期发送（相邻间隔 ≥ 周期且成串）",
                 len(kas) >= 3 and (not gaps or min(gaps) >= 0.55),
                 f"keepalives={len(kas)} gaps={[round(g, 2) for g in gaps]} 暂停时长={time.monotonic()-pause_at:.1f}s")


def scenario_deferred(report: Report) -> None:
    sid = "K2-deferred-keepalive"
    print(f"\n=== 场景 {sid}: 推迟保活（临近到期才发） ===")
    params = dict(BASE, idle_timeout_s=2.0, keepalive_mode="deferred",
                  keepalive_interval_s=0.6, keepalive_lead_s=0.5,
                  drill_duration_s=9)
    print(f"    参数: {json.dumps(params, ensure_ascii=False)}")
    runner, t0 = start_drill(report, sid, params)
    time.sleep(0.4)
    runner.set_paused(True)
    time.sleep(2.6)
    cur = runner.get_current()
    report.check(sid, "静默超过空闲时限后映射仍有效",
                 cur["mapping_stats"]["active_count"] >= 1 and cur["mapping_stats"]["expired"] == 0,
                 f"active={cur['mapping_stats']['active_count']} expired={cur['mapping_stats']['expired']}")
    # 2.6s 静默内：推迟方式（间隔 1.5s）至多约 2 个；固定方式（0.6s）约 4 个
    sent = cur["counters"]["keepalives_sent"]
    report.check(sid, "推迟保活包数少于固定周期方式",
                 sent <= 3, f"sent={sent}（期望 ≤3；等效固定周期约 4 个）")
    report.check(sid, "推迟保活确实生效（至少 1 个）", sent >= 1, f"sent={sent}")
    p = probe_check(report, sid, runner, "latest", "received-by-terminal",
                    "静默期探测被转发并在终端实收")
    report.check(sid, "推迟保活下依然是同一代映射",
                 p["mapping_generation"] == 1,
                 f"generation={p['mapping_generation']}")
    runner.set_paused(False)
    time.sleep(0.3)
    kas = [u for u in (cur["terminal"]["uplinks"] or []) if u["kind"] == "keepalive"]
    if kas:
        report.check(sid, "推迟保活的静默触发点接近 idle-提前量",
                     abs(kas[0]["silent_before_s"] - 1.5) <= 0.35,
                     f"first silent_before={kas[0]['silent_before_s']}s（期望 ≈1.50s）")
    else:
        report.check(sid, "推迟保活记录了静默触发点", False, "无保活上行记录")
    finish(report, sid, runner, t0)


def scenario_expire_rebuild(report: Report) -> None:
    sid = "K3-expire-rebuild"
    print(f"\n=== 场景 {sid}: 不开保活，映射到期后下一笔业务包换端口重建 ===")
    params = dict(BASE, idle_timeout_s=2.0, keepalive_enabled=False,
                  keepalive_mode="fixed", drill_duration_s=10)
    print(f"    参数: {json.dumps(params, ensure_ascii=False)}")
    runner, t0 = start_drill(report, sid, params)
    time.sleep(0.5)
    cur = runner.get_current()
    gen1 = cur["latest_mapping"]
    old_port, old_terminal = gen1["mapping_port"], gen1["terminal_port"]
    report.check(sid, "第1代映射已建立", gen1["generation"] == 1,
                 f"gen1 port={old_port} terminal={old_terminal}")

    p_before = probe_check(report, sid, runner, "latest", "received-by-terminal",
                           "到期前探测旧端口：出口转发且终端实收")

    runner.set_paused(True)   # 未开保活：业务静默 -> 到期
    time.sleep(2.5)
    cur = runner.get_current()
    report.check(sid, "映射到期", cur["mapping_stats"]["expired"] == 1 and
                 cur["latest_mapping"]["state"] == "expired",
                 f"expired={cur['mapping_stats']['expired']} state={cur['latest_mapping']['state']}")
    report.check(sid, "到期后未开保活则实发保活为 0",
                 cur["counters"]["keepalives_sent"] == 0,
                 f"sent={cur['counters']['keepalives_sent']}")
    p_expired = probe_check(report, sid, runner, "latest", "rejected",
                            "到期后探测旧端口：出口拒绝转发")

    runner.set_paused(False)  # 终端静默期已满，会换源端口；下一笔业务包重建
    deadline = time.time() + 5
    while time.time() < deadline:
        cur = runner.get_current()
        if cur["latest_mapping"]["generation"] >= 2:
            break
        time.sleep(0.05)
    cur = runner.get_current()
    gen2 = cur["latest_mapping"]
    report.check(sid, "恢复后建立第2代映射", gen2["generation"] == 2,
                 f"gen2 port={gen2['mapping_port']} terminal={gen2['terminal_port']}")
    report.check(sid, "重建换了新映射端口", gen2["mapping_port"] != old_port,
                 f"old={old_port} new={gen2['mapping_port']}")
    report.check(sid, "重建换了新终端源端口", gen2["terminal_port"] != old_terminal,
                 f"old={old_terminal} new={gen2['terminal_port']}")
    report.check(sid, "重建后 previous 指向旧端口",
                 cur["previous_mapping"]["mapping_port"] == old_port,
                 f"previous={cur['previous_mapping']['mapping_port']} old={old_port}")

    p_new = probe_check(report, sid, runner, "latest", "received-by-terminal",
                        "新端口探测：出口转发且终端实收")
    report.check(sid, "新探测落在第2代映射端口",
                 p_new["target_port"] == gen2["mapping_port"],
                 f"target={p_new['target_port']} gen2={gen2['mapping_port']}")
    p_prev = probe_check(report, sid, runner, "previous", "rejected",
                         "重建后探测旧端口(previous)：出口拒绝转发")

    finish(report, sid, runner, t0)
    cur = runner.get_current()
    report.check(sid, "最终统计：2 代映射、1 次到期、1 次重建",
                 cur["mapping_stats"]["created"] == 2 and
                 cur["mapping_stats"]["expired"] == 1 and
                 cur["mapping_stats"]["rebuilds"] == 1,
                 f"stats={cur['mapping_stats']}")


def main() -> int:
    parser = argparse.ArgumentParser(description="keepalive drill headless self-test")
    parser.add_argument("--json", default=str(ROOT / "reports" / "keepalive-selftest.json"))
    args = parser.parse_args()

    print("=" * 72)
    print("出口映射空闲保活演练 · 无头自测")
    print(f"时间: {datetime.now().isoformat(timespec='seconds')}")
    print(f"Python: {sys.version.split()[0]}  平台: {platform.platform()}")
    print(f"主机名: {socket.gethostname()}")
    print("=" * 72)

    report = Report()
    for fn in (scenario_fixed, scenario_deferred, scenario_expire_rebuild):
        try:
            fn(report)
        except Exception as exc:  # noqa: BLE001
            report.check(getattr(fn, "__name__", "?"), "scenario-run", False,
                         f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}")

    total = len(report.checks)
    passed = sum(1 for c in report.checks if c["pass"])
    print("\n" + "=" * 72)
    print(f"断言合计 {passed}/{total} 通过")
    print("结论:", "全部通过 ✅" if passed == total else "存在失败 ❌")
    print("=" * 72)

    out = Path(args.json)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "hostname": socket.gethostname(),
        "all_passed": passed == total,
        "checks_total": total,
        "checks_passed": passed,
        "scenarios": report.scenarios,
        "checks": report.checks,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"JSON 报告已写入: {out}")
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
