#!/usr/bin/env python3
# BYD v2/v5 控制诊断采集 — 存档版（与设备 /data/v2_capture.py 一致）。
# 单实例 flock 锁 + 不中途截断；开机自启见 debug_docs §8.3 / §8.6。
#
# 部署到设备：
#   scp -i <key> debug_docs/v2_capture.py comma@<ip>:/data/v2_capture.py
# 挂自启（OTA 会覆盖 launch_openpilot.sh，需重加）：
#   printf '%s\n' '#!/usr/bin/env bash' \
#     '( setsid /usr/local/venv/bin/python /data/v2_capture.py >/data/v2_capture.out 2>&1 & )  # v2-capture autostart' \
#     'exec ./launch_chffrplus.sh' > /data/openpilot/launch_openpilot.sh
# 手动跑：
#   cd /data && nohup setsid /usr/local/venv/bin/python /data/v2_capture.py </dev/null >/data/v2_capture.out 2>&1 &
# 输出：/data/v2_log.csv（拉回见 logs/<date>/capture/）。离线分析主用 realdata 的 rlog.zst。
import sys, os, time, csv, fcntl
sys.path[:0] = ["/data/openpilot"]
from openpilot.cereal import messaging
LOCK = open("/data/v2_capture.lock", "w")
try:
    fcntl.flock(LOCK, fcntl.LOCK_EX | fcntl.LOCK_NB)
except OSError:
    print("another capture holds the lock, exiting"); sys.exit(0)
SERVICES = ["carState", "carControl", "controlsState", "longitudinalPlan", "radarState",
            "selfdriveState", "carParams", "deviceState", "modelV2"]
OUT = "/data/v2_log.csv"; MAX_BYTES = 200000000
FIELDS = ["t", "engaged", "vEgoKph", "cruiseKph", "accelGap", "gas", "brake", "standstill", "resume",
          "plan_aTarget", "plan_shouldStop", "cc_longActive", "cc_enabled", "cc_accel", "cc_jerk",
          "lead_dRel", "lead_vRel", "lat_ctrl_mode", "desiredCurv", "cc_torque", "cc_steerAngle",
          "meas_steerAngle", "drv_torque", "lat_err", "lat_cmd", "lat_sat", "NOACCEL", "SHAKE",
          "laneOff", "hasLead"]
def g(o, p, d=None):
    for k in p.split("."):
        try: o = getattr(o, k)
        except Exception: return d
    return o
def fnum(x):
    try: return float(x)
    except: return float("nan")
sm = messaging.SubMaster(SERVICES); t0 = time.monotonic(); last = 0.0
def fresh():
    try:
        if os.path.exists(OUT) and os.path.getsize(OUT) > MAX_BYTES:
            os.replace(OUT, "/data/v2_log.prev.csv")
    except Exception: pass
    fo = open(OUT, "w", newline=""); w = csv.writer(fo); w.writerow(FIELDS); fo.flush(); return fo, w
fo, w = fresh()
while True:
    try:
        sm.update(250)
        if not (sm.updated["controlsState"] and sm.alive["controlsState"]):
            if time.monotonic() - last > 10:
                try: fo.flush()
                except Exception: pass
            continue
        cs = sm["carState"] if sm.alive["carState"] else None
        if cs is None: continue
        cc = sm["carControl"] if sm.alive["carControl"] else None
        lp = sm["longitudinalPlan"] if sm.alive["longitudinalPlan"] else None
        rs = sm["radarState"] if sm.alive["radarState"] else None
        sd = sm["selfdriveState"] if sm.alive["selfdriveState"] else None
        ctrl = sm["controlsState"]; lat = ctrl.lateralControlState
        v = cs.vEgo * 3.6; cspd = g(cs, "cruiseState.speed", 0.0) * 3.6; gap = cspd - v
        gas = g(cs, "gasPressed", False); brk = g(cs, "brakePressed", False); st = g(cs, "standstill", False)
        eng = bool(g(sd, "active", False))
        aT = fnum(g(lp, "aTarget", "nan")); sStop = g(lp, "shouldStop", False); hasLead = bool(g(lp, "hasLead", False))
        longAct = g(cc, "longActive", False); ccEn = g(cc, "enabled", False)
        ccAcc = fnum(g(cc, "actuators.accel", "nan")); ccJerk = fnum(g(cc, "actuators.jerk", "nan"))
        resume = g(cc, "cruiseControl.resume", False)
        try: ld = fnum(rs.leads[0].dRel); lv = fnum(rs.leads[0].vRel)
        except: ld = lv = float("nan")
        dcurv = fnum(g(ctrl, "desiredCurvature", "nan")); ccT = fnum(g(cc, "actuators.torque", "nan"))
        ccSA = fnum(g(cc, "actuators.steeringAngleDeg", "nan")); measSA = fnum(g(cs, "steeringAngleDeg", "nan"))
        drvT = g(cs, "steeringTorque", 0.0)
        le = lc = ls = float("nan")
        try:
            if lat.which() == "torqueState":
                ts = lat.torqueState; le = fnum(ts.error); lc = fnum(ts.cmd); ls = fnum(ts.saturation)
        except: pass
        laneOff = float("nan")
        try:
            ll = sm["modelV2"].laneLines
            if len(ll) >= 3 and len(ll[1].y) > 1 and len(ll[2].y) > 1:
                laneOff = (ll[1].y[1] + ll[2].y[1]) / 2.0
        except Exception: pass
        NOACCEL = int(eng and not gas and not brk and not st and gap > 1.0
                      and (aT == aT and aT > -0.1) and (ccAcc == ccAcc and ccAcc < 0.1))
        w.writerow([round(time.monotonic() - t0, 2), int(eng), round(v, 1), round(cspd, 1), round(gap, 2),
                    int(gas), int(brk), int(st), int(resume), round(aT, 3), int(sStop), int(longAct), int(ccEn),
                    round(ccAcc, 3), round(ccJerk, 3), round(ld, 2), round(lv, 2), lat.which(), round(dcurv, 4),
                    round(ccT, 3), round(ccSA, 2), round(measSA, 2), round(drvT, 1), round(le, 3), round(lc, 3),
                    round(ls, 3), NOACCEL, 0, round(laneOff, 3), int(hasLead)])
        now = time.monotonic()
        if now - last >= 2.0:
            fo.flush(); last = now
    except Exception:
        try: fo.flush()
        except Exception: pass
        time.sleep(1)
