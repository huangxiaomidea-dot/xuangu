"""
14:40 尾盘选股器 — Web 控制台后端
运行方式：cd tail-screener && python app.py
访问地址：http://localhost:5000
"""

import os
import sys
import re
import json
import queue
import threading
import subprocess
from datetime import datetime
from pathlib import Path

from flask import Flask, Response, jsonify, render_template, request, send_file, stream_with_context

ROOT = os.path.dirname(os.path.abspath(__file__))
NOTES_DIR = os.path.join(ROOT, "notes")
SCRIPTS_DIR = os.path.join(ROOT, "scripts")

sys.path.insert(0, ROOT)
from src import tracker  # noqa: E402

app = Flask(__name__, template_folder="templates")

# 全局运行状态
_run_state = {
    "running": False,
    "last_run": None,
    "last_status": "idle",  # idle | running | success | error
}

# 日志队列：每次启动重置，SSE 客户端从队列消费
_log_queue: queue.Queue = queue.Queue()
_log_history: list = []  # 保留本次完整日志供刷新后补全


# ── 工具函数 ────────────────────────────────────────────────

def _parse_report_md(md_path: str) -> dict:
    """解析 Markdown 报告，提取 TOP3 结构化数据"""
    try:
        text = Path(md_path).read_text(encoding="utf-8")
    except Exception:
        return {}

    run_id = Path(md_path).stem
    # run_id 格式：YYYY-MM-DD_HHMMSS（新版）或 YYYY-MM-DD（旧版兼容）
    if "_" in run_id:
        date_part, time_part = run_id.split("_", 1)
        display_time = f"{date_part} {time_part[:2]}:{time_part[2:4]}"
    else:
        date_part, display_time = run_id, run_id
    date_str = run_id

    # 提取 TOP3 表格行
    top3 = []
    in_top3 = False
    for line in text.splitlines():
        if "## TOP3" in line:
            in_top3 = True
            continue
        if in_top3 and line.startswith("## "):
            break
        if in_top3 and line.startswith("|") and not line.startswith("| :") and not line.startswith("| 排"):
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) >= 7 and cols[0].isdigit():
                top3.append({
                    "rank":    int(cols[0]),
                    "code":    cols[1],
                    "name":    cols[2],
                    "price":   cols[3],
                    "pct":     cols[4],
                    "amp":     cols[5],
                    "score":   cols[6],
                    "factors": cols[7] if len(cols) > 7 else "",
                })

    # 提取 TOP10 表格行
    top10 = []
    in_top10 = False
    for line in text.splitlines():
        if "## TOP10" in line:
            in_top10 = True
            continue
        if in_top10 and line.startswith("## "):
            break
        if in_top10 and line.startswith("|") and not line.startswith("| :") and not line.startswith("| 排"):
            cols = [c.strip() for c in line.strip().strip("|").split("|")]
            if len(cols) >= 7 and cols[0].isdigit():
                top10.append({
                    "rank":     int(cols[0]),
                    "code":     cols[1],
                    "name":     cols[2],
                    "pct":      cols[3],
                    "vol_ratio": cols[4],
                    "turnover": cols[5],
                    "amp":      cols[6],
                    "score":    cols[7] if len(cols) > 7 else "",
                })

    return {
        "date": date_str,          # 完整 run_id，用于 API 查询定位
        "date_part": date_part,    # 纯日期部分，用于展示
        "display_time": display_time,  # 友好展示文本，如 "2026-07-16 14:40"
        "top3": top3, "top10": top10, "raw": text,
    }


def _list_reports() -> list:
    """返回所有历史报告的日期列表（倒序）。排除涨停预测的 zt_* 报告，避免混进尾盘选股列表"""
    os.makedirs(NOTES_DIR, exist_ok=True)
    files = sorted(Path(NOTES_DIR).glob("*.md"), reverse=True)
    return [f.stem for f in files if not f.stem.startswith("zt_")]


