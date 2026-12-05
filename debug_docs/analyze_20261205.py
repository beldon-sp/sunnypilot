#!/usr/bin/env python3
"""Analyze 2026-12-05 BYD drive segments: engage latency, stop behavior, speed tracking, lateral offset."""
import os, sys, json, glob
from collections import Counter, defaultdict

BASE = "/Users/wujiafu/Documents/work/op/newsp/sunnypilot"
sys.path.insert(0, os.path.join(BASE, "openpilot"))
sys.path.insert(0, os.path.join(BASE, "opendbc_repo"))
sys.path.insert(0, os.path.join(BASE, "msgq_repo"))

from tools.lib.logreader import LogReader  # noqa
from openpilot.tools.lib.route import RouteName  # noqa

REALDATA = os.path.join(BASE, "logs/2026-12-05/realdata")

segments = sorted(glob.glob(os.path.join(REALDATA, "*")))
result = {"segments": [], "engage_events": [], "stop_events": [], "speed_issues": [], "laneoff_by_seg": []}

for segdir in segments:
    route, idx = os.path.basename(segdir).rsplit("--", 1)
    qlog = os.path.join(segdir, "qlog.zst")
    if not os.path.exists(qlog):
        continue
    try:
        lr = LogReader(qlog)
    except Exception as e:
        result["segments"].append({"route": route, "idx": int(idx), "error": str(e)})
        continue

    wall0 = None; git0 = None; gitdate0 = None; branch0 = None
    prev_active = 0
    prev_lat = 0
    prev_long = 0
    prev_standstill = None
    samples = []  # engaged samples: t, vEgo, cruiseKph, aTarget, source, shouldStop, laneOff, curv, dRel, leadStatus, longActive, latActive, accelCmd, longState, standstill

    def sample_time(mono):
        return (mono - t0) / 1e9 if t0 else 0.0

    t0 = None
    for msg in lr:
        t = msg.logMonoTime
        if t0 is None:
            t0 = t
        which = msg.which()
        if which == "initData":
            try:
                wall0 = msg.initData.wallTimeNanos
                git0 = str(msg.initData.gitCommit)
                gitdate0 = str(msg.initData.gitCommitDate)
                branch0 = str(msg.initData.gitBranch)
            except Exception:
                pass
        elif which == "carState":
            cs = msg.carState
            if prev_standstill is None:
                prev_standstill = cs.standstill
            samples.append({
                "t": sample_time(t), "vEgo": cs.vEgo, "standstill": cs.standstill,
                "gas": cs.gasPressed, "brake": cs.brakePressed,
                "cruiseEnabled": cs.cruiseState.enabled, "cruiseKph": cs.cruiseState.speed * 3.6,
                "steer": cs.steeringAngleDeg,
                "buttons": [f"{b.type}" for b in cs.buttonEvents if b.pressed],
            })
        if not samples:
            samples.append({"t": sample_time(t), "vEgo": 0.0, "standstill": True, "gas": 0, "brake": 0,
                            "cruiseEnabled": False, "cruiseKph": 0, "steer": 0.0, "buttons": []})
        if which == "selfdriveState":
            ss = msg.selfdriveState
            samples[-1]["active"] = int(ss.active)
            samples[-1]["state"] = str(ss.state)
            samples[-1]["enabled"] = int(ss.enabled)
        elif which == "carControl":
            cc = msg.carControl
            samples[-1]["latActive"] = int(cc.latActive)
            samples[-1]["longActive"] = int(cc.longActive)
            samples[-1]["accelCmd"] = cc.actuators.accel
            samples[-1]["longState"] = str(cc.actuators.longControlState)
        elif which == "longitudinalPlan":
            lp = msg.longitudinalPlan
            samples[-1]["shouldStop"] = int(lp.shouldStop)
            samples[-1]["aTarget"] = lp.aTarget
            samples[-1]["planSource"] = str(lp.longitudinalPlanSource)
            samples[-1]["hasLead"] = int(lp.hasLead)
        elif which == "radarState":
            rs = msg.radarState
            lead = rs.leadOne
            samples[-1]["dRel"] = lead.dRel if lead.present else None
            samples[-1]["leadStatus"] = int(lead.present)
        elif which == "modelV2":
            mv = msg.modelV2
            if len(mv.laneLines) >= 3:
                samples[-1]["laneOff"] = (mv.laneLines[1].y[1] + mv.laneLines[2].y[1]) / 2.0
        # engage/stop transitions evaluated after loop

    # engage events: find sample where active 0->1; look back for button press
    for i, s in enumerate(samples):
        act = s.get("active", 0)
        prev = samples[i-1].get("active", 0) if i else 0
        if act and not prev:
            # find last button press (cruise*) within 10s before
            btn_t = None; btn = None
            for j in range(i, max(-1, i-500), -1):
                sj = samples[j]
                if sj.get("buttons"):
                    btns = [b for b in sj["buttons"] if b in ("setCruise", "resumeCruise", "accelCruise", "mainCruise", "gapAdjustCruise")]
                    if btns:
                        btn_t = sj["t"]; btn = btns; break
                if sj["t"] < s["t"] - 12:
                    break
            # first latActive/longActive after
            lat_t = long_t = accel_t = None
            for j in range(i, len(samples)):
                sj = samples[j]
                if sj["t"] > s["t"] + 10: break
                if lat_t is None and sj.get("latActive"): lat_t = sj["t"]
                if long_t is None and sj.get("longActive"): long_t = sj["t"]
                if accel_t is None and sj.get("accelCmd") is not None and abs(sj["accelCmd"]) > 0.01: accel_t = sj["t"]
                if lat_t is not None and long_t is not None and accel_t is not None: break
            result["engage_events"].append({
                "route": route, "idx": int(idx), "t": round(s["t"], 2),
                "vEgoKph": round(s["vEgo"]*3.6, 1),
                "btn": btn, "btn_dt": round(s["t"]-btn_t, 2) if btn_t is not None else None,
                "latActive_dt": round(lat_t-s["t"], 2) if lat_t is not None else None,
                "longActive_dt": round(long_t-s["t"], 2) if long_t is not None else None,
                "accelCmd_dt": round(accel_t-s["t"], 2) if accel_t is not None else None,
                "wall": str(wall0),
            })

    # stop events: active, standstill transition moving->stopped
    for i, s in enumerate(samples):
        if not s.get("active", 0): continue
        prev_ss = samples[i-1].get("standstill", 1) if i else 1
        if s.get("standstill") and not prev_ss and s["vEgo"] < 0.5:
            # context: 8s window before stop
            win = [x for x in samples if s["t"]-8 <= x["t"] <= s["t"]+2]
            v_before = max([x["vEgo"] for x in win if x["t"] < s["t"]], default=0)
            shouldstop_dur = sum(1 for x in win if x.get("shouldStop")) / max(1, len(win))
            leads = [x.get("dRel") for x in win if x.get("leadStatus")]
            result["stop_events"].append({
                "route": route, "idx": int(idx), "t": round(s["t"], 2),
                "vEgo_before_kph": round(v_before*3.6, 1),
                "shouldStop_frac_8s": round(shouldstop_dur, 2),
                "lead_dRel_last": leads[-1] if leads else None,
                "hasLead_last": [x.get("hasLead") for x in win if x.get("hasLead") is not None][-1:],
                "planSource_last": [x.get("planSource") for x in win if x.get("planSource") is not None][-1:],
                "laneOff_at_stop": [x.get("laneOff") for x in win if x.get("laneOff") is not None][-1:],
            })

    # speed tracking on engaged, moving, no-lead windows
    below = 0; total = 0; srcs = Counter(); aT_low = []
    seg_laneoff = []
    for s in samples:
        if not s.get("active", 0) or s.get("standstill"): continue
        ck = s.get("cruiseKph") or 0
        if ck < 20: continue
        total += 1
        vk = s["vEgo"]*3.6
        if vk < ck - 2.0:
            below += 1
            srcs[s.get("planSource", "?")] += 1
            aT_low.append(s.get("aTarget") if s.get("aTarget") is not None else 0.0)
        if s.get("laneOff") is not None and abs(s.get("desiredCurv", s.get("laneOff") or 0)) is not None:
            pass
    result["speed_issues"].append({
        "route": route, "idx": int(idx), "moving_active_samples": total,
        "below_cruise_frac": round(below/max(1, total), 3),
        "planSource_when_below": dict(srcs),
        "aTarget_mean_when_below": round(sum(aT_low)/len(aT_low), 3) if aT_low else None,
    })

    # laneOff stats on engaged moving samples with small curvature (proxy: |steer|<3 & vEgo>8)
    lo = [s["laneOff"] for s in samples if s.get("active") and not s.get("standstill") and s["vEgo"] > 8 and s.get("laneOff") is not None and abs(s.get("steer", 0)) < 3]
    if lo:
        mean = sum(lo)/len(lo)
        result["laneoff_by_seg"].append({"route": route, "idx": int(idx), "n": len(lo), "mean": round(mean, 3), "std": round((sum((x-mean)**2 for x in lo)/len(lo))**0.5, 3)})

    result["segments"].append({
        "route": route, "idx": int(idx),
        "wall": wall0, "git": git0, "gitDate": gitdate0, "branch": branch0,
        "dur_s": round((samples[-1]["t"] - samples[0]["t"]), 1) if samples else 0,
        "n_samples": len(samples),
        "vmax_kph": round(max((s["vEgo"] for s in samples), default=0)*3.6, 1),
        "engaged_frac": round(sum(s.get("active", 0) for s in samples)/max(1, len(samples)), 2),
        "cruise_kph_modes": dict(Counter(int(s["cruiseKph"]) for s in samples if s.get("cruiseEnabled") and (s["cruiseKph"] or 0) > 0).most_common(5)),
    })

with open(os.path.join(BASE, "debug_docs", "analysis_20261205.json"), "w") as f:
    json.dump(result, f, indent=1, ensure_ascii=False)

# ---- print concise summary ----
print("== SEGMENTS ==")
for s in result["segments"]:
    print(s)
print("\n== ENGAGE EVENTS (n=%d) ==" % len(result["engage_events"]))
for e in result["engage_events"][:40]:
    print(e)
print("\n== STOP EVENTS (n=%d) ==" % len(result["stop_events"]))
for e in result["stop_events"][:40]:
    print(e)
print("\n== SPEED TRACKING ==")
for s in result["speed_issues"]:
    if s["moving_active_samples"] > 50:
        print(s)
print("\n== LANEOFF (straight, engaged) ==")
for s in result["laneoff_by_seg"]:
    print(s)
