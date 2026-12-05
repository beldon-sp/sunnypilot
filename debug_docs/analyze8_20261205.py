"""Phase6c: 定向核查
  1) 曲率符号约定 (steeringAngle vs desiredCurvature) + 弯道 laneOff 方向分解
  2) radar_jump 与 cmd-jerk(actuators.accel 干净信号) 的耦合
  3) v4b 直道 40-50 饱和的上下文 (curv/转角/torque 波形)
  4) v5 弯道外抛样本画像
"""
import glob, sys, collections

sys.path.insert(0, '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/openpilot')
from tools.lib.logreader import LogReader

ROOT = '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/logs/2026-12-05/realdata'
VMAP = {'13':'v0','14':'v1','15':'v2','16':'v2','17':'v3','18':'v4a','19':'v4b','1a':'v4b','1b':'v5','1c':'v5'}

sign_same = sign_opp = 0
curv_dir_lo = collections.defaultdict(list)   # ver -> ('L'/'R', laneOff)
jerk_jumps = []   # (key, t) cmd-jerk>1.5
radar_jumps = []  # (key, t)
v4b_sat_ctx = []
v5_curve_samples = []

for segdir in sorted(glob.glob(ROOT + '/*/')):
  seg = segdir.rstrip('/').split('/')[-1]
  rk = seg.split('--')[0].lstrip('0')
  ver = VMAP.get(rk)
  if ver is None:
    continue
  try:
    lr = LogReader(segdir + 'rlog.zst')
  except Exception:
    continue
  t0 = None
  st = {'v':0.0,'ang':0.0,'gas':0,'act':0,'tq':None,'tqT':None,'accel':None,'accelT':None,
        'curv':None,'curvT':None,'laneOff':None,'leadD_prev':None}
  for msg in lr:
    if t0 is None:
      t0 = msg.logMonoTime
    t = (msg.logMonoTime - t0) / 1e9
    w = msg.which()
    if w == 'carState':
      cs = msg.carState
      st['v'], st['ang'], st['gas'] = cs.vEgo, cs.steeringAngleDeg, cs.gasPressed
    elif w == 'selfdriveState':
      st['act'] = int(msg.selfdriveState.active)
    elif w == 'carControl':
      cc = msg.carControl
      tq = cc.actuators.torque * 300.0
      ac = cc.actuators.accel
      if st['act'] and st['v'] > 3 and st['accel'] is not None:
        dt = t - st['accelT']
        if 0.02 < dt < 0.2 and abs((ac - st['accel'])/dt) > 1.5:
          jerk_jumps.append((rk, seg.split('--')[2], t))
      st['accel'], st['accelT'] = ac, t
      if st['act'] and st['v'] > 5 and abs(tq) >= 290:
        c = st['curv'] if (st['curvT'] and t - st['curvT'] < 0.3) else None
        if ver == 'v4b' and (c is None or abs(c) < 0.003) and st['v'] > 10 and len(v4b_sat_ctx) < 25:
          v4b_sat_ctx.append((rk, seg.split('--')[2], round(t,1), round(st['v']*3.6,1),
                              None if c is None else round(1/c,0), round(st['ang'],1), round(tq,0)))
      st['tq'], st['tqT'] = tq, t
    elif w == 'modelV2':
      mv = msg.modelV2
      st['curv'], st['curvT'] = mv.action.desiredCurvature, t
      if len(mv.laneLines) >= 4 and abs(mv.laneLines[1].y[0]) < 10:
        st['laneOff'] = (mv.laneLines[1].y[0] + mv.laneLines[2].y[0]) / 2.0
      c = st['curv']
      if st['act'] and st['v'] > 8 and c is not None and abs(c) > 0.003:
        if (st['ang'] > 0) == (c > 0): sign_same += 1
        else: sign_opp += 1
        if abs(c) > 0.004:
          curv_dir_lo[ver].append(('L' if c > 0 else 'R', st['laneOff']))
          if ver == 'v5' and abs(c) > 0.006 and st['laneOff'] < -0.3 and len(v5_curve_samples) < 12:
            v5_curve_samples.append((rk, seg.split('--')[2], round(t,1), round(st['v']*3.6,1),
                                     'L' if c>0 else 'R', round(1/c,0), round(st['laneOff'],2), round(st['ang'],1)))
    elif w == 'radarState':
      rd = msg.radarState
      if rd.leadOne.present:
        d = rd.leadOne.dRel
        if st['leadD_prev'] is not None and abs(d - st['leadD_prev']) > 5:
          radar_jumps.append((rk, seg.split('--')[2], t))
        st['leadD_prev'] = d

print('=== 1 曲率符号 (steeringAngle>0 与 curv>0 同号帧 / 异号帧):', sign_same, sign_opp)
print('=== 弯道 laneOff 方向分解 (ver, dir): mean laneOff, n ===')
for ver in ['v0','v2','v4b','v5']:
  for d in ('L','R'):
    vals = [lo for dd, lo in curv_dir_lo[ver] if dd == d]
    if vals:
      print(ver, d, f"{sum(vals)/len(vals):+.3f} (n={len(vals)})")
print('=== v5 弯道外抛样本 (rk,seg,t,kph,dir,R,laneOff,ang) ===')
for s in v5_curve_samples:
  print(s)
print('=== 2 radar_jump x cmd-jerk 耦合 (|cmd jerk|>1.5) ===')
jmap = collections.defaultdict(list)
for rk, si, t in jerk_jumps:
  jmap[(rk, si)].append(t)
hit = sum(1 for rk, si, t in radar_jumps if any(abs(t - x) < 1.0 for x in jmap.get((rk, si), [])))
print(f"radar_jumps={len(radar_jumps)} jerk_jumps={len(jerk_jumps)} coupled={hit} ({hit/max(1,len(radar_jumps))*100:.0f}%)")
print('=== 3 v4b 直道饱和上下文 (rk,seg,t,kph,R,ang,tq) ===')
for s in v4b_sat_ctx[:15]:
  print(s)
