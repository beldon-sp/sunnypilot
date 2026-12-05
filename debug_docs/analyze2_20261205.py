#!/usr/bin/env python3
"""Phase 2: engage outliers, vision-stop windows, laneOff stats."""
import os, sys, glob, json
from collections import defaultdict

BASE = "/Users/wujiafu/Documents/work/op/newsp/sunnypilot"
sys.path.insert(0, os.path.join(BASE, "openpilot"))
sys.path.insert(0, os.path.join(BASE, "opendbc_repo"))
sys.path.insert(0, os.path.join(BASE, "msgq_repo"))
from tools.lib.logreader import LogReader  # noqa

REALDATA = os.path.join(BASE, "logs/2026-12-05/realdata")
VERSION = {  # route -> code version
    "00000013": "v0", "00000014": "v1", "00000015": "v2", "00000016": "v2",
    "00000017": "v3", "00000018": "v4a", "00000019": "v4b", "0000001a": "v4b",
    "0000001b": "v5", "0000001c": "v5",
}

engage_out, btn_counts = [], defaultdict(int)
vision_stops = defaultdict(list)
laneoff = defaultdict(list)
close_follow = []

for segdir in sorted(glob.glob(os.path.join(REALDATA, "*"))):
    rn, idx = os.path.basename(segdir).rsplit("--", 1)
    ver = VERSION.get(rn, "?")
    qlog = os.path.join(segdir, "qlog.zst")
    if not os.path.exists(qlog):
        continue
    samples = []
    t0 = None
    for msg in LogReader(qlog):
        t = msg.logMonoTime
        if t0 is None:
            t0 = t
        rt = (t - t0) / 1e9
        w = msg.which()
        if w == "carState":
            cs = msg.carState
            samples.append({"t": rt, "vEgo": cs.vEgo, "ss": cs.standstill, "gas": cs.gasPressed,
                            "brake": cs.brakePressed, "steer": cs.steeringAngleDeg,
                            "btns": [(str(b.type), rt) for b in cs.buttonEvents if b.pressed]})
            for b, _ in samples[-1]["btns"]:
                btn_counts[(rn, ver, b)] += 1
        elif w == "selfdriveState":
            if samples:
                samples[-1]["active"] = int(msg.selfdriveState.active)
        elif w == "carControl":
            if samples:
                samples[-1]["lat"] = int(msg.carControl.latActive)
                samples[-1]["long"] = int(msg.carControl.longActive)
                samples[-1]["acc"] = msg.carControl.actuators.accel
        elif w == "longitudinalPlan":
            if samples:
                samples[-1]["sStop"] = int(msg.longitudinalPlan.shouldStop)
                samples[-1]["aT"] = msg.longitudinalPlan.aTarget
                samples[-1]["src"] = str(msg.longitudinalPlan.longitudinalPlanSource)
                samples[-1]["hasLead"] = int(msg.longitudinalPlan.hasLead)
        elif w == "radarState":
            if samples:
                samples[-1]["lead"] = int(msg.radarState.leadOne.present)
                samples[-1]["dRel"] = msg.radarState.leadOne.dRel
        elif w == "modelV2":
            if samples:
                mv = msg.modelV2
                try:
                    samples[-1]["laneOff"] = (mv.laneLines[1].y[1] + mv.laneLines[2].y[1]) / 2.0
                except Exception:
                    pass
                try:
                    samples[-1]["mlpx"] = mv.leads.v3[0].x[0] if len(mv.leads.v3) else None
                except Exception:
                    pass

    # --- engage outliers ---
    for i in range(1, len(samples)):
        s, p = samples[i], samples[i-1]
        if s.get("active") and not p.get("active") and not s.get("ss", 1):
            # moving engage: find lat/long/accel onset
            lat_d = long_d = acc_d = None
            for j in range(i, len(samples)):
                sj = samples[j]
                dt = sj["t"] - s["t"]
                if dt > 8: break
                if lat_d is None and sj.get("lat"): lat_d = dt
                if long_d is None and sj.get("long"): long_d = dt
                if acc_d is None and sj.get("acc") is not None and abs(sj["acc"]) > 0.05: acc_d = dt
            if (lat_d or 0) > 1.5 or (long_d or 0) > 1.5 or (acc_d or 0) > 1.5:
                engage_out.append({"route": rn, "ver": ver, "t": round(s["t"],1), "vEgoKph": round(s["vEgo"]*3.6,1),
                                   "lat": round(lat_d or -1,2), "long": round(long_d or -1,2), "acc": round(acc_d or -1,2)})
    # --- shouldStop runs with no radar lead (vision stop) ---
    run = None
    for i, s in enumerate(samples):
        ssv = s.get("sStop", 0)
        if ssv and run is None:
            run = {"start": i, "maxV": 0, "aTmin": 9}
        if run is not None:
            run["maxV"] = max(run["maxV"], s.get("vEgo", 0))
            if s.get("aT") is not None:
                run["aTmin"] = min(run["aTmin"], s["aT"])
            run["lead_seen"] = run.get("lead_seen", 0) + s.get("lead", 0)
            run["n"] = run.get("n", 0) + 1
            run["end"] = i
            if not ssv or i == len(samples) - 1:
                n = run["n"]
                if n >= 8 and run["lead_seen"] < n * 0.2:  # >=3s, mostly no lead
                    seg = samples[run["end"]:min(len(samples), run["end"]+30)]
                    stopped = any(x.get("ss") for x in seg)
                    vision_stops[ver].append({
                        "route": rn, "idx": int(idx), "t": round(samples[run["start"]]["t"],1),
                        "vAtStart": round(run["maxV"]*3.6,1), "aTmin": round(run["aTmin"],2),
                        "durS": round(n*0.4,1), "stopped": stopped,
                        "laneOff_mid": samples[(run["start"]+run["end"])//2].get("laneOff")})
                run = None
    # --- close follow at stop (lead < 3.5m) ---
    for i, s in enumerate(samples):
        if s.get("ss") and s.get("active") and s.get("lead") and s.get("dRel") is not None and s["dRel"] < 3.5:
            close_follow.append({"route": rn, "idx": int(idx), "t": round(s["t"],1), "dRel": round(s["dRel"],2)})
    # --- laneOff (straight & engaged & moving) ---
    for s in samples:
        lo = s.get("laneOff")
        if s.get("active") and not s.get("ss") and s.get("vEgo",0) > 8 and lo is not None and abs(s.get("steer",0)) < 3:
            laneoff[ver].append(lo)

print("== ENGAGE OUTLIERS (moving engage, any onset >1.5s) ==")
for e in engage_out:
    print(e)
print("total:", len(engage_out))
print("\n== BUTTON EVENT TYPES (sample counts per route/version/type) ==")
for (rn, ver, b), c in sorted(btn_counts.items()):
    print(rn, ver, b, c)
print("\n== VISION STOPS (shouldStop>=3s, mostly NO radar lead) ==")
for ver, lst in sorted(vision_stops.items()):
    print(f"--- {ver} (n={len(lst)}) ---")
    for e in lst:
        print(e)
print("\n== CLOSE FOLLOW AT STANDSTILL (lead dRel<3.5m) ==")
for e in close_follow[:30]:
    print(e)
print("total:", len(close_follow))
print("\n== LANEOFF (straight, engaged, mean; + = right) ==")
for ver, vals in sorted(laneoff.items()):
    if len(vals) < 30: continue
    m = sum(vals)/len(vals)
    sd = (sum((x-m)**2 for x in vals)/len(vals))**0.5
    print(f"{ver}: n={len(vals)} mean={m:.3f} std={sd:.3f}")