def _list_zt_reports() -> list:
    """
    涨停预测的历史记录（按 run_id 倒序）。
    只认 YYYY-MM-DD_HHMMSS 命名，避免把 zt_picks.json / zt_backtest.json
    这类同名前缀的数据文件误当成预测记录。
    """
    os.makedirs(NOTES_DIR, exist_ok=True)
    files = sorted(Path(NOTES_DIR).glob("zt_*.json"), reverse=True)
    out = []
    for f in files:
        run_id = f.stem[len("zt_"):]
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}_\d{6}", run_id):
            out.append(run_id)
    return out


def _load_zt_payload(run_id: str):
    """读取涨停预测的结构化结果；run_id 形如 2026-09-17_143500"""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(_\d{6})?", run_id):
        return None
    path = os.path.join(NOTES_DIR, "zt_{}.json".format(run_id))
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return None


def _run_screener():
    """在子线程中运行选股脚本，将输出逐行放入队列"""
    global _run_state, _log_history
    _run_state["running"] = True
    _run_state["last_status"] = "running"
    _run_state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _log_history = []

    def emit(line: str):
        _log_queue.put(line)
        _log_history.append(line)

    emit(f"[web] 启动选股器 {_run_state['last_run']}")

    try:
        proc = subprocess.Popen(
            [sys.executable, os.path.join(SCRIPTS_DIR, "run_screen.py")],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            cwd=ROOT,
        )
        for line in proc.stdout:
            emit(line.rstrip())
        proc.wait()
        if proc.returncode == 0:
            _run_state["last_status"] = "success"
            emit("[web] ✅ 选股完成")
        else:
            _run_state["last_status"] = "error"
            emit(f"[web] ❌ 进程退出码 {proc.returncode}")
    except Exception as e:
        _run_state["last_status"] = "error"
        emit(f"[web] ❌ 异常：{e}")
    finally:
        _run_state["running"] = False
        # 发送结束信号
        _log_queue.put("__DONE__")


# 20日回测状态（独立于选股运行状态，可能耗时较久）
_backtest_state = {
    "running": False,
    "last_run": None,
    "last_status": "idle",  # idle | running | success | error
}


def _run_algo_backtest():
    """在子线程中运行20日历史回测脚本"""
    global _backtest_state
    _backtest_state["running"] = True
    _backtest_state["last_status"] = "running"
    _backtest_state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        proc = subprocess.run(
            [sys.executable, "-u", os.path.join(SCRIPTS_DIR, "run_algo_backtest.py")],
            cwd=ROOT, timeout=10800,  # 全市场扫描耗时较长，放宽到3小时
        )  # -u 禁用输出缓冲，进度可实时通过 journalctl -u tail-screener-web -f 查看
        _backtest_state["last_status"] = "success" if proc.returncode == 0 else "error"
    except Exception:
        _backtest_state["last_status"] = "error"
    finally:
        _backtest_state["running"] = False


# ── 涨停预测（独立页面 /zt）────────────────────────────────
_zt_state = {
    "running": False,
    "last_run": None,
    "last_status": "idle",  # idle | running | success | error
}
_zt_log_queue: queue.Queue = queue.Queue()
_zt_log_history: list = []


