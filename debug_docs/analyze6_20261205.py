"""Phase6a: 四维深挖（横向/纵向/转弯/雷达基础指标）—— qlog 全量扫描。
  A 横向: 转矩 std/chatter/饱和, latctrl error, saturated
  B 纵向: accel cmd jerk, aTarget 跟踪, OP 停车质量
  C 转弯: 转向灯事件, disengage 原因, 大曲率段(转向角代理)
  D 雷达: lead present/radar 占比, dRel 跳变, 抖动, FCW
"""
import glob, sys, collections

sys.path.insert(0, '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/openpilot')
from tools.lib.logreader import LogReader

ROOT = '/Users/wujiafu/Documents/work/op/newsp/sunnypilot/logs/2026-12-05/realdata'
VMAP = {'13':'v0','14':'v1','15':'v2','16':'v2','17':'v3','18':'v4a','19':'v4b','1a':'v4b','1b':'v5','1c':'v5'}

lat = collections.defaultdict(list)
lon = collections.defaultdict(list)
events = {'stops': [], 'disengage': [], 'blinker': [], 'fcw': [], 'radar_jump': []}
radar = collections.defaultdict(lambda: collections.Counter())
srcdist = collections.defaultdict(lambda: collections.Counter())
curve = collections.defaultdict(list)  # ver -> (t, segIdx, v, ang, lat, laneAct) |ang|>25deg

