"""
mate 事件源：订阅 cereal 总线，推导边沿事件与周期状态帧并交给广播器（server.py）。

  events  onroadEvents 集合变化   {"added", "removed", "active"}
  opstate selfdriveState 状态机跳转 {"state", "enabled", "active", "engageable"}
  button  方向盘按键边沿           {"button", "pressed"}
  sound   播报声音变化             {"sound", "file", "loop", "alertText1", "alertText2"}
  frame   2Hz 周期状态帧           {"car"?, "radar"?, "carrot"?, "road"?}：驾驶屏连续值，段与快照同源；
          窗口内 carState/radarState/carrotMan/modelV2 均无更新（offroad）则不推；
          carrot 段为协议 v4 新增（carrotMan 遥测）；
          road 段为协议 v6.3 新增（modelV2 道路几何栅格采样，供 carrotmate SR）

v3 起不再有 navi kind：其输入 carrotNavi 即 carrotmate（客户端）经 7706/7714 上行
推送的导航数据，回推属回声——服务定位原则：mate 只推 op 独有数据，客户端自产的
数据不回推。

除边沿事件与 frame 外，poller 还维护一份最新状态快照，供 server.py 的 GET /state 与
WS snapshot 请求做客户端初始化，避免客户端为了拿“当前值”而重引入周期推流：

  car/radar 每帧刷新（与 frame 的同名段共用同一构建函数）
  events/opstate/sound  随边沿更新
  meta      每轮心跳（frame 计数 + onroad 标志）——快照整体变旧 = poller 挂了
  services  每轮 SubMaster 健康度——topic seen=false = 数据源进程没跑（offroad 常态）
  panda     随 pandaStates 更新——pandad always_run，offroad 下唯一的活数据源

协议 v5 起 /state 与 WS snapshot 扩展 20 个纯快照段（只进快照，不广播、不补发，
机制与 meta/services/panda 相同，段未收到过数据不出现）：

  device←deviceState            peripheral←peripheralState     manager←managerState
  proc←procLog                  backup←backupManagerSP         temp←temperatureSensor
  carParams←carParams+SP        controls←controlsState         carSP←carStateSP
  control←carControl+carControlSP   plan←longitudinalPlan+SP+lateralManeuverPlan
  loc←liveLocationKalman        gps←gpsLocationExternal        map←liveMapDataSP
  model←modelV2+modelDataV2SP   dmodel←drivingModelData        odom←cameraOdometry
  calib←extrinsicsCalibration   params←lateralTorqueParameters+lateralDelay+vehicleParameters
  naviGps←carrotNavi(vehicle，v6.4)

均遵守服务定位原则：数据源全部是 op 内部推导/聚合结果，局域网客户端无法自产；
naviGps 是有意例外——复述 carrotmate 上行的 carrotNavi.vehicle 手机定位，供与
gps 段（板载 GNSS）对照排障，只读展示，不回灌任何控车链路。

参考实现是 cp_byd local_collector/collector.py；其 10Hz 周期帧不移植（frame 为
2Hz 状态语义），admin API 也不在 mate 范围内。
"""
import time
from functools import cache
from math import atan2

import openpilot.cereal.messaging as messaging
from openpilot.cereal import car, custom, log
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.car.openpilot_toggle import CruiseMainOpenpilotToggle
from openpilot.selfdrive.ui.soundd import (
  AudibleAlert,
  check_selfdrive_timeout_alert,
  sound_list,
)

ButtonType = car.CarState.ButtonEvent.Type

SERVICES = [
  # 事件与状态推导骨干（v1 起即为 frame/边沿事件数据源）
  "carState", "selfdriveState", "selfdriveStateSP", "onroadEvents", "carrotMan", "radarState", "pandaStates",
  # v5 快照段：设备/系统状态
  "deviceState", "peripheralState", "managerState", "procLog", "temperatureSensor", "backupManagerSP",
  # v5 快照段：车辆/控制
  "carParams", "carParamsSP", "controlsState", "carStateSP", "carControl", "carControlSP",
  "longitudinalPlan", "longitudinalPlanSP", "lateralManeuverPlan",
  # v5 快照段：定位/地图（carrotNavi v6.4：naviGps 段数据源）
  "liveLocationKalman", "gpsLocationExternal", "liveMapDataSP", "carrotNavi",
  # v5 快照段：模型/感知
  "modelV2", "modelDataV2SP", "drivingModelData", "cameraOdometry",
  # v5 快照段：标定/参数
  "extrinsicsCalibration", "lateralTorqueParameters", "lateralDelay", "vehicleParameters",
]

EVENT_FLAGS = ("enable", "noEntry", "warning", "userDisable", "softDisable",
               "immediateDisable", "preEnable", "permanent",
               "overrideLateral", "overrideLongitudinal")

NONE_ALERT = int(AudibleAlert.none)
MADS_PAUSED_STATE = custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState.paused
MS_TO_KPH = 3.6

# frame 周期状态帧：驾驶屏连续值刷新率；窗口内无新数据即整帧跳过（offroad 自然停推）
FRAME_HZ = 2
FRAME_PERIOD_S = 1.0 / FRAME_HZ

# 处理节拍（mate-poller-efficiency D1）：100Hz 多 topic 交错到达会把 poll 唤醒放大到 ~400Hz，
# 循环统一合并成 10Hz 全 pass；conflate 保证节读到的是各 topic 最新值。
# 10Hz 而非 20Hz：设备实测 pass 快路（含 drain）~10ms/s 固定开销，减半节拍再省 ~1.5%；
# 边沿延迟上界 100ms 对辅助消费（sound 播报/opstate 显示）无感，button 另有捷径兜底。
# 常量不开放 param：辅助服务的节拍不是用户可调面，调整走代码+OTA。
TICK_PERIOD_S = 0.1
IDLE_HOLD_S = 30.0   # 最后一个客户端断开后保持活跃的迟滞（吸收断连重连抖动）
IDLE_POLL_S = 0.5    # 空闲睡眠的唤醒复查周期
META_PERIOD_S = 1.0  # meta/services 心跳段刷新周期（/health 判据 POLLER_STALE_S=2s 兼容）

# 分层 drain（设备实测 33 socket × 10Hz 全量 drain = 3% 核，是节拍化后最大单项）：
# 快路 topic（边沿/声音依赖）每 tick 排；慢 topic（仅供快照/frame 段）只在 2Hz 帧点排。
# conflate 下未读消息不会积压（队列层只留最新），2Hz 排空即可。
FAST_DRAIN = ("selfdriveState", "carrotMan", "onroadEvents")  # onroadEvents 1Hz，空排成本可忽略，换告警事件 ≤100ms
SLOW_DRAIN = tuple(s for s in SERVICES if s not in FAST_DRAIN and s != "carState")


@cache
def _enum_map(enum_type) -> dict[int, str]:
  return {v: k for k, v in enum_type.schema.enumerants.items()}


def enum_name(enum_type, value) -> str:
  try:
    return _enum_map(enum_type).get(int(value), "unknown")
  except Exception:
    return "unknown"


# ---------------- 纯函数：事件推导 ----------------

def event_to_dict(e) -> dict:
  out = {"name": enum_name(log.OnroadEvent.EventName, e.name.raw)}
  for f in EVENT_FLAGS:
    out[f] = bool(getattr(e, f))
  return out


def diff_events(prev: dict[str, dict], current: list[dict]) -> tuple[dict[str, dict], dict | None]:
  """返回 (新状态, payload)；集合无变化时 payload 为 None（去抖，不每帧推）。"""
  cur_map = {e["name"]: e for e in current}
  added = sorted(cur_map.keys() - prev.keys())
  removed = sorted(prev.keys() - cur_map.keys())
  if not added and not removed:
    return prev, None
  return cur_map, {"added": added, "removed": removed, "active": list(cur_map.values())}


def opstate_payload(ss) -> dict:
  return {
    "state": enum_name(log.SelfdriveState.OpenpilotState, ss.state.raw),
    "enabled": ss.enabled,
    "active": ss.active,
    "engageable": ss.engageable,
  }


def button_payloads(cs) -> list[dict]:
  # CarState.buttonEvents 本身就是变化沿列表（按下/松开各一条），只在 updated 帧消费
  return [{"button": enum_name(ButtonType, b.type.raw), "pressed": b.pressed}
          for b in cs.buttonEvents]


def lat_enabled(sm) -> bool:
  """本仓 CarState 无 latEnabled（carrot 扩展字段）：按本仓 MADS 语义推导——
  MADS 可用时 lat = enabled 且非 paused；否则回落 selfdriveState.active。"""
  try:
    mads = sm["selfdriveStateSP"].mads
    if mads.available:
      return bool(mads.enabled and mads.state != MADS_PAUSED_STATE)
  except Exception:
    pass
  return bool(sm["selfdriveState"].active)


