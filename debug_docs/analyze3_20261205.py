#!/usr/bin/env python3
"""Phase 3: clean engage metrics, OP-commanded stop classification, modelV2 debug."""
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

engages = []
stops = defaultdict(list)
modelv2_seen = False
laneoff_dbg = 0

for segdir in sorted(glob.glob(os.path.join(REALDATA, "*"))):
    base, idx = os.path.basename(segdir).rsplit("--", 1)
    rn = base.split("--")[0]
    idx = int(idx)
    ver = VERSION.get(rn, "?")
    qlog = os.path.join(segdir, "qlog.zst")
    if not os.path.exists(qlog):
        continue
    S = []
    t0 = None
    for msg in LogReader(qlog):
        t = msg.logMonoTime
        if t0 is None:
            t0 = t
        rt = (t - t0) / 1e9
        w = msg.which()
        if w == "carState":
            cs = msg.carState
            S.append({"t": rt, "v": cs.vEgo, "ss": cs.standstill, "gas": cs.gasPressed,
                      "brk": cs.brakePressed, "cruEn": cs.cruiseState.enabled})
        elif w == "selfdriveState":
            if S:
                S[-1]["act"] = int(msg.selfdriveState.active)
                S[-1]["st"] = str(msg.selfdriveState.state)
        elif w == "carControl":
            if S:
                S[-1]["lat"] = int(msg.carControl.latActive)
                S[-1]["long"] = int(msg.carControl.longActive)
                S[-1]["acc"] = msg.carControl.actuators.accel
        elif w == "longitudinalPlan":
            if S:
                S[-1]["sS"] = int(msg.longitudinalPlan.shouldStop)
                S[-1]["aT"] = msg.longitudinalPlan.aTarget
                S[-1]["src"] = str(msg.longitudinalPlan.longitudinalPlanSource)
                S[-1]["hl"] = int(msg.longitudinalPlan.hasLead)
        elif w == "radarState":
            if S:
                S[-1]["lp"] = int(msg.radarState.leadOne.present)
                S[-1]["dR"] = msg.radarState.leadOne.dRel
        elif w == "modelV2":
            modelv2_seen = True
            if S:
                mv = msg.modelV2
                try:
                    S[-1]["lo"] = (mv.laneLines[1].y[1] + mv.laneLines[2].y[1]) / 2.0
                except Exception:
                    pass

    # engage events (any speed)
    for i in range(1, len(S)):
        if S[i].get("act") and not S[i-1].get("act", 0):
            s = S[i]
            lat_d = long_d = pos_d = None
            accs0_3 = []
            for j in range(i, len(S)):
                dt = S[j]["t"] - s["t"]
                if dt > 6: break
                if lat_d is None and S[j].get("lat"): lat_d = dt
                if long_d is None and S[j].get("long"): long_d = dt
                if S[j].get("acc") is not None:
                    if dt < 3.0: accs0_3.append(S[j]["acc"])
                    if pos_d is None and S[j]["acc"] > 0.15: pos_d = dt
            v5 = max((x["v"] for x in S if s["t"] <= x["t"] <= s["t"]+5), default=s["v"])
            engages.append({
                "ver": ver, "route": rn, "idx": idx, "t": round(s["t"], 1),
                "v0": round(s["v"]*3.6, 1), "ss0": int(s.get("ss", 0)),
                "cruEn": int(bool(s.get("cruEn"))),
                "lat_d": round(lat_d, 2) if lat_d is not None else None,
                "long_d": round(long_d, 2) if long_d is not None else None,
                "posAcc_d": round(pos_d, 2) if pos_d is not None else None,
                "acc_min3s": round(min(accs0_3), 2) if accs0_3 else None,
                "acc_mean3s": round(sum(accs0_3)/len(accs0_3), 2) if accs0_3 else None,
                "v5": round(v5*3.6, 1),
                "lead3s": round(sum(S[j].get("lp", 0) for j in range(i, min(len(S), i+20))) / 20, 2),
            })
    # OP-commanded stop: active, no gas, no brake, v decreasing to standstill
    for i in range(1, len(S)):
        s = S[i]
        if s.get("act") and s.get("ss") and not S[i-1].get("ss", 1) and not s.get("gas") and not s.get("brk"):
            win = [x for x in S if s["t"]-6 <= x["t"] <= s["t"]]
            if not win: continue
            noUser = all(not x.get("gas") and not x.get("brk") for x in win)
            if not noUser: continue
            lastlp = [x.get("lp", 0) for x in win]
            stops[ver].append({
                "route": rn, "idx": idx, "t": round(s["t"], 1),
                "vBefore": round(max(x["v"] for x in win)*3.6, 1),
                "lead_frac6s": round(sum(lastlp)/max(1, len(lastlp)), 2),
                "dRel_last": next((round(x["dR"],1) for x in reversed(win) if x.get("lp")), None),
                "src": next((x.get("src") for x in reversed(win) if x.get("src")), "?"),
                "sS_frac": round(sum(x.get("sS", 0) for x in win)/len(win), 2),
                "aT_min": round(min(x.get("aT") for x in win if x.get("aT") is not None), 2) if any(x.get("aT") is not None for x in win) else None,
            })

print("modelV2_seen:", modelv2_seen)
print("\n== ENGAGE EVENTS (n=%d) ==" % len(engages))
print(f"{'ver':4} {'route/idx':>22} {'t':>7} {'v0':>5} {'ss0':>3} {'cruEn':>5} {'lat_d':>6} {'long_d':>6} {'posAcc_d':>8} {'accMin3':>7} {'accMean3':>8} {'v@5s':>5} {'lead3s':>6}")
for e in engages:
    print(f"{e['ver']:4} {e['route'][-6:]:>4}/{e['idx']:<3} {e['t']:>7} {e['v0']:>5} {e['ss0']:>3} {e['cruEn']:>5} {str(e['lat_d']):>6} {str(e['long_d']):>6} {str(e['posAcc_d']):>8} {str(e['acc_min3s']):>7} {str(e['acc_mean3s']):>8} {e['v5']:>5} {e['lead3s']:>6}")
print("\n== OP-COMMANDED STOPS (no user pedal, classified) ==")
for ver, lst in sorted(stops.items()):
    print(f"--- {ver} (n={len(lst)}) ---")
    for e in lst:
        print(e)