for segdir in sorted(glob.glob(ROOT + '/*/')):
  seg = segdir.rstrip('/').split('/')[-1]
  rk = seg.split('--')[0].lstrip('0')
  ver = VMAP.get(rk)
  if ver is None:
    continue
  try:
    lr = LogReader(segdir + 'qlog.zst')
  except Exception:
    continue
  t0 = None
  st = {'v':0.0,'a':0.0,'act':0,'long':0,'gas':0,'brk':0,'cruise':0.0,
        'lblink':0,'rblink':0,'torque':None,'torqueT':None,'accel':None,'accelT':None,
        'steerTorque':0,'lead':0,'leadD':None,'leadPrev':0,'leadPrevT':None,
        'stopWin':None,'ang':0.0}
  for msg in lr:
    if t0 is None:
      t0 = msg.logMonoTime
    t = (msg.logMonoTime - t0) / 1e9
    w = msg.which()
    if w == 'carState':
      cs = msg.carState
      st['v'], st['a'] = cs.vEgo, cs.aEgo
      st['gas'], st['brk'] = cs.gasPressed, cs.brakePressed
      st['steerTorque'] = cs.steeringTorque
      st['cruise'] = cs.cruiseState.speed
      st['ang'] = cs.steeringAngleDeg
      if cs.leftBlinker and not st['lblink']:
        events['blinker'].append((ver, rk, seg.split('--')[2], round(t,1), 'L', None))
      if cs.rightBlinker and not st['rblink']:
        events['blinker'].append((ver, rk, seg.split('--')[2], round(t,1), 'R', None))
      st['lblink'], st['rblink'] = cs.leftBlinker, cs.rightBlinker
      for b in cs.buttonEvents:
        if b.pressed and 'cancel' in str(b.type).lower() and st['act']:
          events['disengage'].append((ver, rk, seg.split('--')[2], round(t,1), 'cancel', st['lblink'] or st['rblink']))
    elif w == 'selfdriveState':
      prev_act = st['act']
      st['act'] = int(msg.selfdriveState.active)
      if prev_act and not st['act']:
        cause = 'other'
        if st['brk']: cause = 'brake'
        elif abs(st['steerTorque']) > 40: cause = 'steer'
        events['disengage'].append((ver, rk, seg.split('--')[2], round(t,1), cause, st['lblink'] or st['rblink']))
    elif w == 'carControl':
      cc = msg.carControl
      st['lat'], st['long'] = int(cc.latActive), int(cc.longActive)
      tq = cc.actuators.torque * 300.0
      if st['act'] and st['v'] > 5:
        if st['torque'] is not None and st['torqueT'] is not None:
          dt = t - st['torqueT']
          if dt > 0.005:
            lat[ver].append({'d': tq - st['torque'], 'dt': dt, 'tq': tq})
        st['torque'], st['torqueT'] = tq, t
      else:
        st['torque'], st['torqueT'] = None, None
      ac = cc.actuators.accel
      if st['act'] and st['long'] and st['v'] > 3:
        if st['accel'] is not None and st['accelT'] is not None:
          dt = t - st['accelT']
          if dt > 0.02:
            lon[ver].append({'j': (ac - st['accel']) / dt, 'a': ac, 'v': st['v'],
                             'cruise': st['cruise'], 'lead': st['lead']})
        st['accel'], st['accelT'] = ac, t
      else:
        st['accel'], st['accelT'] = None, None
      if st['act'] and st['lat'] and abs(st['ang']) > 25 and st['v'] > 5:
        curve[ver].append({'v': st['v'], 'ang': st['ang'], 'a': st['a']})
    elif w == 'controlsState':
      lcs = msg.controlsState.lateralControlState
      if str(lcs.which()) == 'torqueState' and st['act'] and st['v'] > 5:
        lat[ver].append({'err': abs(lcs.torqueState.error), 'sat': int(lcs.torqueState.saturated)})
    elif w == 'longitudinalPlan':
      lp = msg.longitudinalPlan
      srcdist[ver][str(lp.longitudinalPlanSource).split('.')[-1]] += 1
      if lp.fcw:
        events['fcw'].append((ver, rk, seg.split('--')[2], round(t,1), round(st['v']*3.6,1), st['leadD']))
      if st['act'] and st['long'] and not st['gas']:
        if st['v'] < 0.5 and st['v'] > 0.02:
          if st['stopWin'] is None:
            st['stopWin'] = {'t': t, 'maxDec': 0.0, 'a': []}
        elif st['stopWin'] is not None and st['v'] > 1.0:
          st['stopWin'] = None
        if st['stopWin'] is not None and st['v'] > 0.02:
          st['stopWin']['maxDec'] = min(st['stopWin']['maxDec'], st['a'])
          st['stopWin']['a'].append(st['a'])
        if st['stopWin'] is not None and st['v'] <= 0.02:
          a = st['stopWin']['a']
          endj = (a[-1] - a[max(0, len(a)-6)]) / max(1e-3, 6*0.05) if len(a) > 6 else 0.0
          events['stops'].append((ver, rk, seg.split('--')[2], round(st['stopWin']['t'],1),
                                  round(st['stopWin']['maxDec'],2), round(endj,2),
                                  st['leadD'] if st['lead'] else None,
                                  st['lblink'] or st['rblink']))
          st['stopWin'] = None
    elif w == 'radarState':
      rd = msg.radarState
      st['lead'] = int(rd.leadOne.present)
      if rd.leadOne.present:
        st['leadD'] = rd.leadOne.dRel
        radar[ver]['present'] += 1
        radar[ver]['radar_matched'] += int(rd.leadOne.radar)
        if st['leadPrev'] and st['leadD'] is not None:
          if abs(rd.leadOne.dRel - st['leadD_prev']) > 5:
            events['radar_jump'].append((ver, rk, seg.split('--')[2], round(t,1),
                                         round(st['leadD_prev'],1), round(rd.leadOne.dRel,1)))
        if not st['leadPrev'] and st['leadPrevT'] is not None and t - st['leadPrevT'] < 1.5:
          radar[ver]['flap'] += 1
        st['leadD_prev'] = rd.leadOne.dRel
      else:
        if st['leadPrev']:
          st['leadPrevT'] = t
        st['leadD'] = None
      radar[ver]['frames'] += 1
      st['leadPrev'] = rd.leadOne.present


