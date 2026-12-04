"""Flask 入口：UDP ECN 出口试跑页与 JSON API。

运行（本地自测，需要 Flask）::

    python -m app.server
    # 或 flask --app app.server:app run --host 0.0.0.0 --port 8000

Docker Compose 中由 Dockerfile 的 CMD 启动。
"""

from __future__ import annotations

import logging
import os

from flask import Flask, jsonify, render_template, request

from .config import (
    DEFAULT_PARAMS,
    DRILL_DEFAULT_PARAMS,
    load_drill_profiles,
    load_profiles,
)
from .drill import DrillRunner
from .runner import TestRunner

logging.basicConfig(
    level=os.environ.get("ECN_LOG_LEVEL", "INFO"),
    format="%(asctime)s %(levelname)s %(name)s | %(message)s",
)

logger = logging.getLogger("ecn-server")


def create_app() -> Flask:
    app = Flask(
        __name__,
        template_folder="templates",
        static_folder="static",
    )
    app.config["JSON_AS_ASCII"] = False
    runner = TestRunner()
    app.extensions["ecn_runner"] = runner
    drill_runner = DrillRunner()
    app.extensions["drill_runner"] = drill_runner

    # ------------------------------------------------------------------
    # 页面
    # ------------------------------------------------------------------
    @app.get("/")
    def index():
        return render_template(
            "index.html",
            defaults=DEFAULT_PARAMS,
            profiles=load_profiles(),
            drill_defaults=DRILL_DEFAULT_PARAMS,
            drill_profiles=load_drill_profiles(),
        )

    # ------------------------------------------------------------------
    # API
    # ------------------------------------------------------------------
    @app.get("/api/health")
    def health():
        return jsonify({"ok": True, "service": "ecn-udp-trial", "version": "1.0.0"})

    @app.get("/api/profiles")
    def api_profiles():
        return jsonify({"profiles": load_profiles(), "defaults": DEFAULT_PARAMS})

    @app.get("/api/params/defaults")
    def api_defaults():
        return jsonify({"defaults": DEFAULT_PARAMS})

    @app.post("/api/runs")
    def api_start_run():
        body = request.get_json(silent=True) or {}
        params = body.get("params", body)  # 兼容 {params:{...}} 或直接参数
        try:
            status = runner.start(params)
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409
        logger.info("started run %s params=%s", status["run_id"], params)
        return jsonify(status), 201

    @app.post("/api/runs/stop")
    def api_stop_run():
        try:
            return jsonify(runner.request_stop())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/runs/gate")
    def api_gate():
        """运行中屏蔽/恢复回告：{"blocked": true|false}。"""
        body = request.get_json(silent=True) or {}
        blocked = bool(body.get("blocked", False))
        try:
            return jsonify(runner.set_feedback_blocked(blocked))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.get("/api/runs/current")
    def api_current():
        status = runner.get_current()
        if status is None:
            return jsonify({"run": None})
        return jsonify({"run": status})

    @app.get("/api/runs/history")
    def api_history():
        return jsonify({"history": runner.get_history()})

    @app.get("/api/runs/<run_id>")
    def api_get_run(run_id: str):
        status = runner.get_run(run_id)
        if status is None:
            return jsonify({"error": "run not found"}), 404
        return jsonify({"run": status})

    # ------------------------------------------------------------------
    # 空闲保活演练 API
    # ------------------------------------------------------------------
    @app.get("/api/drills/profiles")
    def api_drill_profiles():
        return jsonify({
            "profiles": load_drill_profiles(),
            "defaults": DRILL_DEFAULT_PARAMS,
        })

    @app.post("/api/drills")
    def api_drill_start():
        body = request.get_json(silent=True) or {}
        params = body.get("params", body)
        try:
            return jsonify(drill_runner.start(params)), 201
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/drills/stop")
    def api_drill_stop():
        try:
            return jsonify(drill_runner.request_stop())
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/drills/keepalive")
    def api_drill_keepalive():
        """运行中开启/关闭保活：{"enabled": true|false}。"""
        body = request.get_json(silent=True) or {}
        enabled = bool(body.get("enabled", True))
        try:
            return jsonify(drill_runner.set_keepalive(enabled))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/drills/pause")
    def api_drill_pause():
        """暂停/恢复样例终端业务发包：{"paused": true|false}（保活不受影响）。"""
        body = request.get_json(silent=True) or {}
        paused = bool(body.get("paused", False))
        try:
            return jsonify(drill_runner.set_paused(paused))
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.post("/api/drills/probe")
    def api_drill_probe():
        """采集端向最近用过的映射端口发下行探测。

        body: {"target": "latest" | "previous" | "<端口号>"}
        """
        body = request.get_json(silent=True) or {}
        target = body.get("target", "latest")
        try:
            return jsonify(drill_runner.probe(str(target)))
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
        except RuntimeError as exc:
            return jsonify({"error": str(exc)}), 409

    @app.get("/api/drills/current")
    def api_drill_current():
        status = drill_runner.get_current()
        return jsonify({"drill": status})

    @app.get("/api/drills/history")
    def api_drill_history():
        return jsonify({"history": drill_runner.get_history()})

    @app.get("/api/drills/<drill_id>")
    def api_drill_get(drill_id: str):
        status = drill_runner.get_drill(drill_id)
        if status is None:
            return jsonify({"error": "drill not found"}), 404
        return jsonify({"drill": status})

    @app.errorhandler(404)
    def not_found(_err):
        if request.path.startswith("/api/"):
            return jsonify({"error": "not found"}), 404
        return render_template(
            "index.html",
            defaults=DEFAULT_PARAMS,
            profiles=load_profiles(),
            drill_defaults=DRILL_DEFAULT_PARAMS,
            drill_profiles=load_drill_profiles(),
        )

    return app


app = create_app()


if __name__ == "__main__":
    host = os.environ.get("WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("WEB_PORT", "8000"))
    logger.info("ECN UDP trial page listening on http://%s:%s", host, port)
    # threaded=True：后台试跑线程 + 轮询请求并发
    app.run(host=host, port=port, threaded=True, use_reloader=False)
