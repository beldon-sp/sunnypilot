#!/usr/bin/env python3
"""Verify pending validation debts against 2026-12-05 drive logs.

欠账清单（working memory / 2026-11-28 笔记）:
  1. locationd 鲁棒性修复 ①(gyro crosscheck 低速豁免) ③(commIssue valid-only grace 1s) ④(manager join 无界冻结)
     → 验证: 全天无 locationd 相关 SOFT_DISABLE / commIssue 告警 / locationd 进程死亡
  2. virtual sensord + chassis yaw KF 观测 onroad
     → 验证: managerState 进程状态、gyro/accel 数据健康、无 locationdTemporaryError
  3. mate v6.1 (two-level toggles, offroad recheck)
     → 验证: mate 进程存活状态、param_changes 相关异常
Output: JSON 汇总 + 告警明细
"""
import os, sys, json, glob
from collections import Counter, defaultdict

BASE = "/Users/wujiafu/Documents/work/op/newsp/sunnypilot"
sys.path.insert(0, os.path.join(BASE, "openpilot"))
sys.path.insert(0, os.path.join(BASE, "opendbc_repo"))
sys.path.insert(0, os.path.join(BASE, "msgq_repo"))

from tools.lib.logreader import LogReader  # noqa

REALDATA = os.path.join(BASE, "logs/2026-12-05/realdata")

# onroad 应该活着的进程（gate=True 前提下）；不在列表的按名字黑名单监控
WATCH_ALWAYS_DOWN = {"virtualsensord", "dmonitoringd", "dmonitoringmodeld", "qcomgpsd", "navd", "mapsd"}
WATCH_MUST_BE_UP = {"locationd", "sensord", "controlsd", "selfdrived", "card", "plannerd", "radard",
                    "pandad", "modeld", "calibrationd", "torqued", "paramsd", "lagd", "carrot_man",
                    "carrot_navi", "mapd_manager", "mate", "ui", "hardwared", "camerad"}
# 进程在段中从 True→False（崩了没拉起来 = manager 不自动重启的静默断链）
WATCH_TRANSITION = {"locationd", "sensord", "mate", "controlsd", "selfdrived", "card", "plannerd",
                    "radard", "modeld", "carrot_man", "carrot_navi", "mapd_manager", "paramsd", "torqued", "lagd"}

result = {
    "builds": Counter(),           # gitCommit -> seg count
    "wall_times": [],              # (route, idx, wallTime)
    "process_down": defaultdict(int),      # (proc, route) count of segments where proc was down mid-onroad
    "proc_transitions": [],        # route, idx, proc, from->to
    "alert_types": Counter(),      # alertType text
    "alert_texts": Counter(),      # alertText1/2
    "onroad_events": Counter(),
    "soft_disable_sources": Counter(),    # event names
    "state_counter": Counter(),    # selfdriveState.state names
    "imu_stats": {"accel_msgs": 0, "gyro_msgs": 0, "accel_max": 0.0, "gyro_max": 0.0, "accel_bad": 0, "gyro_bad": 0, "sources": Counter()},
    "log_errors": Counter(),       # error/warn logMessage texts (first 120 chars)
    "locationd_flags": Counter(),  # liveLocationKalman problems from rlog spot checks (filled separately)
    "segments": 0,
    "bad_segments": [],
}

def g(o, p, d=None):
    try:
        for part in p.split("."):
            o = getattr(o, part)
        return o
    except Exception:
        return d