def pct(vals, p):
  if not vals:
    return 0.0
  vals = sorted(vals)
  return vals[min(len(vals)-1, int(p/100*len(vals)))]


VERS = ['v0','v1','v2','v3','v4a','v4b','v5']
print('=== A 横向 (active, v>5) ===')
print('ver   n_tq  |tq|p95  chatter_p95(tq/s)  zc%   latErrMean  satCnt')
for ver in VERS:
  rows = lat[ver]
  tq_rows = [r for r in rows if 'd' in r]
  if not tq_rows:
    continue
  rates = [abs(r['d'])/r['dt'] for r in tq_rows]
  zc = sum(1 for i in range(1, len(tq_rows)) if tq_rows[i]['d']*tq_rows[i-1]['d'] < 0) / max(1, len(tq_rows))
  errs = [r['err'] for r in rows if 'err' in r]
  sat = sum(r['sat'] for r in rows if 'sat' in r)
  print(f"{ver} {len(tq_rows):6d} {pct([abs(r['tq']) for r in tq_rows],95):7.1f} {pct(rates,95):9.0f} {zc*100:5.1f}%  {sum(errs)/len(errs):9.3f}  {sat}")

print('=== B 纵向 (active+long) ===')
print('ver   n    jerk_p50 jerk_p95  |j|>2cnt  steadyCruiseNoLead: aMean aStd')
for ver in VERS:
  rows = lon[ver]
  if not rows:
    continue
  j = [abs(r['j']) for r in rows]
  steady = [r for r in rows if r['lead'] == 0 and abs(r['v'] - r['cruise']) < 1.0]
  am = sum(r['a'] for r in steady)/len(steady) if steady else 0
  ast = (sum((r['a']-am)**2 for r in steady)/len(steady))**0.5 if steady else 0
  print(f"{ver} {len(rows):6d} {pct(j,50):7.2f} {pct(j,95):7.2f} {sum(1 for x in j if x>2):6d}   {am:.3f} {ast:.3f} (n={len(steady)})")

print('=== B2 OP 停车质量 (maxDec=最深减速度, endJerk=末段jerk, d=停车gap) ===')
for s in events['stops']:
  print('stop', s)

print('=== C1 disengage 原因 ===')
dis = collections.Counter((v, c, bl) for v, r, s, t, c, bl in events['disengage'])
for k, n in sorted(dis.items()):
  print(k, n)

print('=== C2 转向灯事件 (L/R) 与大转向角段 ===')
blink = collections.Counter((v, s) for v, r, s, t, s2, _ in events['blinker'])
for k, n in sorted(blink.items()):
  print(k, n)
print('大转向角(|ang|>25, latActive) 每版本帧数 与 latAccel 代理')
for ver in VERS:
  rows = curve[ver]
  if not rows:
    continue
  la = [abs(r['ang']) / 15.9 * (r['v']**2) / 100 for r in rows]  # 粗略代理, 仅横向对比
  print(ver, len(rows), 'vMean=%.1f' % (sum(r['v'] for r in rows)/len(rows)*3.6),
        'aMin=%.2f' % min(r['a'] for r in rows))

print('=== C3 fcw ===')
for f in events['fcw']:
  print('fcw', f)

print('=== D 雷达 ===')
print('ver  frames  present%  radarMatch%  flap  jumps')
for ver in VERS:
  r = radar[ver]
  fr = r['frames'] or 1
  print(f"{ver} {r['frames']:6d} {r['present']/fr*100:7.1f}% {r['radar_matched']/max(1,r['present'])*100:8.1f}% {r['flap']:5d} {sum(1 for e in events['radar_jump'] if e[0]==ver):5d}")
print('radar_jump 样本:', events['radar_jump'][:12])

print('=== src 分布 (longitudinalPlanSource) ===')
for ver in VERS:
  tot = sum(srcdist[ver].values()) or 1
  print(ver, {k: f"{n/tot*100:.0f}%" for k, n in srcdist[ver].most_common(6)})