def car_snapshot(cs, sm) -> dict:
  """GET /state 的 car 段：当前车辆状态快照（非周期推流），字段对照本仓 car.capnp。
  与 frame 的 car 段同源同函数（一个拉一个推）。
  本仓 CarState 无 speedLimit/engineRpm/carrotCruise/gas/brake 字段：speedLimit
  类键恒 0（BYD 本就不填，限速显示走 frame.carrot 段），gas/brake 浮点恒 0（本仓
  只有 gasPressed/brakePressed 布尔），键位保留以稳定客户端帧结构。"""
  cruise = cs.cruiseState
  return {
    "vEgo": round(cs.vEgo, 3),
    "vEgoKph": round(cs.vEgo * MS_TO_KPH, 1),
    "vEgoCluster": round(cs.vEgoCluster, 3),
    "aEgo": round(cs.aEgo, 3),
    "standstill": cs.standstill,
    "gearShifter": enum_name(car.CarState.GearShifter, cs.gearShifter.raw),
    "gas": 0.0,
    "gasPressed": cs.gasPressed,
    "brake": 0.0,
    "brakePressed": cs.brakePressed,
    "steeringAngleDeg": round(cs.steeringAngleDeg, 2),
    "steeringPressed": cs.steeringPressed,
    "cruiseState": {
      "enabled": cruise.enabled,
      "available": cruise.available,
      "speed": round(cruise.speed, 3),
      "speedKph": round(cruise.speed * MS_TO_KPH, 1),
      "speedCluster": round(cruise.speedCluster, 3),
      "standstill": cruise.standstill,
      "nonAdaptive": cruise.nonAdaptive,
    },
    "vCruise": round(cs.vCruise, 3),
    # vCruise 本身即 kph（card.py 取自 VCruiseHelper 的 v_cruise_kph，V_CRUISE_* 均为
    # kph、未设定=255），不是 m/s——勿乘 MS_TO_KPH（真车实测 30kph 曾被放大成 108）。
    "vCruiseKph": round(cs.vCruise, 1),
    "leftBlinker": cs.leftBlinker,
    "rightBlinker": cs.rightBlinker,
    "leftBlindspot": cs.leftBlindspot,
    "rightBlindspot": cs.rightBlindspot,
    "doorOpen": cs.doorOpen,
    "seatbeltUnlatched": cs.seatbeltUnlatched,
    "parkingBrake": cs.parkingBrake,
    "brakeHoldActive": cs.brakeHoldActive,
    "latEnabled": lat_enabled(sm),
    "speedLimit": 0.0,
    "speedLimitKph": 0.0,
    "engineRpm": 0.0,
    "accFaulted": cs.accFaulted,
    "espDisabled": cs.espDisabled,
    "canValid": cs.canValid,
    "canTimeout": cs.canTimeout,
    "carrotCruise": False,
    "fuelGauge": round(cs.fuelGauge, 3),
    "charging": cs.charging,
  }


def _empty_lead() -> dict:
  """本仓 radarState 只有 leadOne/leadTwo（无 carrot 的 leadLeft/leadRight 扩展）：
  侧向键恒为空 lead，键位保留以稳定客户端帧结构。"""
  return {"status": False, "dRel": 0.0, "yRel": 0.0, "vRel": 0.0, "aRel": 0.0,
          "vLead": 0.0, "dPath": 0.0, "fcw": False, "trackId": -1}


def radar_snapshot(rs) -> dict:
  """radarState → radar 快照段 / frame radar 段（JSON-able）。字段名与 carrotmate
  Lead 模型一致（其 trackId 对应 cereal radarTrackId）；radarErrors 为非空错误名列表
  （Car.RadarData.Error 是四个 Bool 的 struct）。
  本仓 LeadData 无 dPath 字段，恒 0。"""
  def lead(l) -> dict:
    return {
      # 本仓 LeadData 的目标在位标志叫 present（carrot/旧版叫 status）
      "status": bool(l.present),
      "dRel": round(l.dRel, 2),
      "yRel": round(l.yRel, 2),
      "vRel": round(l.vRel, 2),
      "aRel": 0.0,  # 本仓无 aRel
      "vLead": round(l.vLead, 2),
      "dPath": 0.0,  # 本仓无 dPath
      "fcw": False,  # 本仓无 fcw
      "trackId": int(l.radarTrackId),
    }

  err = rs.radarErrors
  return {
    "leadOne": lead(rs.leadOne),
    "leadTwo": lead(rs.leadTwo),
    "leadLeft": _empty_lead(),
    "leadRight": _empty_lead(),
    "leadsCenterCount": 0,
    "radarErrors": [name for name, on in (
      ("canError", err.canError), ("radarFault", err.radarFault),
      ("wrongConfig", err.wrongConfig),
      ("radarUnavailableTemporary", err.radarUnavailableTemporary)) if on],
  }


# ---------------- frame：周期状态帧 ----------------

# ---------------- frame road 段（协议 v6.3 新增，carrotmate SR 数据面） ----------------
#
# modelV2 道路几何与时序目标在固定距离栅格上采样后下发（frame 推 + snapshot 拉，
# 同源同函数）。契约与推导依据见 road-segment-plan-2026-11-28.md rev2：
# - laneLines/roadEdges 的 x 是模型自带的恒定空间栅格（0→192m，fill_model_msg.py），
#   采样区间插值读消息 x，无需 import modeld；栅格最大 160 恒不越界（无尾部钳位/null 分支）；
# - 源 device frame y 右正（ldw.py:31-32、radard.py:164 yRel=-y[0] 互证），
#   输出统一取负转左正（与 radar 段 yRel 同约定）；z（heights）原样透传（待真车确认语义）；
# - 帧门 sm.valid["modelV2"]（事件层 valid，预热/遮挡期模型输出全零「笔直车道」；
#   ModelDataV2 结构体无 valid 字段）；线门 laneLineProbs<0.5 null 化
#   + 连续 2 帧滞回恢复；全 null → 整段不发（客户端隐藏淡出，禁止假想补画）。

ROAD_DISTS = (5, 15, 30, 50, 80, 120, 160)  # 米；定死即契约，改栅格=改版本注记
ROAD_LINE_COUNT = 4
ROAD_PROB_MIN = 0.5             # 逐线 null 化阈值（前端 LINE_PROB_MIN=0.35 仍可作兜底）
ROAD_PROB_RECOVER = 2           # 恢复滞回帧数（跌落即时，防透视近端线闪烁）
ROAD_LEAD_PROB_MIN = 0.3
ROAD_LEAD_D_MIN = 2.0
ROAD_LEAD_D_MAX = 150.0
ROAD_LEAD_MAX = 3


class RoadLineGate:
  """逐线 probs 滞回（纯状态对象）：低于阈值当帧 null，恢复需连续 ROAD_PROB_RECOVER
  帧过阈。初始放行——首个有效帧不受滞回延迟（对齐规格「完整有效帧」场景）。"""

  def __init__(self, size: int = ROAD_LINE_COUNT):
    self.size = size
    self.ok = [True] * size
    self.streak = [0] * size

  def update(self, probs: list[float]) -> list[bool]:
    for i in range(self.size):
      p = probs[i] if i < len(probs) else 0.0
      if p < ROAD_PROB_MIN:
        self.ok[i] = False
        self.streak[i] = 0
      elif not self.ok[i]:
        self.streak[i] += 1
        if self.streak[i] >= ROAD_PROB_RECOVER:
          self.ok[i] = True
    return self.ok


def _roundz(v: float, nd: int) -> float:
  """round + 负零归一（-0.0 + 0.0 → +0.0）：直行 lead 的 y/heading 恰为 0 时
  IEEE 产生 -0.0，Python 相等性无害但部分语言格式化出「-0.0」负号显示。"""
  r = round(float(v), nd)
  return r + 0.0 if r == 0 else r


def _interp_at_dists(xs, ys, dists: tuple = ROAD_DISTS) -> list | None:
  """(xs, ys) 序列线性插值到 dists 栅格，两位小数。序列 <2 点返回 None；
  栅格点落在序列范围外输出 None（本仓 x 栅格保证不发生，仅防御）。"""
  n = min(len(xs), len(ys))
  if n < 2:
    return None
  out = []
  for d in dists:
    val = None
    for i in range(n - 1):
      x0, x1 = float(xs[i]), float(xs[i + 1])
      if x0 <= d <= x1:
        span = x1 - x0
        t = 0.0 if span < 1e-6 else (d - x0) / span
        val = float(ys[i]) + t * (float(ys[i + 1]) - float(ys[i]))
        break
    out.append(_roundz(val, 2) if val is not None else None)
  return out


