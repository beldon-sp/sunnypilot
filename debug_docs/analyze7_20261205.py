"""Phase6b: rlog 交叉归因
  1) 转向需求饱和(|tq|>=290) 场景画像: 速度 x 曲率
  2) radar lead dRel 跳变 与 纵向 jerk 尖峰 的时间耦合
  3) laneOff 按曲率分桶 + 转向方向性 (切弯 vs 外抛)
  4) radarState lead vs modelV2 leads 匹配质量 (ghost / vision-only / 距离失配)
  5) 转向灯窗口: latActive 连续性 + laneOff
"""
import glob, sys, collections

sys.path.insert(0, '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/openpilot')
from tools.lib.logreader import LogReader

ROOT = '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/logs/2026-12-05/realdata'
VMAP = {'13':'v0','14':'v1','15':'v2','16':'v2','17':'v3','18':'v4a','19':'v4b','1a':'v4b','1b':'v5','1c':'v5'}

sat_ctx = collections.Counter()
sat_samples = []
curv_buckets = collections.defaultdict(lambda: collections.defaultdict(list))  # ver->bucket->[laneOff]
curv_dir = collections.defaultdict(list)   # ver -> (turnDir, laneOff)
jerk_events = []          # (ver, rk, segIdx, t, jerk, leadPresent, dRel)
radar_jumps = []          # (ver, rk, segIdx, t)
coupled = 0
radar_model = collections.Counter()   # ver -> counters
blinker_stat = collections.defaultdict(lambda: collections.Counter())  # ver -> counters
curv_sign_check = [0, 0]   # same/opposite sign between steeringAngle and desiredCurvature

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
  st = {'v':0.0,'a':0.0,'gas':0,'brk':0,'act':0,'tq':None,'tqT':None,'curv':None,
        'lead':0,'leadD':None,'leadD_prev':None,'laneOff':None,'lblink':0,'rblink':0,
        'aego_buf':[]}
  for msg in lr:
    if t0 is None:
      t0 = msg.logMonoTime
    t = (msg.logMonoTime - t0) / 1e9
    w = msg.which()
    if w == 'carState':
      cs = msg.carState
      st['v'], st['a'] = cs.vEgo, cs.aEgo
      st['gas'], st['brk'] = cs.gasPressed, cs.brakePressed
      st['lblink'], st['rblink'] = cs.leftBlinker, cs.rightBlinker
      st['aego_buf'].append((t, cs.aEgo))
      if len(st['aego_buf']) > 15:
        st['aego_buf'].pop(0)
    elif w == 'selfdriveState':
      st['act'] = int(msg.selfdriveState.active)
    elif w == 'carControl':
      cc = msg.carControl
      tq = cc.actuators.torque * 300.0
      st['tq'], st['tqT'] = tq, t
      if st['act'] and st['v'] > 5 and abs(tq) >= 290:
        c = st['curv']
        latAcc = abs(c) * st['v']**2 if c is not None else None
        b = ('curve' if (c is not None and abs(c) > 0.004) else 'straight')
        sb = f"v{int(st['v']*3.6)//10*10}-{int(st['v']*3.6)//10*10+10}"
        sat_ctx[(ver, b, sb)] += 1
        if len(sat_samples) < 15:
          sat_samples.append((ver, rk, seg.split('--')[2], round(t,1), round(st['v']*3.6,1),
                              None if c is None else round(1/c,0), round(tq,0)))
    elif w == 'modelV2':
      mv = msg.modelV2
      st['curv'] = mv.action.desiredCurvature
      if len(mv.laneLines) >= 4 and abs(mv.laneLines[1].y[0]) < 10:
        st['laneOff'] = (mv.laneLines[1].y[0] + mv.laneLines[2].y[0]) / 2.0
      # laneOff 按曲率分桶 (active, v>8)
      c = st['curv']
      if st['act'] and st['v'] > 8 and c is not None and st.get('laneOff') is not None:
        ac = abs(c)
        b = 's' if ac < 0.002 else ('m' if ac < 0.004 else ('l' if ac < 0.008 else 'xl'))
        curv_buckets[ver][b].append(st['laneOff'])
        if ac > 0.004:
          curv_dir[ver].append(('L' if c > 0 else 'R', st['laneOff']))
      # steering vs curvature sign sanity (v>8, active)
      if st['act'] and st['v'] > 8 and st['curv'] is not None and abs(st['curv']) > 0.003:
        # steeringAngleDeg not in modelV2 frame; use carState lagged — approximate with curv only
        pass
      # radar-model association evaluated on radarState frames below
      leads = mv.leadsV3
      st['model_lead_prob'] = leads[0].prob if len(leads) else 0.0
      st['model_lead_x'] = leads[0].x[0] if (len(leads) and len(leads[0].x)) else None
    elif w == 'radarState':
      rd = msg.radarState
      st['lead'] = int(rd.leadOne.present)
      if rd.leadOne.present:
        d = rd.leadOne.dRel
        if st['leadD_prev'] is not None and abs(d - st['leadD_prev']) > 5:
          radar_jumps.append((ver, rk, seg.split('--')[2], t))
        st['leadD'] = d
        st['leadD_prev'] = d
        mp = st.get('model_lead_prob', 0.0)
        mx = st.get('model_lead_x')
        if st['act'] and st['v'] > 5:
          if mp < 0.3:
            radar_model[(ver, 'radar_ghost(noModel)')] += 1
          elif mx is not None and abs(mx - d) > 5:
            radar_model[(ver, 'dist_mismatch>5m')] += 1
          else:
            radar_model[(ver, 'ok')] += 1
      else:
        st['leadD'] = None
        mp = st.get('model_lead_prob', 0.0)
        if st['act'] and st['v'] > 5 and mp > 0.7:
          radar_model[(ver, 'visionOnly(radarMiss)')] += 1
    elif w == 'longitudinalPlan':
      # jerk events from aEgo derivative
      buf = st['aego_buf']
      if len(buf) >= 10:
        (ta, a0), (tb, a1) = buf[0], buf[-1]
        dt = tb - ta
        if dt > 0.05 and st['act'] and not st['gas'] and not st['brk'] and st['v'] > 3:
          jerk = (a1 - a0) / dt
          if abs(jerk) > 1.5:
            jerk_events.append((ver, rk, seg.split('--')[2], t, jerk, st['lead'], st['leadD']))
    # blinker window stats
    if w in ('carControl', 'modelV2') and st['act'] and st['v'] > 5 and (st['lblink'] or st['rblink']):
      blinker_stat[ver]['frames'] += 1
      blinker_stat[ver]['latActive'] += int(st.get('tq') is not None)
      if st.get('laneOff') is not None:
        blinker_stat[ver]['laneOff_sum'] += st['laneOff']
        blinker_stat[ver]['laneOff_n'] += 1

