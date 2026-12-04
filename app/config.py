"""试跑参数、默认值与样例负载（samples/profiles.json 的加载）。"""

from __future__ import annotations

import json
import os
from pathlib import Path

# 仓库根目录（app/ 的上一级）。容器内为 /app。
ROOT_DIR = Path(__file__).resolve().parent.parent
SAMPLES_PATH = ROOT_DIR / "samples" / "profiles.json"
DATA_DIR = Path(os.environ.get("ECN_DATA_DIR", str(ROOT_DIR / "data" / "runs")))
DRILL_DATA_DIR = Path(
    os.environ.get("DRILL_DATA_DIR", str(ROOT_DIR / "data" / "drills"))
)

# 所有可调参数及取值约束（API 与页面共用）；第三项为转换函数。
PARAM_LIMITS = {
    "rate_pps": (1, 20000, int),          # 发端初始发送速率（包/秒）
    "packet_size": (24, 9000, int),      # 单个 UDP payload 总字节数
    "duration_s": (1, 300, float),        # 本轮试跑时长（秒）
    "egress_mbps": (0.05, 1000.0, float),  # 出口队列后的链路带宽
    "queue_capacity": (1, 100000, int),  # 出口队列容量（包）
    "mark_threshold": (1, 100000, int),  # ECN 标记线（队列长度，包）
    "control_interval_s": (0.05, 5.0, float),  # 发端降速控制周期
    "decrease_factor": (0.1, 0.99, float),  # 收到 CE 回告后的速率乘子
    "recovery_factor": (1.0, 2.0, float),  # 持续无 CE 后的缓慢恢复乘子
}

# 空闲保活演练参数（与 ECN 试跑参数独立，同一页面第二块）
DRILL_PARAM_LIMITS = {
    "drill_duration_s": (1, 600, float),       # 演练总时长（秒），到点自动收尾
    "idle_timeout_s": (0.5, 120, float),       # 出口映射空闲时限
    "business_rate_pps": (0.2, 100, float),    # 终端业务发包速率
    "business_packet_size": (24, 1500, int),   # 业务包 UDP 载荷字节
    "keepalive_interval_s": (0.15, 120, float),  # 固定保活周期
    "keepalive_lead_s": (0.05, 60, float),     # 推迟保活：距到期提前量
    "probe_packet_size": (21, 1500, int),      # 下行探测 UDP 载荷字节
}

DRILL_DEFAULT_PARAMS = {
    "drill_duration_s": 45,
    "idle_timeout_s": 3.0,
    "business_rate_pps": 5,
    "business_packet_size": 64,
    "keepalive_enabled": True,
    "keepalive_mode": "fixed",          # fixed=固定周期, deferred=临近到期才发
    "keepalive_interval_s": 1.0,
    "keepalive_lead_s": 0.5,
    "probe_packet_size": 48,
}

KEEPALIVE_MODES = ("fixed", "deferred")

DEFAULT_PARAMS = {
    "rate_pps": 300,
    "packet_size": 1000,
    "duration_s": 12,
    "egress_mbps": 1.0,
    "queue_capacity": 100,
    "mark_threshold": 20,
    "ecn_enabled": True,
    "block_feedback": False,
    "control_interval_s": 0.5,
    "decrease_factor": 0.6,
    "recovery_factor": 1.12,
}


def validate_params(raw: dict | None) -> dict:
    """校验并补全前端/API 传入的参数，返回干净的参数字典。"""
    raw = raw or {}
    params = dict(DEFAULT_PARAMS)

    for key, (lo, hi, caster) in PARAM_LIMITS.items():
        if key in raw and raw[key] is not None and raw[key] != "":
            try:
                value = caster(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"参数 {key} 不是合法数值: {raw[key]!r}")
            if not (lo <= value <= hi):
                raise ValueError(f"参数 {key} 必须在 [{lo}, {hi}] 之间，收到 {value}")
            params[key] = value

    for key in ("ecn_enabled", "block_feedback"):
        if key in raw and raw[key] is not None:
            value = raw[key]
            if isinstance(value, str):
                params[key] = value.lower() in ("1", "true", "yes", "on", "是")
            else:
                params[key] = bool(value)

    # 标记线不得高于队列容量
    if params["mark_threshold"] > params["queue_capacity"]:
        raise ValueError(
            f"标记线 {params['mark_threshold']} 不能大于队列容量 "
            f"{params['queue_capacity']}"
        )
    # 降速乘子必须小于 1，恢复乘子必须大于等于 1（约束已覆盖，再保险）
    if params["decrease_factor"] >= 1.0:
        raise ValueError("decrease_factor 必须小于 1")
    return params