def _lane_centers(lines: list) -> list:
  """自车道中心线逐栅格点：夹住 lateral 0 的最近左右线对（|y|>0.2）取中点，
  左正域下即 min(左) 与 max(右) 之中。不可构造点 None（禁止 webui 的 0.0 填充
  ——0 会被当成「自车正处道路中心」的假信息）。"""
  out = []
  for k in range(len(ROAD_DISTS)):
    left = [l[k] for l in lines if l is not None and l[k] is not None and l[k] > 0.2]
    right = [l[k] for l in lines if l is not None and l[k] is not None and l[k] < -0.2]
    out.append(_roundz((min(left) + max(right)) / 2.0, 2) if left and right else None)
  return out


def _road_leads(leads) -> list[dict]:
  """leadsV3 → road.leads：标量 prob 过滤、d 显式升序（恒 3 槽且槽序≠距离序）、
  ≤3 个；y 取负转左正，v 为绝对速度模不翻转；heading 为 2s 窗（LEAD_T_IDXS 间隔）
  相对运动方向，左正域 atan2，非车头朝向。禁止附带 webui 的 i 槽位号（其前端未消费）。"""
  out = []
  for l in leads:
    xs, ys = list(l.x), list(l.y)
    if not xs or not ys:
      continue
    prob = float(l.prob)  # 本仓为 Float32 标量（LeadDataV3），非序列
    if prob < ROAD_LEAD_PROB_MIN:
      continue
    d0 = float(xs[0])  # t=0 当前纵向距离
    if not ROAD_LEAD_D_MIN < d0 < ROAD_LEAD_D_MAX:
      continue
    heading = None
    if len(xs) >= 2 and len(ys) >= 2:
      dx = float(xs[1]) - float(xs[0])
      dy = -(float(ys[1]) - float(ys[0]))
      if abs(dx) > 1e-3 or abs(dy) > 1e-3:
        heading = _roundz(atan2(dy, dx), 3)
    out.append({
      "d": _roundz(d0, 1),
      "y": _roundz(-float(ys[0]), 2),
      "prob": _roundz(prob, 2),
      "v": _roundz(_first(l.v, 2), 2),
      "a": _roundz(_first(l.a, 2), 2),
      "xStd": _roundz(_first(l.xStd, 3), 3),
      "yStd": _roundz(_first(l.yStd, 3), 3),
      "heading": heading,
    })
  out.sort(key=lambda o: o["d"])
  return out[:ROAD_LEAD_MAX]


def road_sample(m, gate: RoadLineGate, valid: bool = True) -> dict | None:
  """modelV2 → road 段（快照段与 frame road 段同源同函数）。返回 None=整段缺席：
  帧无效或几何全 null。valid 是**事件层**旗标（SubMaster.sm.valid["modelV2"]，
  cereal/messaging/__init__.py:261 自 msg.valid 记录）——ModelDataV2 结构体无
  valid 字段，勿从 m 上读。栅格自描述（dists 随段），客户端可缓存硬编码。"""
  if not valid:
    return None
  probs = [round(float(p), 2) for p in m.laneLineProbs][:ROAD_LINE_COUNT]
  ok = gate.update(probs)
  lines: list = []
  heights: list = []
  for i, line in enumerate(m.laneLines):
    if i >= len(ok) or not ok[i]:
      lines.append(None)
      heights.append(None)
      continue
    lines.append(_interp_at_dists(line.x, [-float(v) for v in line.y]))
    heights.append(_interp_at_dists(line.x, [float(v) for v in line.z]))
  edges = [_interp_at_dists(edge.x, [-float(v) for v in edge.y]) for edge in m.roadEdges]
  if all(l is None for l in lines) and all(e is None for e in edges):
    return None
  return {
    "dists": list(ROAD_DISTS),
    "lines": lines,
    "edges": edges,
    "heights": heights,
    "probs": probs,
    "laneCenters": _lane_centers(lines),
    "pathStd": _interp_at_dists(m.position.x, [float(v) for v in m.position.yStd]),
    "leads": _road_leads(m.leadsV3),
    "frameId": int(m.frameId),
  }


def carrot_snapshot(cm) -> dict:
  """carrotMan → frame carrot 段（协议 v4 新增，JSON-able）。字段名与 cereal
  carrotMan 一致，源数据即 carrot_man 20Hz 聚合输出。"""
  return {
    "nRoadLimitSpeed": int(cm.nRoadLimitSpeed),
    "xSpdLimit": int(cm.xSpdLimit),
    "xSpdDist": int(cm.xSpdDist),
    "xSpdCountDown": int(cm.xSpdCountDown),
    "xDistToTurn": int(cm.xDistToTurn),
    "xTurnCountDown": int(cm.xTurnCountDown),
    "desiredSpeed": int(cm.desiredSpeed),
    "desiredSource": str(cm.desiredSource or ""),
    "szPosRoadName": str(cm.szPosRoadName or ""),
    "leftSec": int(cm.leftSec),
    "trafficState": int(cm.trafficState),
  }


# ---------------- 快照段（协议 v5 新增）：纯快照，不广播、不补发 ----------------
#
# 与 meta/services/panda 同机制：set_state 只进 /state 与 WS snapshot。数据源均为
# op 内部推导/聚合结果（局域网客户端无法自产），段未收到过数据则不出现。
# 全部构建函数为纯函数：对全默认（从未 set）消息可读、不抛，键位稳定帧结构。


def _round_list(values, nd: int = 3) -> list[float]:
  return [round(float(v), nd) for v in values]


def _first(values, nd: int = 3) -> float:
  vals = list(values)
  return round(float(vals[0]), nd) if vals else 0.0


def _measurement(m, nd: int = 3) -> dict:
  """LiveLocationKalman.Measurement → {value, std, valid}。"""
  return {"value": _round_list(m.value, nd), "std": _round_list(m.std, nd), "valid": bool(m.valid)}


def device_snapshot(ds) -> dict:
  """deviceState → device 段（2Hz）：网络/存储/内存/温度/热状态/风扇。
  板温明细走 thermalZones + 各 TempC 字段（temperatureSensor 服务的 temp 段见
  temp_snapshot，二者互补）。"""
  return {
    "networkType": enum_name(log.DeviceState.NetworkType, ds.networkType.raw),
    "networkStrength": enum_name(log.DeviceState.NetworkStrength, ds.networkStrength.raw),
    "networkMetered": ds.networkMetered,
    "started": ds.started,
    "freeSpacePercent": round(float(ds.freeSpacePercent), 1),
    "memoryUsagePercent": int(ds.memoryUsagePercent),
    "gpuUsagePercent": int(ds.gpuUsagePercent),
    "cpuUsagePercent": _round_list(ds.cpuUsagePercent, 1),
    "powerDrawW": round(float(ds.powerDrawW), 2),
    "somPowerDrawW": round(float(ds.somPowerDrawW), 2),
    "cpuTempC": _round_list(ds.cpuTempC, 1),
    "gpuTempC": _round_list(ds.gpuTempC, 1),
    "memoryTempC": round(float(ds.memoryTempC), 1),
    "maxTempC": round(float(ds.maxTempC), 1),
    "thermalZones": [{"name": z.name, "tempC": round(float(z.temp), 1)} for z in ds.thermalZones],
    "thermalStatus": enum_name(log.DeviceState.ThermalStatus, ds.thermalStatus.raw),
    "fanSpeedPercentDesired": int(ds.fanSpeedPercentDesired),
  }


def peripheral_snapshot(ps) -> dict:
  """peripheralState → peripheral 段（2Hz）：panda 外设/电压电流/风扇转速。"""
  return {
    "pandaType": enum_name(log.PandaState.PandaType, ps.pandaType.raw),
    "voltage": int(ps.voltage),
    "current": int(ps.current),
    "fanSpeedRpm": int(ps.fanSpeedRpm),
  }


def manager_snapshot(ms) -> dict:
  """managerState → manager 段（2Hz）：各进程存活状态（running/shouldBeRunning/exitCode）。"""
  return {
    "processes": [
      {"name": p.name, "pid": int(p.pid), "running": p.running,
       "shouldBeRunning": p.shouldBeRunning, "exitCode": int(p.exitCode)}
      for p in ms.processes
    ],
  }


def proc_snapshot(pl) -> dict:
  """procLog → proc 段（0.5Hz）：内存总量与逐进程 CPU/内存（运维看板用，
  仅快照、不进推流，体积约 5-10KB）。cpuUser/cpuSystem 为进程累计占用百分比，
  rss/pss 单位 MB。"""
  mem = pl.mem
  return {
    "mem": {
      "totalMb": round(mem.total / 1048576, 1),
      "freeMb": round(mem.free / 1048576, 1),
      "availableMb": round(mem.available / 1048576, 1),
    },
    "procs": [
      {"name": p.name, "pid": int(p.pid),
       "cpuUser": round(float(p.cpuUser), 2), "cpuSystem": round(float(p.cpuSystem), 2),
       "threads": int(p.numThreads),
       "rssMb": round(p.memRss / 1048576, 1), "pssMb": round(p.memPss / 1048576, 1)}
      for p in pl.procs
    ],
  }