segs = sorted(glob.glob(os.path.join(REALDATA, "*")))
for segdir in segs:
    base = os.path.basename(segdir)
    route, idx = base.rsplit("--", 1)
    qlog = os.path.join(segdir, "qlog.zst")
    if not os.path.exists(qlog):
        continue
    result["segments"] += 1
    try:
        lr = LogReader(qlog)
    except Exception as e:
        result["bad_segments"].append({"route": route, "idx": idx, "error": str(e)})
        continue

    prev_running = {}
    seg_wall = None
    cp_seen = False
    for m in lr:
        w = m.which()
        if w == "clocks":
            if seg_wall is None:
                seg_wall = int(m.clocks.wallTimeNanos)
                result["wall_times"][-1]["driveWallTimeNanos"] = seg_wall
                continue
        if w == "initData":
            d = m.initData
            commit = g(d, "gitCommit", "?")
            result["builds"][commit[:12]] += 1
            result["wall_times"].append({"route": route, "idx": int(idx),
                "gitSrcCommit": str(g(d, "gitSrcCommit", "?"))[:12],
                "gitCommitDate": str(g(d, "gitCommitDate", "?")),
                "gitBranch": str(g(d, "gitBranch", "?")),
                "version": str(g(d, "version", "?"))})
        elif w == "logMessage":
            lm = m.logMessage
            try:
                level = int(lm.level)
            except Exception:
                level = 0
            if level >= 2:  # WARNING=2, ERROR=3 in log.capnp Level enum
                txt = str(g(lm, "message", ""))[:120]
                if txt:
                    result["log_errors"][f"L{level}|{txt}"] += 1
        elif w == "managerState":
            ms = m.managerState
            for p in g(ms, "processes", []):
                name, running = g(p, "name", "?"), bool(g(p, "running", False))
                prev = prev_running.get(name)
                if name in WATCH_TRANSITION and prev is True and running is False:
                    result["proc_transitions"].append({"route": route, "idx": int(idx), "proc": name, "what": "True->False"})
                prev_running[name] = running
        elif w == "selfdriveState":
            ss = m.selfdriveState
            state = str(g(ss, "state", "?"))
            result["state_counter"][state] += 1
            if state == "softDisabling":
                result["soft_disable_sources"][str(g(ss, "alertType", "?"))] += 1
            at = g(ss, "alertType", "")
            if at and at != "noEntry":
                key = at
                result["alert_types"][key] += 1
                t1 = str(g(ss, "alertText1", ""))[:60]
                t2 = str(g(ss, "alertText2", ""))[:60]
                if t1 or t2:
                    result["alert_texts"][f"{t1} | {t2}"] += 1
        elif w == "onroadEvents":
            for ev in g(m.onroadEvents, "events", []):
                result["onroad_events"][str(ev.which())] += 1
        elif w in ("accelerometer", "gyroscope"):
            msg = getattr(m, w)
            try:
                src = str(msg.source)
            except Exception:
                src = "?"
            result["imu_stats"]["sources"][src] += 1
            try:
                vec = msg.acceleration if w == "accelerometer" else msg.gyroUncalibrated
                vals = [float(vec.v[i]) for i in range(3)]
            except Exception:
                result["imu_stats"]["gyro_union_miss"] = result["imu_stats"].get("gyro_union_miss", 0) + 1
                continue
            result["imu_stats"]["accel_msgs" if w == "accelerometer" else "gyro_msgs"] += 1
            mag = sum(abs(v) for v in vals)
            if any(v != v for v in vals) or mag > (100 if w == "accelerometer" else 20):
                result["imu_stats"]["accel_bad" if w == "accelerometer" else "gyro_bad"] += 1
            key = "accel_max" if w == "accelerometer" else "gyro_max"
            result["imu_stats"][key] = max(result["imu_stats"][key], mag)

    # 段结束时核对必活进程
    down = [n for n in WATCH_MUST_BE_UP if prev_running.get(n) is False]
    for n in down:
        result["process_down"][f"{n}@{route}--{idx}"] += 1

# wallTime 只有第一条（initData 每段都有?）——补充: 用 Counter 转普通 dict 输出
out = {k: (dict(v) if isinstance(v, Counter) else v) for k, v in result.items()}
out["builds"] = dict(result["builds"])
dst = os.path.join(BASE, "debug_docs/verify_debts_20261206_result.json")
with open(dst, "w") as f:
    json.dump(out, f, ensure_ascii=False, indent=1, default=str)

print(json.dumps({k: out[k] for k in ["segments", "builds", "state_counter", "alert_types", "soft_disable_sources",
                                       "onroad_events", "proc_transitions", "imu_stats"]}, ensure_ascii=False, indent=1, default=str))
print("initData samples:", json.dumps(result["wall_times"][:6] + result["wall_times"][-3:], ensure_ascii=False, default=str))
print("process_down:", json.dumps(dict(result["process_down"]), ensure_ascii=False))
print("log_errors top:", json.dumps(dict(list(result["log_errors"].items())[:30]), ensure_ascii=False, indent=1))
print("saved ->", dst)
