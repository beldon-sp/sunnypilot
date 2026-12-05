#!/usr/bin/env python3
"""Phase 5: engage events WITH cruise context; true slow-pull cases below cruise & no lead."""
import os, sys, glob
from collections import defaultdict

BASE = "/Users/wujiafu/Documents/work/op/newsp/sunnypilot"
sys.path.insert(0, os.path.join(BASE, "openpilot"))
sys.path.insert(0, os.path.join(BASE, "opendbc_repo"))
sys.path.insert(0, os.path.join(BASE, "msgq_repo"))
from tools.lib.logreader import LogReader  # noqa

REALDATA = os.path.join(BASE, "logs/2026-12-05/realdata")
VERSION = {"00000013": "v0", "00000014": "v1", "00000015": "v2", "00000016": "v2",
           "00000017": "v3", "00000018": "v4a", "00000019": "v4b", "0000001a": "v4b",
           "0000001b": "v5", "0000001c": "v5"}

slow = []
eng_rows = []
for segdir in sorted(glob.glob(os.path.join(REALDATA, "*"))):
    base, idx = os.path.basename(segdir).rsplit("--", 1)
    rn = base.split("--")[0]
    idx = int(idx)
    ver = VERSION.get(rn, "?")
    qlog = os.path.join(segdir, "qlog.zst")
    if not os.path.exists(qlog):
        continue
    S = []; t0 = None
    for msg in LogReader(qlog):
        t = msg.logMonoTime
        if t0 is None: t0 = t
        rt = (t - t0) / 1e9
        w = msg.which()
        if w == "carState":
            cs = msg.carState
            S.append({"t": rt, "v": cs.vEgo, "cru": cs.cruiseState.speed*3.6, "cruEn": cs.cruiseState.enabled,
                      "ss": cs.standstill, "gas": cs.gasPressed, "brk": cs.brakePressed})
        elif w == "selfdriveState":
            if S: S[-1]["act"] = int(msg.selfdriveState.active)
        elif w == "carControl":
            if S:
                S[-1]["long"] = int(msg.carControl.longActive)
                S[-1]["acc"] = msg.carControl.actuators.accel
        elif w == "longitudinalPlan":
            if S:
                S[-1]["aT"] = msg.longitudinalPlan.aTarget
                S[-1]["src"] = str(msg.longitudinalPlan.longitudinalPlanSource).split(".")[-1]
                S[-1]["hl"] = int(msg.longitudinalPlan.hasLead)
        elif w == "radarState":
            if S: S[-1]["lp"] = int(msg.radarState.leadOne.present)
    for i in range(1, len(S)):
        s = S[i]
        if not (s.get("act") and not S[i-1].get("act", 0) and not s.get("ss", 1)):
            continue
        # window up to 8s, stop at user pedal
        pos_d = None; srcs = defaultdict(int); aT_min = 9; lead = 0; n = 0
        v_start = s["v"]*3.6; cru = s.get("cru") or 0
        user_pedal = False
        for j in range(i, len(S)):
            dt = S[j]["t"] - s["t"]
            if dt > 8: break
            if S[j].get("gas") or S[j].get("brk"): user_pedal = True; break
            if S[j].get("acc") is not None and pos_d is None and S[j]["acc"] > 0.15: pos_d = dt
            if S[j].get("src"): srcs[S[j]["src"]] += 1
            if S[j].get("aT") is not None: aT_min = min(aT_min, S[j]["aT"])
            lead = max(lead, S[j].get("lp", 0)); n += 1
        v_end = max((x["v"] for x in S[:j+1] if s["t"] <= x["t"] <= s["t"]+8), default=s["v"])*3.6
        gap = cru - v_start
        eng_rows.append((ver, rn, idx, round(s["t"],1), round(v_start,1), round(cru,1), round(gap,1),
                         int(bool(s.get("cruEn"))), round(pos_d,2) if pos_d is not None else None,
                         dict(srcs), round(aT_min,2) if aT_min < 9 else None, lead, user_pedal, round(v_end,1)))

print("ver route/idx  t      v0    cru   gap  cruEn posAccD srcs                    aTmin lead pedal vEnd")
for r in eng_rows:
    ver, rn, idx, t, v0, cru, gap, cruen, pos, srcs, aTmin, lead, pedal, vend = r
    flag = ""
    if gap > 2 and not pedal and lead == 0 and cru > 20:
        flag = "  <== TRUE-SLOW (below cruise, no lead, no pedal)"
    print(f"{ver:4} {rn[-4:]}/{idx:<3} {t:>6} {v0:>5} {cru:>5} {gap:>+5} {cruen:>5} {str(pos):>7} {str(srcs)[:28]:28} {str(aTmin):>6} {lead:>4} {str(pedal)[:1]:>5} {vend:>5}{flag}")