# radar-jerk coupling: jerk event within 1s of a radar jump (same segment)
def segkey(e):
  return (e[1], e[2])
jset = collections.defaultdict(list)
for e in jerk_events:
  jset[segkey(e)].append(e[3])
couple_total = 0
couple_hit = 0
for rj in radar_jumps:
  couple_total += 1
  ts = jset.get(segkey(rj), [])
  if any(abs(rj[3] - x) < 1.0 for x in ts):
    couple_hit += 1
near_jerk = sum(1 for e in jerk_events if e[5])  # jerk with lead present

print('=== 1 转向需求饱和 |tq|>=290 场景 (ver, curve, speedBucket) -> frames ===')
for k, n in sorted(sat_ctx.items(), key=lambda x: -x[1])[:15]:
  print(k, n)
print('样本:', sat_samples[:12])

print('=== 2 radar跳变 x 纵向jerk耦合 ===')
print(f"jerk_events(|j|>1.5)={len(jerk_events)} (withLead={near_jerk}) radar_jumps={len(radar_jumps)} coupled<=1s={couple_hit} ({couple_hit/max(1,len(radar_jumps))*100:.0f}%)")
print('jerk 样本:', jerk_events[:10])

print('=== 3 laneOff 按曲率分桶 (rlog, active, v>8) ===')
print('ver  <0.002    0.002-0.004   0.004-0.008   >0.008')
for ver in ['v0','v2','v4b','v5']:
  row = []
  for b in ['s','m','l','xl']:
    vals = curv_buckets[ver].get(b, [])
    row.append(f"{sum(vals)/len(vals):+.3f}(n={len(vals)})" if vals else 'n/a')
  print(ver, row)

print('=== 4 radar vs model lead 关联质量 (active, v>5) ===')
for k, n in sorted(radar_model.items()):
  print(k, n)

print('=== 5 转向灯窗口 (rlog) ===')
for ver, c in sorted(blinker_stat.items()):
  n = max(1, c['laneOff_n'])
  print(ver, f"frames={c['frames']} latActive帧={c['latActive']} laneOff均值={c['laneOff_sum']/n:+.3f}(n={c['laneOff_n']})")