def validate_drill_params(raw: dict | None) -> dict:
    """校验空闲保活演练参数。"""
    raw = raw or {}
    params = dict(DRILL_DEFAULT_PARAMS)
    for key, (lo, hi, caster) in DRILL_PARAM_LIMITS.items():
        if key in raw and raw[key] is not None and raw[key] != "":
            try:
                value = caster(raw[key])
            except (TypeError, ValueError):
                raise ValueError(f"参数 {key} 不是合法数值: {raw[key]!r}")
            if not (lo <= value <= hi):
                raise ValueError(f"参数 {key} 必须在 [{lo}, {hi}] 之间，收到 {value}")
            params[key] = value

    for key in ("keepalive_enabled", "keepalive_mode"):
        if key in raw and raw[key] is not None:
            value = raw[key]
            if key == "keepalive_mode":
                if isinstance(value, str):
                    value = value.strip().lower()
                if value not in KEEPALIVE_MODES:
                    raise ValueError(f"保活方式必须是 {KEEPALIVE_MODES} 之一，收到 {value!r}")
                params[key] = value
                continue
            if isinstance(value, str):
                params[key] = value.lower() in ("1", "true", "yes", "on", "是")
            else:
                params[key] = bool(value)

    mode = params["keepalive_mode"]
    # 固定周期必须短于空闲时限，否则保活来不及续期
    if mode == "fixed" and params["keepalive_interval_s"] > params["idle_timeout_s"]:
        raise ValueError(
            f"固定保活周期 {params['keepalive_interval_s']}s 必须不大于空闲时限 "
            f"{params['idle_timeout_s']}s"
        )
    # 推迟保活必须留出正到达余量：lead < idle_timeout
    if mode == "deferred" and not (
        0.05 <= params["keepalive_lead_s"] <= params["idle_timeout_s"] - 0.1
    ):
        raise ValueError(
            f"推迟保活的提前量 {params['keepalive_lead_s']}s 必须小于空闲时限 "
            f"{params['idle_timeout_s']}s 且不小于 0.05s"
        )
    return params


def load_drill_profiles() -> list[dict]:
    """读取 samples/keepalive-drills.json 中的保活演练样例。"""
    path = ROOT_DIR / "samples" / "keepalive-drills.json"
    try:
        with path.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        profiles = data.get("profiles", [])
        for p in profiles:
            p["params"] = validate_drill_params(p.get("params"))
        return profiles
    except (OSError, ValueError, json.JSONDecodeError):
        return [
            {
                "id": "keepalive-fixed",
                "name": "内置回退样例",
                "description": "终端静默期用固定周期保活。",
                "params": dict(DRILL_DEFAULT_PARAMS),
            }
        ]


def load_profiles() -> list[dict]:
    """读取 samples/profiles.json 中的样例负载；文件缺失时回退内置样例。"""
    try:
        with SAMPLES_PATH.open("r", encoding="utf-8") as fh:
            data = json.load(fh)
        profiles = data.get("profiles", [])
        # 顺手校验，避免样例文件写错导致页面报错
        for p in profiles:
            p["params"] = validate_params(p.get("params"))
        return profiles
    except (OSError, ValueError, json.JSONDecodeError):
        return [
            {
                "id": "congested",
                "name": "拥塞样例（内置回退）",
                "description": "高发送速率 + 窄出口，必然触发标记线与满队丢包。",
                "params": dict(DEFAULT_PARAMS),
            }
        ]