def backup_snapshot(bm) -> dict:
  """backupManagerSP → backup 段（1Hz，sunnypilot 专属）：备份/恢复状态与进度。"""
  cb = bm.currentBackup
  return {
    "backupStatus": enum_name(custom.BackupManagerSP.Status, bm.backupStatus.raw),
    "restoreStatus": enum_name(custom.BackupManagerSP.Status, bm.restoreStatus.raw),
    "backupProgress": round(float(bm.backupProgress), 3),
    "restoreProgress": round(float(bm.restoreProgress), 3),
    "lastError": str(bm.lastError or ""),
    "currentBackup": {
      "deviceId": str(cb.deviceId or ""),
      "version": int(cb.version),
      "isEncrypted": cb.isEncrypted,
      "createdAt": str(cb.createdAt or ""),
      "updatedAt": str(cb.updatedAt or ""),
    },
  }


def temp_snapshot(e) -> dict:
  """temperatureSensor → temp 段（2Hz）。SensorEventData 为匿名 union：temperature
  分支未被选中时 pycapnp 读取会抛，此处兜底为 None（客户端判读为无效）。"""
  try:
    temperature = round(float(e.temperature), 2)
  except Exception:
    temperature = None
  return {
    "timestamp": int(e.timestamp),
    "source": enum_name(log.SensorEventData.SensorSource, e.source.raw),
    "temperatureC": temperature,
  }


def car_params_snapshot(cp, cps) -> dict:
  """carParams + carParamsSP → carParams 段（0.02Hz，静态车辆身份/动力学参数）。
  SP 段合并进 "sp" 子对象（sunnypilot 专属 flags/安全参数）。"""
  return {
    "brand": str(cp.brand or ""),
    "carFingerprint": str(cp.carFingerprint or ""),
    "fuzzyFingerprint": cp.fuzzyFingerprint,
    "notCar": cp.notCar,
    "carVin": str(cp.carVin or ""),
    "passive": cp.passive,
    "dashcamOnly": cp.dashcamOnly,
    "pcmCruise": cp.pcmCruise,
    "flags": int(cp.flags),
    "minEnableSpeed": round(float(cp.minEnableSpeed), 2),
    "minSteerSpeed": round(float(cp.minSteerSpeed), 2),
    "maxLateralAccel": round(float(cp.maxLateralAccel), 2),
    "steerAtStandstill": cp.steerAtStandstill,
    "autoResumeSng": cp.autoResumeSng,
    "wheelbase": round(float(cp.wheelbase), 3),
    "centerToFront": round(float(cp.centerToFront), 3),
    "steerRatio": round(float(cp.steerRatio), 3),
    "steerLimitTimer": round(float(cp.steerLimitTimer), 2),
    "steerControlType": enum_name(car.CarParams.SteerControlType, cp.steerControlType.raw),
    "radarUnavailable": cp.radarUnavailable,
    "stopAccel": round(float(cp.stopAccel), 3),
    "steerActuatorDelay": round(float(cp.steerActuatorDelay), 3),
    "longitudinalActuatorDelay": round(float(cp.longitudinalActuatorDelay), 3),
    "openpilotLongitudinalControl": cp.openpilotLongitudinalControl,
    "transmissionType": enum_name(car.CarParams.TransmissionType, cp.transmissionType.raw),
    "radarDelay": round(float(cp.radarDelay), 3),
    "networkLocation": enum_name(car.CarParams.NetworkLocation, cp.networkLocation.raw),
    "sp": {
      "flags": int(cps.flags),
      "safetyParam": int(cps.safetyParam),
      "pcmCruiseSpeed": cps.pcmCruiseSpeed,
      "intelligentCruiseButtonManagementAvailable": cps.intelligentCruiseButtonManagementAvailable,
      "enableGasInterceptor": cps.enableGasInterceptor,
    },
  }


def controls_snapshot(cs) -> dict:
  """controlsState → controls 段（100Hz，快照取最新）：控制器输出与告警细节。
  与 selfdriveState 派生的 opstate/sound 互补：这里拿到底层 longControlState/
  curvature/forceDecel 与完整告警字段。本仓 ControlsState 的 state/alert 字段在
  deprecated group 下（carrot 树遗留布局）；vCruise 不重复暴露（car 段已有，且
  上游 m/s、kph 语义易混）。"""
  dep = cs.deprecated
  return {
    "state": enum_name(log.SelfdriveState.OpenpilotState, dep.state.raw),
    "enabled": dep.enabled,
    "active": dep.active,
    "alertText1": str(dep.alertText1 or ""),
    "alertText2": str(dep.alertText2 or ""),
    "alertType": str(dep.alertType or ""),
    "alertStatus": enum_name(log.SelfdriveState.AlertStatus, dep.alertStatus.raw),
    "alertSize": enum_name(log.SelfdriveState.AlertSize, dep.alertSize.raw),
    "alertSound": enum_name(log.SelfdriveState.AudibleAlert, dep.alertSound2.raw),
    "longControlState": enum_name(car.CarControl.Actuators.LongControlState, cs.longControlState.raw),
    "curvature": round(float(cs.curvature), 5),
    "desiredCurvature": round(float(cs.desiredCurvature), 5),
    "forceDecel": cs.forceDecel,
    "decelForTurn": dep.decelForTurn,
    "decelForModel": dep.decelForModel,
  }


def car_sp_snapshot(css) -> dict:
  """carStateSP → carSP 段（100Hz）：sunnypilot 扩展车辆状态。speedLimit 补齐
  本仓 stock carState 无此字段、car 段恒 0 的缺口（单位 m/s，原样直传）。"""
  return {"speedLimit": round(float(css.speedLimit), 2)}


def control_snapshot(cc, ccsp) -> dict:
  """carControl + carControlSP → control 段（100Hz，快照取最新）：op 实际下发的
  执行器指令（扭矩/转角/曲率/油刹）与 HUD 提示。mads 来自 carControlSP。"""
  a = cc.actuators
  hud = cc.hudControl
  cruise = cc.cruiseControl
  mads = ccsp.mads
  return {
    "enabled": cc.enabled,
    "latActive": cc.latActive,
    "longActive": cc.longActive,
    "leftBlinker": cc.leftBlinker,
    "rightBlinker": cc.rightBlinker,
    "currentCurvature": round(float(cc.currentCurvature), 5),
    "actuators": {
      "torque": round(float(a.torque), 4),
      "steeringAngleDeg": round(float(a.steeringAngleDeg), 2),
      "curvature": round(float(a.curvature), 5),
      "accel": round(float(a.accel), 3),
      "jerk": round(float(a.jerk), 3),
      "gas": round(float(a.gas), 3),
      "brake": round(float(a.brake), 3),
      "torqueOutputCan": round(float(a.torqueOutputCan), 2),
      "speed": round(float(a.speed), 2),
      "longControlState": enum_name(car.CarControl.Actuators.LongControlState, a.longControlState.raw),
    },
    "hud": {
      "setSpeed": round(float(hud.setSpeed), 2),
      "speedVisible": hud.speedVisible,
      "lanesVisible": hud.lanesVisible,
      "leadVisible": hud.leadVisible,
      "leftLaneVisible": hud.leftLaneVisible,
      "rightLaneVisible": hud.rightLaneVisible,
      "leftLaneDepart": hud.leftLaneDepart,
      "rightLaneDepart": hud.rightLaneDepart,
      "visualAlert": enum_name(car.CarControl.HUDControl.VisualAlert, hud.visualAlert.raw),
      "leadDistanceBars": int(hud.leadDistanceBars),
    },
    "cruise": {"cancel": cruise.cancel, "resume": cruise.resume, "override": cruise.override},
    "mads": {
      "enabled": mads.enabled,
      "active": mads.active,
      "available": mads.available,
      "state": enum_name(custom.ModularAssistiveDrivingSystem.ModularAssistiveDrivingSystemState, mads.state.raw),
    },
  }


