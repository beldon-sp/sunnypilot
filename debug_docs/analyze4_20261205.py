#!/usr/bin/env python3
"""Phase 4: laneOff from rlog (modelV2 absent in qlog), per-version straight-line offset."""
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
ROUTES = {"00000013", "00000016", "00000017", "0000001a", "0000001c"}

laneoff = defaultdict(list)
curv_err = defaultdict(list)

for segdir in sorted(glob.glob(os.path.join(REALDATA, "*"))):
    base, idx = os.path.basename(segdir).rsplit("--", 1)
    rn = base.split("--")[0]
    if rn not in ROUTES:
        continue
    ver = VERSION.get(rn, "?")
    rlog = os.path.join(segdir, "rlog.zst")
    if not os.path.exists(rlog):
        continue
    cur = None
    n = 0
    for msg in LogReader(rlog):
        n += 1
        w = msg.which()
        if w == "carState":
            cs = msg.carState
            if cur is None:
                cur = {}
            cur["v"] = cs.vEgo
            cur["ss"] = cs.standstill
            cur["gas"] = cs.gasPressed
            cur["steer"] = cs.steeringAngleDeg
        elif w == "selfdriveState":
            if cur is not None:
                cur["act"] = int(msg.selfdriveState.active)
        elif w == "controlsState":
            if cur is not None:
                cur["dcurv"] = msg.controlsState.desiredCurvature
                cur["acurv"] = msg.controlsState.curvature
        elif w == "modelV2":
            if cur is not None:
                try:
                    cur["lo0"] = (msg.modelV2.laneLines[1].y[0] + msg.modelV2.laneLines[2].y[0]) / 2.0
                    cur["lo1"] = (msg.modelV2.laneLines[1].y[1] + msg.modelV2.laneLines[2].y[1]) / 2.0
                except Exception:
                    pass
        if n % 4:
            continue
        # accumulate on aligned sample
        if cur and cur.get("act") and not cur.get("ss") and cur.get("v", 0) > 8:
            steer = cur.get("steer", 0)
            if abs(steer) < 3:
                if cur.get("lo0") is not None:
                    laneoff[ver].append((cur["lo0"], cur["lo1"]))
                if cur.get("dcurv") is not None and cur.get("acurv") is not None:
                    curv_err[ver].append(cur["dcurv"] - cur["acurv"])
            cur = None  # consume
    # end

print("== LANEOFF per version (straight, engaged; + = right). lo0 = at bumper, lo1 = ~10m ahead ==")
for ver in ["v0", "v2", "v3", "v4b", "v5"]:
    vals = laneoff.get(ver, [])
    if len(vals) < 30:
        print(f"{ver}: n={len(vals)} (insufficient)")
        continue
    a = [x[0] for x in vals]; b = [x[1] for x in vals]
    ma = sum(a)/len(a); mb = sum(b)/len(b)
    print(f"{ver}: n={len(vals)}  lo0 mean={ma:+.3f}m std={(sum((x-ma)**2 for x in a)/len(a))**0.5:.3f}  lo1 mean={mb:+.3f}m  p10={sorted(a)[len(a)//10]:+.3f}  p90={sorted(a)[-len(a)//10]:+.3f}")
print("\n== desiredCurv - actualCurv mean (centering bias; curvature*radius => lateral offset sign) ==")
for ver, vals in sorted(curv_err.items()):
    if len(vals) < 30: continue
    m = sum(vals)/len(vals)
    print(f"{ver}: n={len(vals)} mean={m:+.5f} 1/m std={(sum((x-m)**2 for x in vals)/len(vals))**0.5:.5f}")