def _run_zt():
    """子线程运行涨停预测脚本，输出逐行进日志队列"""
    global _zt_state, _zt_log_history
    _zt_state["running"] = True
    _zt_state["last_status"] = "running"
    _zt_state["last_run"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    _zt_log_history = []

    def emit(line: str):
        _zt_log_queue.put(line)
        _zt_log_history.append(line)

    emit("[web] 启动涨停预测 {}".format(_zt_state["last_run"]))
    try:
        proc = subprocess.Popen(
            [sys.executable, "-u", os.path.join(SCRIPTS_DIR, "run_zt_screen.py")],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            universal_newlines=True,
            cwd=ROOT,
        )
        for line in proc.stdout:
            emit(line.rstrip())
        proc.wait()
        if proc.returncode == 0:
            _zt_state["last_status"] = "success"
            emit("[web] ✅ 预测完成")
        else:
            _zt_state["last_status"] = "error"
            emit("[web] ❌ 进程退出码 {}".format(proc.returncode))
    except Exception as e:
        _zt_state["last_status"] = "error"
        emit("[web] ❌ 异常：{}".format(e))
    finally:
        _zt_state["running"] = False
        _zt_log_queue.put("__DONE__")


# ── 路由 ────────────────────────────────────────────────────

@app.route("/")
def index():
    return render_template("index.html")


@app.route("/api/run", methods=["POST"])
def api_run():
    """启动选股（同一时间只允许一个实例）"""
    if _run_state["running"]:
        return jsonify({"ok": False, "msg": "选股正在运行中，请稍候"})
    # 清空上次日志队列
    while not _log_queue.empty():
        try:
            _log_queue.get_nowait()
        except queue.Empty:
            break
    t = threading.Thread(target=_run_screener, daemon=True)
    t.start()
    return jsonify({"ok": True, "msg": "选股已启动"})


@app.route("/api/status")
def api_status():
    """返回当前运行状态"""
    return jsonify({
        "running":     _run_state["running"],
        "last_run":    _run_state["last_run"],
        "last_status": _run_state["last_status"],
        "reports":     _list_reports(),
    })


@app.route("/api/logs/stream")
def api_logs_stream():
    """SSE 实时日志流"""
    def generate():
        # 先把本次已有历史日志推送（页面刷新后补全）
        for line in list(_log_history):
            yield f"data: {json.dumps(line)}\n\n"
        # 然后实时消费队列
        while True:
            try:
                line = _log_queue.get(timeout=30)
                if line == "__DONE__":
                    yield f"data: {json.dumps('__DONE__')}\n\n"
                    break
                yield f"data: {json.dumps(line)}\n\n"
            except queue.Empty:
                # 心跳，保持连接
                yield ": heartbeat\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.route("/api/report/latest")
def api_report_latest():
    """返回最新报告数据"""
    reports = _list_reports()
    if not reports:
        return jsonify({"ok": False, "msg": "暂无报告"})
    md_path = os.path.join(NOTES_DIR, f"{reports[0]}.md")
    return jsonify({"ok": True, "data": _parse_report_md(md_path)})


@app.route("/api/report/<run_id>")
def api_report(run_id):
    """返回指定运行记录的报告数据（run_id 格式：YYYY-MM-DD_HHMMSS，兼容旧版纯日期格式）"""
    # 简单防注入：只允许 YYYY-MM-DD 或 YYYY-MM-DD_HHMMSS 格式
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}(_\d{6})?", run_id):
        return jsonify({"ok": False, "msg": "报告标识格式错误"}), 400
    md_path = os.path.join(NOTES_DIR, f"{run_id}.md")
    if not os.path.exists(md_path):
        return jsonify({"ok": False, "msg": "报告不存在"})
    return jsonify({"ok": True, "data": _parse_report_md(md_path)})


@app.route("/api/track")
def api_track():
    """返回滚动复盘累计成功率（TOP3整体 + 首选）与最近结算记录"""
    stats_top3 = tracker.cumulative_stats()
    stats_top1 = tracker.cumulative_stats(rank_filter=1)
    return jsonify({
        "ok": True,
        "stats_top3": stats_top3,
        "stats_top1": stats_top1,
        "recent": tracker.recent_settled(10),
    })