def plan_snapshot(lp, lpsp, lmp) -> dict:
  """longitudinalPlan + longitudinalPlanSP + lateralManeuverPlan → plan 段（20Hz）。
  accels/speeds/jerks 为未来 2.5s 的规划序列；sp.scc 为智能巡航（弯道/地图限速），
  sp.speedLimit 为限速解析与辅助；desiredCurvature 取自 lateralManeuverPlan。"""
  scc = lpsp.smartCruiseControl
  sl = lpsp.speedLimit
  resolver = sl.resolver
  assist = sl.assist
  return {
    "hasLead": lp.hasLead,
    "fcw": lp.fcw,
    "source": enum_name(log.LongitudinalPlan.LongitudinalPlanSource, lp.longitudinalPlanSource.raw),
    "aTarget": round(float(lp.aTarget), 3),
    "shouldStop": lp.shouldStop,
    "allowThrottle": lp.allowThrottle,
    "allowBrake": lp.allowBrake,
    "accelBoost": round(float(lp.accelBoost), 3),
    "accels": _round_list(lp.accels),
    "speeds": _round_list(lp.speeds),
    "jerks": _round_list(lp.jerks),
    "processingDelay": round(float(lp.processingDelay), 3),
    "solverExecutionTime": round(float(lp.solverExecutionTime), 3),
    "desiredCurvature": round(float(lmp.desiredCurvature), 5),
    "sp": {
      "source": enum_name(custom.LongitudinalPlanSP.LongitudinalPlanSource, lpsp.longitudinalPlanSource.raw),
      "vTarget": round(float(lpsp.vTarget), 3),
      "aTarget": round(float(lpsp.aTarget), 3),
      "sccVision": {
        "state": enum_name(custom.LongitudinalPlanSP.SmartCruiseControl.VisionState, scc.vision.state.raw),
        "enabled": scc.vision.enabled,
        "active": scc.vision.active,
        "vTarget": round(float(scc.vision.vTarget), 3),
        "aTarget": round(float(scc.vision.aTarget), 3),
        "currentLateralAccel": round(float(scc.vision.currentLateralAccel), 3),
        "maxPredictedLateralAccel": round(float(scc.vision.maxPredictedLateralAccel), 3),
      },
      "sccMap": {
        "state": enum_name(custom.LongitudinalPlanSP.SmartCruiseControl.MapState, scc.map.state.raw),
        "enabled": scc.map.enabled,
        "active": scc.map.active,
        "vTarget": round(float(scc.map.vTarget), 3),
        "aTarget": round(float(scc.map.aTarget), 3),
      },
      "speedLimit": {
        "valid": resolver.speedLimitValid,
        "speed": round(float(resolver.speedLimit), 2),
        "dist": round(float(resolver.distToSpeedLimit), 1),
        "source": enum_name(custom.LongitudinalPlanSP.SpeedLimit.Source, resolver.source.raw),
        "offset": round(float(resolver.speedLimitOffset), 1),
        "final": round(float(resolver.speedLimitFinal), 2),
        "assistState": enum_name(custom.LongitudinalPlanSP.SpeedLimit.AssistState, assist.state.raw),
        "assistEnabled": assist.enabled,
        "assistActive": assist.active,
        "assistVTarget": round(float(assist.vTarget), 3),
        "assistATarget": round(float(assist.aTarget), 3),
      },
      "e2eAlerts": {"greenLight": lpsp.e2eAlerts.greenLightAlert, "leadDepart": lpsp.e2eAlerts.leadDepartAlert},
    },
  }


def loc_snapshot(llk) -> dict:
  """liveLocationKalman → loc 段（20Hz）：EKF 融合定位（车机 GNSS+IMU，质量远超
  客户端自产定位）。posGeodetic.value = [lat, lon, alt]（度/米）；bearing 由
  velNED 客户端自行推导。"""
  return {
    "status": enum_name(log.LiveLocationKalman.Status, llk.status.raw),
    "unixTimestampMillis": int(llk.unixTimestampMillis),
    "gpsWeek": int(llk.gpsWeek),
    "gpsTimeOfWeek": round(float(llk.gpsTimeOfWeek), 3),
    "inputsOK": llk.inputsOK,
    "posenetOK": llk.posenetOK,
    "gpsOK": llk.gpsOK,
    "sensorsOK": llk.sensorsOK,
    "deviceStable": llk.deviceStable,
    "excessiveResets": llk.excessiveResets,
    "timeSinceReset": round(float(llk.timeSinceReset), 3),
    "timeToFirstFix": round(float(llk.timeToFirstFix), 2),
    "posGeodetic": _measurement(llk.positionGeodetic, 7),
    "velNED": _measurement(llk.velocityNED, 3),
    "accelDevice": _measurement(llk.accelerationDevice, 3),
    "orientationNED": _measurement(llk.orientationNED, 4),
  }


def gps_snapshot(g) -> dict:
  """gpsLocationExternal → gps 段（10Hz）：原始 GNSS（与 loc 段互补，低精度兜底）。
  speed m/s、bearingDeg 度、vNED m/s。"""
  return {
    "latitude": round(float(g.latitude), 7),
    "longitude": round(float(g.longitude), 7),
    "altitude": round(float(g.altitude), 2),
    "speed": round(float(g.speed), 3),
    "bearingDeg": round(float(g.bearingDeg), 2),
    "horizontalAccuracy": round(float(g.horizontalAccuracy), 2),
    "verticalAccuracy": round(float(g.verticalAccuracy), 2),
    "bearingAccuracyDeg": round(float(g.bearingAccuracyDeg), 2),
    "speedAccuracy": round(float(g.speedAccuracy), 2),
    "unixTimestampMillis": int(g.unixTimestampMillis),
    "source": enum_name(log.GpsLocationData.SensorSource, g.source.raw),
    "vNED": _round_list(g.vNED),
    "hasFix": g.hasFix,
    "satelliteCount": int(g.satelliteCount),
  }


def navi_gps_snapshot(cn) -> dict:
  """carrotNavi.vehicle → naviGps 段（v6.4）：carrotmate 上行的手机 GNSS 定位。
  与 gps 段（板载 ublox）互补排障——克隆盒板载 GNSS 无 fix 时手机链路是否活着看这里。
  仅 vehicle.meta.present=true 才写入（见主循环门），段 ts 即最后一次有效定位的
  本机收包时刻；sequence 为手机侧递增序号，心跳续命不算新 fix（与 gps_sources
  收口语义一致）。单位：lat/lon 度，headingDeg 度，speedKph km/h。"""
  v = cn.vehicle
  return {
    "sequence": int(v.meta.sequence),
    "sourceTimestampMillis": int(v.meta.sourceTimestampMillis),
    "latitude": round(float(v.latitude), 7),
    "longitude": round(float(v.longitude), 7),
    "headingDeg": round(float(v.headingDeg), 1),
    "speedKph": round(float(v.speedKph), 1),
    "roadName": str(v.roadName or ""),
    "virtualGps": v.virtualGps,
  }


def map_snapshot(lmd) -> dict:
  """liveMapDataSP → map 段（1Hz，sunnypilot 专属）：在线地图限速/前方限速/路名。
  数据源是 op 侧 mapd 拉取的地图数据，非客户端上行，符合服务定位原则。"""
  return {
    "speedLimitValid": lmd.speedLimitValid,
    "speedLimit": round(float(lmd.speedLimit), 2),
    "speedLimitAheadValid": lmd.speedLimitAheadValid,
    "speedLimitAhead": round(float(lmd.speedLimitAhead), 2),
    "speedLimitAheadDistance": round(float(lmd.speedLimitAheadDistance), 1),
    "roadName": str(lmd.roadName or ""),
  }


def _lead_summary(l) -> dict:
  """LeadDataV3 取 t=0 首采样摘要（完整逐点序列体积大，不进快照）。"""
  return {
    "prob": round(float(l.prob), 3),
    "probTime": round(float(l.probTime), 2),
    "t": _first(l.t, 2),
    "x": _first(l.x, 2),
    "y": _first(l.y, 2),
    "v": _first(l.v, 2),
    "a": _first(l.a, 2),
  }


def model_snapshot(m, msp) -> dict:
  """modelV2 + modelDataV2SP → model 段（20Hz）：模型元信息与决策摘要。
  laneLines/leads 逐点序列不进快照（体积大且 frame.radar 已覆盖前车），
  leads 只留 t=0 首采样；SP 段合并进 "sp" 子对象。"""
  return {
    "frameId": int(m.frameId),
    "frameDropPerc": round(float(m.frameDropPerc), 1),
    "modelExecutionTime": round(float(m.modelExecutionTime), 3),
    "big": m.big,
    "confidence": enum_name(log.ModelDataV2.ConfidenceClass, m.confidence.raw),
    "engagedProb": round(float(m.meta.engagedProb), 3),
    "hardBrakePredicted": m.meta.hardBrakePredicted,
    "laneChangeState": enum_name(log.LaneChangeState, m.meta.laneChangeState.raw),
    "laneChangeDirection": enum_name(log.LaneChangeDirection, m.meta.laneChangeDirection.raw),
    "action": {
      "desiredCurvature": round(float(m.action.desiredCurvature), 5),
      "desiredAcceleration": round(float(m.action.desiredAcceleration), 3),
      "shouldStop": m.action.shouldStop,
    },
    "laneLineProbs": _round_list(m.laneLineProbs),
    "laneLineStds": _round_list(m.laneLineStds),
    "leads": [_lead_summary(l) for l in m.leadsV3],
    "sp": {
      "laneTurnDirection": enum_name(custom.ModelDataV2SP.TurnDirection, msp.laneTurnDirection.raw),
      "leftLaneChangeEdgeBlock": msp.leftLaneChangeEdgeBlock,
      "rightLaneChangeEdgeBlock": msp.rightLaneChangeEdgeBlock,
      "modelCurvature": round(float(msp.modelCurvature), 5),
      "blendfulCurvature": round(float(msp.blendfulCurvature), 5),
      "blendfulTrust": round(float(msp.blendfulTrust), 3),
      "blendfulGoingAround": msp.blendfulGoingAround,
      "blendfulLeftProb": round(float(msp.blendfulLeftProb), 3),
      "blendfulRightProb": round(float(msp.blendfulRightProb), 3),
      "blendfulLaneWidth": round(float(msp.blendfulLaneWidth), 3),
    },
  }


def dmodel_snapshot(dm) -> dict:
  """drivingModelData → dmodel 段（20Hz）：UI 侧驾驶模型数据。path 为多项式系数
  （非逐点序列，体积小），laneLineMeta 拿左右车道线 y 与置信度。"""
  return {
    "frameId": int(dm.frameId),
    "frameDropPerc": round(float(dm.frameDropPerc), 1),
    "modelExecutionTime": round(float(dm.modelExecutionTime), 3),
    "big": dm.big,
    "action": {
      "desiredCurvature": round(float(dm.action.desiredCurvature), 5),
      "desiredAcceleration": round(float(dm.action.desiredAcceleration), 3),
      "shouldStop": dm.action.shouldStop,
    },
    "laneLineMeta": {
      "leftY": round(float(dm.laneLineMeta.leftY), 2),
      "rightY": round(float(dm.laneLineMeta.rightY), 2),
      "leftProb": round(float(dm.laneLineMeta.leftProb), 3),
      "rightProb": round(float(dm.laneLineMeta.rightProb), 3),
    },
    "laneChangeState": enum_name(log.LaneChangeState, dm.meta.laneChangeState.raw),
    "laneChangeDirection": enum_name(log.LaneChangeDirection, dm.meta.laneChangeDirection.raw),
    "path": {
      "x": _round_list(dm.path.xCoefficients, 4),
      "y": _round_list(dm.path.yCoefficients, 4),
      "z": _round_list(dm.path.zCoefficients, 4),
    },
  }


def odom_snapshot(co) -> dict:
  """cameraOdometry → odom 段（20Hz）：视觉里程计（设备系速度/角速度 + 标准差）。"""
  return {
    "frameId": int(co.frameId),
    "trans": _round_list(co.trans),
    "rot": _round_list(co.rot),
    "transStd": _round_list(co.transStd),
    "rotStd": _round_list(co.rotStd),
    "wideFromDeviceEuler": _round_list(co.wideFromDeviceEuler),
    "wideFromDeviceEulerStd": _round_list(co.wideFromDeviceEulerStd),
  }


def calib_snapshot(ec) -> dict:
  """extrinsicsCalibration → calib 段（4Hz）：相机标定状态与外参。rpyCalib 为
  设备系标定欧拉角（roll/pitch/yaw），extrinsicMatrix 为 3x3 行优先矩阵。"""
  return {
    "status": enum_name(log.ExtrinsicsCalibration.Status, ec.calStatus.raw),
    "calPerc": int(ec.calPerc),
    "calCycle": int(ec.calCycle),
    "validBlocks": int(ec.validBlocks),
    "rpyCalib": _round_list(ec.rpyCalib, 4),
    "rpyCalibSpread": _round_list(ec.rpyCalibSpread, 4),
    "height": _round_list(ec.height, 3),
    "wideFromDeviceEuler": _round_list(ec.wideFromDeviceEuler, 4),
    "extrinsicMatrix": _round_list(ec.extrinsicMatrix, 5),
  }


def params_snapshot(ltp, ld, vp) -> dict:
  """lateralTorqueParameters + lateralDelay + vehicleParameters → params 段
  （4-20Hz）：横向扭矩参数标定、横向控制延迟估计、在线动力学参数估计。"""
  return {
    "latTorque": {
      "valid": ltp.valid,
      "useParams": ltp.useParams,
      "calPerc": int(ltp.calPerc),
      "latAccelFactorRaw": round(float(ltp.latAccelFactorRaw), 4),
      "latAccelOffsetRaw": round(float(ltp.latAccelOffsetRaw), 4),
      "frictionCoefficientRaw": round(float(ltp.frictionCoefficientRaw), 4),
      "latAccelFactorFiltered": round(float(ltp.latAccelFactorFiltered), 4),
      "latAccelOffsetFiltered": round(float(ltp.latAccelOffsetFiltered), 4),
      "frictionCoefficientFiltered": round(float(ltp.frictionCoefficientFiltered), 4),
    },
    "lateralDelay": {
      "lateralDelay": round(float(ld.lateralDelay), 4),
      "estimate": round(float(ld.lateralDelayEstimate), 4),
      "estimateStd": round(float(ld.lateralDelayEstimateStd), 4),
      "validBlocks": int(ld.validBlocks),
      "status": enum_name(log.LateralDelay.Status, ld.status.raw),
    },
    "vehicle": {
      "valid": vp.valid,
      "steerRatio": round(float(vp.steerRatio), 3),
      "steerRatioValid": vp.steerRatioValid,
      "stiffnessFactor": round(float(vp.stiffnessFactor), 3),
      "stiffnessFactorValid": vp.stiffnessFactorValid,
      "angleOffsetDeg": round(float(vp.angleOffsetDeg), 3),
      "angleOffsetValid": vp.angleOffsetValid,
      "angleOffsetAverageDeg": round(float(vp.angleOffsetAverageDeg), 3),
      "angleOffsetAverageValid": vp.angleOffsetAverageValid,
      "roll": round(float(vp.roll), 4),
    },
  }


def frame_payload(car: dict | None, radar: dict | None, carrot: dict | None = None,
                  road: dict | None = None) -> dict | None:
  """frame 帧组装（纯函数）：仅出现有数据的段；各段全空（窗口无更新）返回 None。"""
  if car is None and radar is None and carrot is None and road is None:
    return None
  out: dict = {}
  if car is not None:
    out["car"] = car
  if radar is not None:
    out["radar"] = radar
  if carrot is not None:
    out["carrot"] = carrot
  if road is not None:
    out["road"] = road
  return out


class FrameTicker:
  """frame 周期调度（纯逻辑，时钟注入便于测试）：到点检查窗口内是否有段更新，
  有则出帧并清空窗口（next tick 重新积累），无更新返回 None——offroad 数据源
  停止后自然停推。节拍落后（轮询阻塞）时按 period 推进而非追赶积压。"""

  def __init__(self, period_s: float, now: float) -> None:
    self.period_s = period_s
    self.next_t = now + period_s
    self.car: dict | None = None
    self.radar: dict | None = None
    self.carrot: dict | None = None
    self.road: dict | None = None

  def due(self, now: float) -> bool:
    """节拍是否到点并推进（不组帧）。调用方先 due 再填充窗口段、后 payload 组帧——
    让昂贵的段重建（builder 全量 ~4ms）只发生在 2Hz 帧点，而非每处理节拍。"""
    if now < self.next_t:
      return False
    self.next_t = max(self.next_t + self.period_s, now + self.period_s)
    return True

  def payload(self) -> dict | None:
    """组帧并清空窗口（节拍推进已由 due 完成）。"""
    out = frame_payload(self.car, self.radar, self.carrot, self.road)
    self.car = self.radar = self.carrot = self.road = None
    return out

  def tick(self, now: float) -> dict | None:
    if not self.due(now):
      return None
    return self.payload()


def services_status(sm) -> dict:
  """GET /state 的 services 段：SubMaster 视角的各 topic 健康度。
  seen=启动以来是否收到过（frequency=0 的 on-demand topic 恒判 alive，
  全靠 seen 区分“没跑”与“跑了但不新鲜”）；ageS 用本进程单调钟差值，
  logMonoTime 同为 CLOCK_MONOTONIC，仅同机同次开机内可比。"""
  now_ns = time.monotonic_ns()
  out = {}
  for s in sm.services:
    seen = bool(sm.seen[s])
    out[s] = {"seen": seen,
              "alive": bool(sm.alive[s]),
              "valid": bool(sm.valid[s]),
              "ageS": round(max(0.0, (now_ns - sm.logMonoTime[s]) / 1e9), 2) if seen else None}
  return out