@app.route("/api/algo-backtest")
def api_algo_backtest():
    """返回20日历史回测结果（若已生成）与当前运行状态"""
    result_path = os.path.join(NOTES_DIR, "algo_backtest.json")
    data = None
    if os.path.exists(result_path):
        try:
            with open(result_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception:
            data = None
    return jsonify({"ok": True, "state": _backtest_state, "data": data})


@app.route("/api/algo-backtest/run", methods=["POST"])
def api_algo_backtest_run():
    """启动20日历史回测（后台运行，耗时较久，通过 /api/algo-backtest 轮询结果）"""
    if _backtest_state["running"]:
        return jsonify({"ok": False, "msg": "回测正在运行中，请稍候"})
    t = threading.Thread(target=_run_algo_backtest, daemon=True)
    t.start()
    return jsonify({"ok": True, "msg": "回测已启动，预计需要数分钟"})


@app.route("/api/tomorrow-events", methods=["POST"])
def api_tomorrow_events():
    """针对今日TOP3个股，各预测3条明日相关事件（调用智谱GLM API联网生成，仅供参考）"""
    from src import predictor
    reports = _list_reports()
    if not reports:
        return jsonify({"ok": False, "msg": "暂无今日选股报告，无法预测相关事件"})
    md_path = os.path.join(NOTES_DIR, f"{reports[0]}.md")
    latest = _parse_report_md(md_path)
    companies = [
        {"code": r["code"], "name": r["name"]}
        for r in latest.get("top3", [])[:3]
    ]
    result = predictor.predict_company_events(companies)
    return jsonify(result)


# ── 涨停预测相关路由 ────────────────────────────────────────

@app.route("/zt")
def zt_index():
    return render_template("zt.html")


@app.route("/qmt/zt_overnight_qmt.py")
def download_zt_qmt_strategy():
    """下载标准版 QMT 内置 Python 策略（只做执行，不联网、不读文件）"""
    path = os.path.join(ROOT, "qmt", "zt_overnight_qmt.py")
    if not os.path.exists(path):
        return "Not Found", 404
    return send_file(path, as_attachment=True, download_name="zt_overnight_qmt.py")


@app.route("/api/zt/run", methods=["POST"])
def api_zt_run():
    """启动涨停预测（同一时间只允许一个实例）"""
    if _zt_state["running"]:
        return jsonify({"ok": False, "msg": "预测正在运行中，请稍候"})
    while not _zt_log_queue.empty():
        try:
            _zt_log_queue.get_nowait()
        except queue.Empty:
            break
    t = threading.Thread(target=_run_zt, daemon=True)
    t.start()
    return jsonify({"ok": True, "msg": "预测已启动"})


@app.route("/api/zt/status")
def api_zt_status():
    return jsonify({
        "running":     _zt_state["running"],
        "last_run":    _zt_state["last_run"],
        "last_status": _zt_state["last_status"],
        "reports":     _list_zt_reports(),
    })


@app.route("/api/zt/logs/stream")
def api_zt_logs_stream():
    """SSE 实时日志流"""
    def generate():
        for line in list(_zt_log_history):
            yield "data: {}\n\n".format(json.dumps(line))
        while True:
            try:
                line = _zt_log_queue.get(timeout=30)
                if line == "__DONE__":
                    yield "data: {}\n\n".format(json.dumps("__DONE__"))
                    break
                yield "data: {}\n\n".format(json.dumps(line))
            except queue.Empty:
                yield ": heartbeat\n\n"

    return Response(
        stream_with_context(generate()),
        mimetype="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.route("/api/zt/latest")
def api_zt_latest():
    reports = _list_zt_reports()
    if not reports:
        return jsonify({"ok": False, "msg": "暂无预测记录"})
    data = _load_zt_payload(reports[0])
    if not data:
        return jsonify({"ok": False, "msg": "预测结果读取失败"})
    return jsonify({"ok": True, "data": data})


@app.route("/api/zt/report/<run_id>")
def api_zt_report(run_id):
    data = _load_zt_payload(run_id)
    if not data:
        return jsonify({"ok": False, "msg": "记录不存在或标识格式错误"}), 404
    return jsonify({"ok": True, "data": data})


@app.route("/api/zt/backtest")
def api_zt_backtest():
    """返回最近一次回测归因结果，供页面如实展示策略的真实表现"""
    path = os.path.join(NOTES_DIR, "zt_backtest.json")
    if not os.path.exists(path):
        return jsonify({"ok": False, "msg": "尚未运行回测（scripts/run_zt_backtest.py）"})
    try:
        with open(path, "r", encoding="utf-8") as f:
            return jsonify({"ok": True, "data": json.load(f)})
    except Exception as e:
        return jsonify({"ok": False, "msg": "回测结果读取失败：{}".format(e)})


def _dedupe_picks(picks):
    """
    同一 (date, code) 只留一条：已结算优先，其次 run_id 最早的。

    写侧（scripts/run_zt_screen.py）已经去重，这里再兜一层 ——
    历史遗留的 zt_picks.json 里已经写进去的重复记录，
    不改文件也能让页面立刻显示正确。
    """
    best = {}
    for p in picks:
        k = (str(p.get("date")), str(p.get("code")))
        cur = best.get(k)
        if cur is None:
            best[k] = p
            continue
        if bool(p.get("settled")) != bool(cur.get("settled")):
            if p.get("settled"):
                best[k] = p
        elif str(p.get("run_id", "")) < str(cur.get("run_id", "")):
            best[k] = p
    return sorted(best.values(),
                  key=lambda p: (str(p.get("date")), int(p.get("rank") or 0)))


@app.route("/api/zt/track")
def api_zt_track():
    """
    滚动复盘：读 notes/zt_picks.json。
    三个口径分开报，别混：
      成交率    = 14:50 那一单真的排到了的比例（用 T 日 14:45-15:00 分时复核）
      成交后收益 = 只在成交单上算平均收益
      组合期望   = 未成交按空仓(0)计  ← 实盘账户拿到的是这个
    """
    picks_file = os.path.join(NOTES_DIR, "zt_picks.json")
    picks = []
    if os.path.exists(picks_file):
        try:
            with open(picks_file, "r", encoding="utf-8") as f:
                picks = json.load(f)
        except Exception:
            picks = []
    picks = _dedupe_picks(picks)
    settled = [p for p in picks if p.get("settled")]
    n = len(settled)
    rets = [float(p.get("ret_open", 0) or 0) for p in settled]
    rets9 = [float(p.get("ret_935", 0) or 0) for p in settled]
    known = [p for p in settled if p.get("filled") is not None]
    filled = [p for p in known if p.get("filled")]
    bag = [float(p.get("ret_open", 0) or 0) if p.get("filled") else 0.0 for p in known]
    stats = {
        "total": n,
        "avg_ret": round(sum(rets) / n, 3) if n else None,
        "win_rate": round(sum(1 for r in rets if r > 0) / n * 100, 1) if n else None,
        "avg_ret_935": round(sum(rets9) / n, 3) if n else None,
        "seal_rate": round(sum(p.get("win_seal", 0) for p in settled) / n * 100, 1) if n else None,
        "open_limit": sum(p.get("win_open_limit", 0) for p in settled),
        # ── 挂单成交口径（本页主张的口径）──
        "fill_rate": round(len(filled) / float(len(known)) * 100, 1) if known else None,
        "filled": len(filled),
        "fill_known": len(known),
        "unknown_fill": n - len(known),
        "avg_ret_filled": (round(sum(float(p.get("ret_open", 0) or 0) for p in filled) / len(filled), 3)
                           if filled else None),
        "expectancy": round(sum(bag) / len(bag), 3) if bag else None,
        # 兼容旧字段，避免前端其它位置取值报错
        "seal_wins": sum(p.get("win_seal", 0) for p in settled),
        "open_wins": sum(p.get("win_open_limit", 0) for p in settled),
    }
    recent = sorted(settled, key=lambda p: p.get("settle_date", ""), reverse=True)[:10]
    return jsonify({"ok": True, "stats": stats, "recent": recent})


if __name__ == "__main__":
    print("=" * 50)
    print("  14:40 尾盘选股器 Web 控制台")
    print("  访问地址：http://localhost:5000")
    print("=" * 50)
    app.run(host="0.0.0.0", port=5000, debug=False, threaded=True)