def panda_state_to_dict(p) -> dict:
  can_states = [{"bus": i, "busOff": c.busOff, "busOffCnt": c.busOffCnt,
                 "errorWarning": c.errorWarning, "errorPassive": c.errorPassive,
                 "canSpeed": c.canSpeed, "totalRxCnt": c.totalRxCnt, "totalTxCnt": c.totalTxCnt}
                for i, c in enumerate((p.canState0, p.canState1, p.canState2))]
  return {
    "type": enum_name(log.PandaState.PandaType, p.pandaType.raw),
    "heartbeatLost": p.heartbeatLost,
    "ignitionLine": p.ignitionLine,
    "controlsAllowed": p.controlsAllowed,
    "safetyModel": enum_name(car.CarParams.SafetyModel, p.safetyModel.raw),
    "safetyParam": p.safetyParam,
    "faultStatus": enum_name(log.PandaState.FaultStatus, p.faultStatus.raw),
    "faults": [enum_name(log.PandaState.FaultType, f.raw) for f in p.faults],
    "harnessStatus": enum_name(log.PandaState.HarnessStatus, p.harnessStatus.raw),
    "uptime": p.uptime,
    "canStates": can_states,
  }


def panda_payload(panda_states) -> dict:
  """GET /state 的 panda 段：台架/车上 panda 是否在线、CAN 收发是否活着，
  offroad 也持续更新（pandad always_run）。"""
  return {"count": len(panda_states), "pandas": [panda_state_to_dict(p) for p in panda_states]}


def sound_payload(alert: int, ss) -> dict:
  entry = sound_list.get(alert)
  return {
    "sound": enum_name(AudibleAlert, alert),
    "file": entry[0] if entry else None,
    "loop": entry[1] is None if entry else False,
    "alertText1": ss.alertText1,
    "alertText2": ss.alertText2,
  }


class SoundTracker:
  """复刻 soundd 的 alert 推导链（soundd.py update_alert / get_audible_alert），
  加上 carrot leftSec 倒计时告警（carrot soundd update_carrot_alert），但没有音频
  时钟：转入 none 立即上报，不等有限长音效播完，客户端只会提前停止播放。

  本仓 AudibleAlert 无 audio1-10/longDisengaged 成员：倒计时直接按文件名下发
  （wav 随树分发，/sounds/<file>.wav 可取），11s 的提前提示映射到本仓
  promptDistracted。发过文件 payload 后 alert 置 CARROT_FILE_ALERT 哨兵，下一轮
  alertSound==none 与哨兵不同 → 照常补发一条 sound=none 让客户端停播（与 carrot
  每秒「beep 后 none」的节奏一致）。"""

  CARROT_FILE_ALERT = -1  # 哨兵：当前"告警"是 carrot 倒计时文件，非枚举成员

  def __init__(self):
    self.alert = NONE_ALERT
    self.carrot_count_down = 0  # 与 soundd 一致的初值，静止期不误发 longDisengaged
    self.selfdrive_timeout_alert = False

  def _carrot_countdown_payload(self, left_sec: int, ss) -> dict | None:
    if left_sec == 0:
      sound, file, loop = "longDisengaged", "tici_disengaged.wav", True
    elif 0 < left_sec <= 10:
      sound, file, loop = f"audio{left_sec}", f"audio_{left_sec}.wav", False
    else:
      return None
    return {"sound": sound, "file": file, "loop": loop,
            "alertText1": ss.alertText1, "alertText2": ss.alertText2}

  def update(self, sm, main_toggle: bool, acc: set[str] | None = None) -> dict | None:
    """每轮 pass 后调用；alert 变化时返回 sound payload，否则 None。
    acc 为节拍窗口内更新过的 service 集合（MatePoller 维护）；缺省回落 sm.updated。"""
    ss = sm["selfdriveState"]
    updated = acc if acc is not None else {k for k, v in sm.updated.items() if v}
    if main_toggle:
      new_alert = int(AudibleAlert.prompt)
    elif "selfdriveState" in updated or "carrotMan" in updated:
      new_alert = int(ss.alertSound.raw)
      # soundd 只在 alertSound==none 时用 carrot 倒计时覆盖
      if new_alert == NONE_ALERT:
        left_sec = int(sm["carrotMan"].leftSec)
        if self.carrot_count_down != left_sec:
          self.carrot_count_down = left_sec
          if left_sec == 11:
            new_alert = int(AudibleAlert.promptDistracted)
          else:
            countdown = self._carrot_countdown_payload(left_sec, ss)
            if countdown is not None:
              self.alert = self.CARROT_FILE_ALERT
              return countdown
    elif check_selfdrive_timeout_alert(sm):
      self.selfdrive_timeout_alert = True
      new_alert = int(AudibleAlert.warningImmediate)
    elif self.selfdrive_timeout_alert:
      self.selfdrive_timeout_alert = False
      new_alert = NONE_ALERT
    else:
      return None

    if new_alert != NONE_ALERT and new_alert not in sound_list:
      cloudlog.error(f"mate received unsupported alert {new_alert}")
      new_alert = NONE_ALERT
    if new_alert == self.alert:
      return None
    self.alert = new_alert
    return sound_payload(new_alert, ss)


# ---------------- 采集线程 ----------------

class MatePoller:
  def __init__(self, emit, set_state=None, set_push=None, hub=None):
    self.emit = emit  # emit(kind: str, data: dict)，server.Hub 提供，线程安全
    self.set_state = set_state  # set_state(kind, data)，维护 /state 快照，可选
    self.set_push = set_push  # set_push(bool)，同步推送 gate cached flag，可选（add-mate-toggle D2）
    self.hub = hub  # server.Hub（可选）：has_activity() + wake_event 提供空闲判定与唤醒；None=恒活跃（单测路径）
    self.road_gate = RoadLineGate()  # v6.3 road 段逐线 probs 滞回状态
    self._push_prev: bool | None = None
    # 节拍 pass 状态（原 run() 局部变量上提，单测可直驱 _wait_tick/_pass）
    self._events_map: dict[str, dict] = {}
    self._last_opstate: dict | None = None
    self._tracker = SoundTracker()
    self._cruise_toggle = CruiseMainOpenpilotToggle(ButtonType.mainCruise)
    self._ticker: FrameTicker | None = None
    self._acc: set[str] = set()  # 本处理节拍内更新过的 service（update_msgs 会被下一次调用重置，故自存）
    self._win: set[str] = set()  # 本帧周期（2Hz）内更新过的 service——段重建的窗口判据
    self._last_meta_t = 0.0

  def _push_tick(self, push_now: bool) -> bool:
    """每轮把 MatePushEnabled 刷进 Hub flag，翻转时 emit pushState 通知
    （首轮不发：连接期状态由 hello 的 push 字段给出）。"""
    changed = self._push_prev is not None and push_now != self._push_prev
    self._push_prev = push_now
    if self.set_push is not None:
      self.set_push(push_now)
    if changed:
      self.emit("pushState", {"enabled": push_now})
    return changed

  def _fold(self, sm) -> None:
    """把刚消费过的 update_msgs 的 sm.updated 并集进节拍窗口累计器。
    SubMaster 每次 update/update_msgs 会整体重置 updated dict，跨调用存活必须自存。"""
    self._acc.update(k for k, v in sm.updated.items() if v)

  def _drain(self, sm, services: tuple) -> None:
    """排空指定 topic 的最新消息并入 SubMaster 状态（镜像 update() 的非 poller 半程）。
    空 msgs 也过 update_msgs——updated 整体重置 + frame 递增语义保持。"""
    msgs = []
    for s in services:
      sock = sm.sock.get(s)
      if sock is None:
        continue
      msg = messaging.recv_one_or_none(sock)
      if msg is not None:
        msgs.append(msg)
    sm.update_msgs(time.monotonic(), msgs)
    self._fold(sm)

  def _wait_tick(self, sm, next_t: float) -> None:
    """阻塞至节拍到点或 carState 携带 button 边沿。
    SubMaster 构造 poll="carState" → 只有 carState socket 注册在 poller 上。节拍到点只排
    快路 topic（selfdriveState/carrotMan，边沿与声音依赖），慢 topic 留到 2Hz 帧点
    （_pass 内 _drain(SLOW_DRAIN)）——中间到达连 recv+capnp 解析都省掉，
    msgq conflate 保证 drain 拿到的是最新值。buttonEvents 非空提前返回，
    按下/松开边沿不被节拍合并吞掉（spec: carState 边沿即时消费）。"""
    while True:
      now = time.monotonic()
      if now >= next_t:
        self._drain(sm, FAST_DRAIN)
        return
      for sock in sm.poller.poll(max(1, int((next_t - now) * 1000))):
        msg = messaging.recv_one_or_none(sock)
        if msg is None:
          continue
        sm.update_msgs(time.monotonic(), [msg])
        self._fold(sm)
        if "carState" in self._acc and len(sm["carState"].buttonEvents):
          return

  def _pass(self, sm, params, now: float) -> None:
    """处理节拍（≤20Hz）：只跑需要即时响应的轻逻辑——推送 gate 刷新、events/opstate
    边沿 diff、button 发射、sound 推导、meta 心跳。设备实测段 builder 全量 ~4ms/pass，
    全部数据段重建因此挂 2Hz 帧点（_rebuild_segments）——快照滞后上界一个帧周期，
    对 2Hz frame 推送与 /state 拉取消费者无感（spec: 快照滞后上界场景）。"""
    acc = self._acc
    if self._ticker is None:
      self._ticker = FrameTicker(FRAME_PERIOD_S, now)
    self._win |= acc

    # meta/services 心跳 1Hz（/health 判据 POLLER_STALE_S=2s 兼容）：
    # /state 的 data 为空时客户端靠这两段自查——services 全 seen=false=offroad 没数据源。
    # panda 段在 _rebuild_segments（SLOW drain 只在帧点进 acc，与 meta 1Hz 节奏错开会漏写）。
    if self.set_state is not None and now - self._last_meta_t >= META_PERIOD_S:
      self._last_meta_t = now
      # 本仓 manager 维护 IsOffroad（carrot 树是 IsOnroad）；meta 仅作展示段，
      # 门控判定已改读 Params 权威源（server.Hub.onroad）
      self.set_state("meta", {"frame": sm.frame, "onroad": not params.get_bool("IsOffroad")})
      self.set_state("services", services_status(sm))

    # 推送 gate flag 刷新 + 翻转通知（add-mate-toggle D2/D3，tick 粒度 ≤50ms，
    # 较原 ≤100ms 收紧——spec 的 ≤100ms 上界原样成立）
    self._push_tick(params.get_bool("MatePushEnabled"))

    if "onroadEvents" in acc:
      self._events_map, payload = diff_events(self._events_map, [event_to_dict(e) for e in sm["onroadEvents"]])
      if payload:
        self.emit("events", payload)

    if "selfdriveState" in acc:
      payload = opstate_payload(sm["selfdriveState"])
      if payload != self._last_opstate:
        self._last_opstate = payload
        self.emit("opstate", payload)

    # button 边沿留在快路：发射即时（帧重建走 _rebuild_segments 的 win 门）
    if "carState" in acc:
      for payload in button_payloads(sm["carState"]):
        self.emit("button", payload)

    if self._ticker.due(now):
      self._drain(sm, SLOW_DRAIN)  # 慢 topic 2Hz 排空；fold 后并入帧窗口再重建
      self._win |= self._acc
      self._rebuild_segments(sm)
      payload = self._ticker.payload()
      if payload:
        self.emit("frame", payload)

    # 声音：与 soundd 主循环一致——每轮先过 main toggle 短路，再做推导。
    # 长按计时由 CruiseMainOpenpilotToggle 自持单调钟、对事件供给幂等，20Hz 喂入安全。
    toggled = self._cruise_toggle.update(sm["carState"].buttonEvents, sm["selfdriveState"].enabled)
    payload = self._tracker.update(sm, toggled, acc)
    if payload:
      self.emit("sound", payload)

    acc.clear()

  def _rebuild_segments(self, sm) -> None:
    """2Hz 帧点全量段重建：frame 窗口段（car/radar/carrot/road，快照同源同帧写入）+
    v5 纯快照段。触发门 = 帧周期内该 topic 更新过（_win，随 _pass 累计、本函数清空）——
    与旧实现"updated 即重建"语义一致，仅频率从逐帧降到帧率；ts 写入时刻语义保留
    （无新数据不重写，/state 客户端可凭 ts 判读陈旧性）。"""
    win = self._win
    self._win = set()
    ticker = self._ticker
    if self.set_state is not None and "pandaStates" in win:
      self.set_state("panda", panda_payload(sm["pandaStates"]))
    if "carState" in win:
      car = car_snapshot(sm["carState"], sm)
      if self.set_state is not None:
        self.set_state("car", car)
      ticker.car = car
    if "radarState" in win:
      radar = radar_snapshot(sm["radarState"])
      if self.set_state is not None:
        self.set_state("radar", radar)
      ticker.radar = radar
    if "carrotMan" in win:
      ticker.carrot = carrot_snapshot(sm["carrotMan"])
    # road 几何采样：仅 modelV2 更新触发（不与 model 段的 SP 合并——modelDataV2SP
    # 更新不应重发 road）；帧门用事件层 sm.valid（结构体无 valid 字段）
    if "modelV2" in win:
      road = road_sample(sm["modelV2"], self.road_gate, sm.valid["modelV2"])
      if road is not None:
        if self.set_state is not None:
          self.set_state("road", road)
        ticker.road = road

    if self.set_state is None:
      return
    if "deviceState" in win:
      self.set_state("device", device_snapshot(sm["deviceState"]))
    if "peripheralState" in win:
      self.set_state("peripheral", peripheral_snapshot(sm["peripheralState"]))
    if "managerState" in win:
      self.set_state("manager", manager_snapshot(sm["managerState"]))
    if "procLog" in win:
      self.set_state("proc", proc_snapshot(sm["procLog"]))
    if "backupManagerSP" in win:
      self.set_state("backup", backup_snapshot(sm["backupManagerSP"]))
    if "temperatureSensor" in win:
      self.set_state("temp", temp_snapshot(sm["temperatureSensor"]))
    if "carParams" in win or "carParamsSP" in win:
      self.set_state("carParams", car_params_snapshot(sm["carParams"], sm["carParamsSP"]))
    if "controlsState" in win:
      self.set_state("controls", controls_snapshot(sm["controlsState"]))
    if "carStateSP" in win:
      self.set_state("carSP", car_sp_snapshot(sm["carStateSP"]))
    if "carControl" in win or "carControlSP" in win:
      self.set_state("control", control_snapshot(sm["carControl"], sm["carControlSP"]))
    if "longitudinalPlan" in win or "longitudinalPlanSP" in win or "lateralManeuverPlan" in win:
      self.set_state("plan", plan_snapshot(sm["longitudinalPlan"], sm["longitudinalPlanSP"], sm["lateralManeuverPlan"]))
    if "liveLocationKalman" in win:
      self.set_state("loc", loc_snapshot(sm["liveLocationKalman"]))
    if "gpsLocationExternal" in win:
      self.set_state("gps", gps_snapshot(sm["gpsLocationExternal"]))
    if "carrotNavi" in win and sm["carrotNavi"].vehicle.meta.present:
      self.set_state("naviGps", navi_gps_snapshot(sm["carrotNavi"]))
    if "liveMapDataSP" in win:
      self.set_state("map", map_snapshot(sm["liveMapDataSP"]))
    if "modelV2" in win or "modelDataV2SP" in win:
      self.set_state("model", model_snapshot(sm["modelV2"], sm["modelDataV2SP"]))
    if "drivingModelData" in win:
      self.set_state("dmodel", dmodel_snapshot(sm["drivingModelData"]))
    if "cameraOdometry" in win:
      self.set_state("odom", odom_snapshot(sm["cameraOdometry"]))
    if "extrinsicsCalibration" in win:
      self.set_state("calib", calib_snapshot(sm["extrinsicsCalibration"]))
    if "lateralTorqueParameters" in win or "lateralDelay" in win or "vehicleParameters" in win:
      self.set_state("params", params_snapshot(
        sm["lateralTorqueParameters"], sm["lateralDelay"], sm["vehicleParameters"]))

  def run(self):
    # poll="carState"：唯一注册 poller 的 socket——等待期只为 carState 醒
    # （边沿捷径需要逐帧见），其余 topic 节拍到点统一 drain（conflate 取最新）。
    sm = messaging.SubMaster(SERVICES, poll="carState")
    params = Params()
    next_t = time.monotonic()
    cloudlog.info("mate poller started (tick=%.0fHz idle=%s)", 1.0 / TICK_PERIOD_S, self.hub is not None)
    while True:
      if self.hub is not None and not self.hub.has_activity():
        # 空闲：无客户端（含离开后的 30s 迟滞窗）零 pass 零序列化；
        # Hub.add_client 置 wake_event 即时唤醒，唤醒后首轮 pass 自动补齐睡眠期数据
        self.hub.wake_event.wait(IDLE_POLL_S)
        self.hub.wake_event.clear()
        continue
      self._wait_tick(sm, next_t)
      now = time.monotonic()
      # 落后不追赶（同 FrameTicker 策略）：pass 慢时直接顺延，不补跑积压节拍
      next_t = max(next_t + TICK_PERIOD_S, now + TICK_PERIOD_S)
      self._pass(sm, params, now)
