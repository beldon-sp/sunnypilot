import json
import math
import threading
import time

from openpilot.cereal import car, custom, log
from openpilot.mate.poller import (
  EVENT_FLAGS,
  FRAME_PERIOD_S,
  ROAD_DISTS,
  FrameTicker,
  MatePoller,
  RoadLineGate,
  SoundTracker,
  backup_snapshot,
  button_payloads,
  calib_snapshot,
  carrot_snapshot,
  car_params_snapshot,
  car_snapshot,
  car_sp_snapshot,
  control_snapshot,
  controls_snapshot,
  device_snapshot,
  diff_events,
  dmodel_snapshot,
  enum_name,
  event_to_dict,
  frame_payload,
  gps_snapshot,
  loc_snapshot,
  manager_snapshot,
  map_snapshot,
  navi_gps_snapshot,
  model_snapshot,
  odom_snapshot,
  opstate_payload,
  panda_payload,
  params_snapshot,
  peripheral_snapshot,
  plan_snapshot,
  proc_snapshot,
  radar_snapshot,
  road_sample,
  services_status,
  sound_payload,
  temp_snapshot,
)
from openpilot.selfdrive.ui.soundd import AudibleAlert


class FakeSM:
  """最小 SubMaster 替身：updated / 下标 / recv_time / 健康度属性。"""

  def __init__(self, **messages):
    self._messages = dict(messages)
    self.services = list(self._messages)
    self.updated = dict.fromkeys(self._messages, True)
    now = time.monotonic()
    self.recv_time = dict.fromkeys(self._messages, now)
    self.frame = 1
    self.seen = dict.fromkeys(self._messages, True)
    self.alive = dict.fromkeys(self._messages, True)
    self.valid = dict.fromkeys(self._messages, True)
    self.logMonoTime = dict.fromkeys(self._messages, int(now * 1e9))

  def __getitem__(self, key):
    return self._messages[key]


def selfdrive_state(**kwargs):
  defaults = {"state": "disabled", "enabled": False, "active": False, "engageable": False,
              "alertSound": "none", "alertText1": "", "alertText2": ""}
  return log.SelfdriveState.new_message(**{**defaults, **kwargs})


def make_sm(ss=None, ss_sp=None, carrot=None, cs=None, events=None):
  sm = FakeSM(
    selfdriveState=ss or selfdrive_state(),
    selfdriveStateSP=ss_sp or custom.SelfdriveStateSP.new_message(),
    carrotMan=carrot or custom.CarrotMan.new_message(leftSec=100),
    carState=cs or car.CarState.new_message(),
    onroadEvents=events or log.OnroadEvent.new_message(),
  )
  return sm


class TestEvents:
  def test_event_to_dict_all_flags(self):
    e = log.OnroadEvent.new_message(name="doorOpen", warning=True, noEntry=True)
    d = event_to_dict(e)
    assert d["name"] == "doorOpen"
    assert d["warning"] and d["noEntry"]
    assert not d["softDisable"]
    assert set(d) == {"name", *EVENT_FLAGS}

  def test_diff_added_removed(self):
    prev: dict[str, dict] = {}
    e1 = event_to_dict(log.OnroadEvent.new_message(name="doorOpen", warning=True))
    prev, payload = diff_events(prev, [e1])
    assert payload is not None
    assert payload["added"] == ["doorOpen"] and payload["removed"] == []
    assert payload["active"] == [e1]

    e2 = event_to_dict(log.OnroadEvent.new_message(name="seatbeltNotLatched", warning=True))
    prev, payload = diff_events(prev, [e1, e2])
    assert payload["added"] == ["seatbeltNotLatched"] and payload["removed"] == []

    prev, payload = diff_events(prev, [e2])
    assert payload["added"] == [] and payload["removed"] == ["doorOpen"]

    prev, payload = diff_events(prev, [e2])
    assert payload is None  # 无变化不推

  def test_diff_replaces_state_on_noop(self):
    # diff_events 即使不产生 payload 也要返回可继续累积的 map（同一对象原样返回）
    e = event_to_dict(log.OnroadEvent.new_message(name="canError", permanent=True))
    prev, payload = diff_events({}, [e])
    prev2, payload2 = diff_events(prev, [e])
    assert payload2 is None
    assert prev2 is prev


class TestOpstateButton:
  def test_opstate_payload(self):
    ss = selfdrive_state(state="enabled", enabled=True, active=True, engageable=True)
    p = opstate_payload(ss)
    assert p == {"state": "enabled", "enabled": True, "active": True, "engageable": True}

  def test_button_payloads(self):
    cs = car.CarState.new_message(buttonEvents=[
      {"type": "setCruise", "pressed": True},
      {"type": "setCruise", "pressed": False},
    ])
    assert button_payloads(cs) == [
      {"button": "setCruise", "pressed": True},
      {"button": "setCruise", "pressed": False},
    ]

  def test_enum_name_unknown(self):
    assert enum_name(AudibleAlert, 99999) == "unknown"


class TestCarSnapshot:
  def test_car_snapshot_fields(self):
    cs = car.CarState.new_message(
      vEgo=10.0, aEgo=0.5, standstill=False, gearShifter="drive",
      cruiseState={"enabled": True, "available": True, "speed": 12.5, "speedCluster": 12.3,
                   "standstill": False, "nonAdaptive": False},
      vCruise=12.5, doorOpen=True,
      leftBlindspot=True, rightBlindspot=False,
      fuelGauge=0.42, charging=True,
    )
    # 本仓无 CarState.latEnabled/carrotCruise：latEnabled 由 MADS 推导
    mads = custom.ModularAssistiveDrivingSystem.new_message(
      enabled=True, available=True, state="enabled")
    ss_sp = custom.SelfdriveStateSP.new_message(mads=mads)
    sm = make_sm(ss_sp=ss_sp, cs=cs)
    snap = car_snapshot(cs, sm)
    assert snap["vEgo"] == 10.0 and snap["vEgoKph"] == 36.0
    assert snap["gearShifter"] == "drive"
    assert snap["cruiseState"]["speedKph"] == 45.0
    assert snap["cruiseState"]["speedCluster"] == 12.3  # 原样 m/s 直传，App 侧负责换算
    # vCruise 本身即 kph（card.py 取自 VCruiseHelper）：vCruiseKph 必须原样直传，勿乘 3.6
    assert snap["vCruise"] == 12.5 and snap["vCruiseKph"] == 12.5
    assert snap["doorOpen"] is True
    assert snap["latEnabled"] is True  # MADS enabled ∧ 非 paused
    assert snap["carrotCruise"] is False  # 本仓无此字段，恒 False 稳定帧结构
    assert snap["speedLimit"] == 0.0 and snap["engineRpm"] == 0.0  # 本仓无此字段，恒 0
    assert snap["leftBlindspot"] is True and snap["rightBlindspot"] is False  # 盲区直通
    assert snap["fuelGauge"] == 0.42 and snap["charging"] is True  # 车辆健康（v3 新增）
    assert json.dumps(snap)  # 必须始终可序列化

  def test_car_snapshot_defaults_readable(self):
    # 从未 update 过的 CarState（offroad 首帧）也要能出快照，不能抛
    sm = make_sm()
    snap = car_snapshot(car.CarState.new_message(), sm)
    assert snap["standstill"] is False and snap["gearShifter"] == "unknown"
    assert snap["leftBlindspot"] is False and snap["rightBlindspot"] is False

  def test_lat_enabled_falls_back_to_selfdrive_state(self):
    cs = car.CarState.new_message()
    sm = make_sm(ss=selfdrive_state(active=True), cs=cs)  # MADS unavailable
    assert car_snapshot(cs, sm)["latEnabled"] is True
    sm = make_sm(ss=selfdrive_state(active=False), cs=cs)
    assert car_snapshot(cs, sm)["latEnabled"] is False


class TestServiceStatus:
  def test_shape_and_age(self):
    sm = make_sm()
    status = services_status(sm)
    assert set(status) == set(sm.services)
    for entry in status.values():
      assert entry["seen"] and entry["alive"] and entry["valid"]
      assert 0 <= entry["ageS"] < 1.0
    json.dumps(status)  # 必须始终可序列化

  def test_unseen_topic(self):
    # offroad 场景：carState 一帧没收过；alive 对 on-demand topic 会恒真，
    # 全靠 seen 字段区分「数据源没跑」
    sm = make_sm()
    sm.seen["carState"] = False
    sm.alive["carState"] = False
    entry = services_status(sm)["carState"]
    assert entry["seen"] is False and entry["alive"] is False and entry["ageS"] is None


class TestPandaPayload:
  def test_full_payload(self):
    ps = [log.PandaState.new_message(
      heartbeatLost=True, controlsAllowed=False, safetyModel="byd", safetyParam=1,
      harnessStatus="notConnected", uptime=42, faults=["relayMalfunction"],
      canState0={"busOff": True, "busOffCnt": 3, "canSpeed": 500, "totalRxCnt": 10},
    )]
    p = panda_payload(ps)
    assert p["count"] == 1
    d = p["pandas"][0]
    assert d["heartbeatLost"] is True and d["safetyModel"] == "byd" and d["safetyParam"] == 1
    assert d["faultStatus"] == "none" and d["faults"] == ["relayMalfunction"]
    assert d["harnessStatus"] == "notConnected" and d["uptime"] == 42
    assert len(d["canStates"]) == 3
    bus0 = d["canStates"][0]
    assert bus0["bus"] == 0 and bus0["busOff"] is True and bus0["canSpeed"] == 500
    json.dumps(p)  # 必须始终可序列化

  def test_defaults_readable(self):
    # 全默认字段（未 set）的 PandaState 也不能抛
    p = panda_payload([log.PandaState.new_message()])
    assert p["pandas"][0]["heartbeatLost"] is False and p["pandas"][0]["faults"] == []


class TestSoundTracker:
  def test_alert_passthrough_and_dedupe(self):
    t = SoundTracker()
    sm = make_sm(ss=selfdrive_state(alertSound="warningImmediate", alertText1="BRAKE!", alertText2="Risk"))
    p = t.update(sm, main_toggle=False)
    assert p == {"sound": "warningImmediate", "file": "dm_critical.wav", "loop": True,
                 "alertText1": "BRAKE!", "alertText2": "Risk"}
    assert t.update(sm, main_toggle=False) is None  # 同一 alert 不重复推
    sm = make_sm(ss=selfdrive_state(alertSound="none"))
    p = t.update(sm, main_toggle=False)
    assert p["sound"] == "none" and p["file"] is None and p["loop"] is False

  def test_carrot_countdown_synthesis(self):
    t = SoundTracker()
    # 初值 0、leftSec 100：soundd 语义下 100 不合成任何音效（非 0..11），且会记录 count_down
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=100))
    assert t.update(sm, main_toggle=False) is None
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=3))
    p = t.update(sm, main_toggle=False)
    # 本仓 AudibleAlert 无 audioN 成员：倒计时直接按文件名下发，loop=False 单次播放
    assert p["sound"] == "audio3" and p["file"] == "audio_3.wav" and p["loop"] is False
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=11))
    assert t.update(sm, main_toggle=False)["sound"] == "promptDistracted"
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=1))
    assert t.update(sm, main_toggle=False)["sound"] == "audio1"
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=0))
    p = t.update(sm, main_toggle=False)
    assert p["sound"] == "longDisengaged" and p["file"] == "tici_disengaged.wav" and p["loop"] is True
    sm = make_sm(carrot=custom.CarrotMan.new_message(leftSec=100))
    assert t.update(sm, main_toggle=False)["sound"] == "none"

  def test_alert_sound_wins_over_countdown(self):
    t = SoundTracker()
    sm = make_sm(ss=selfdrive_state(alertSound="prompt"), carrot=custom.CarrotMan.new_message(leftSec=5))
    p = t.update(sm, main_toggle=False)
    assert p["sound"] == "prompt"

  def test_main_toggle_short_circuits_to_prompt(self):
    t = SoundTracker()
    sm = make_sm(ss=selfdrive_state(alertSound="warningImmediate"))
    p = t.update(sm, main_toggle=True)
    assert p["sound"] == "prompt"

  def test_sound_payload_unknown_alert(self):
    # 未收录进 sound_list 的值：file/loop 兜底，与 soundd 的 loaded_sounds 检查对应
    p = sound_payload(99999, selfdrive_state())
    assert p["sound"] == "unknown" and p["file"] is None and p["loop"] is False


class TestRadarSnapshot:
  def test_lead_field_mapping(self):
    # 字段名与 carrotmate Lead 模型一致：trackId ← cereal radarTrackId
    # 本仓 radarState 无 leadsCenter/leadLeft/leadRight、LeadData 无 aRel/fcw/dPath：
    # 侧向键恒空 lead，aRel/fcw/dPath 恒 0/False，键位保留稳定客户端帧结构
    rs = log.RadarState.new_message(
      radarErrors={"canError": True, "radarFault": True},
      leadOne={"present": True, "dRel": 30.567, "yRel": -1.2, "vRel": -5.0,
               "vLead": 25.0, "radarTrackId": 42},
    )
    snap = radar_snapshot(rs)
    assert snap["leadOne"] == {
      "status": True, "dRel": 30.57, "yRel": -1.2, "vRel": -5.0, "aRel": 0.0,
      "vLead": 25.0, "dPath": 0.0, "fcw": False, "trackId": 42,
    }
    assert snap["leadsCenterCount"] == 0
    assert snap["leadLeft"]["status"] is False and snap["leadRight"]["status"] is False
    assert snap["radarErrors"] == ["canError", "radarFault"]  # 固定顺序，非空才出现
    assert snap["leadTwo"]["status"] is False  # 无目标也是合法段
    json.dumps(snap)

  def test_defaults_readable(self):
    # 全默认（从未 update 过的 RadarState，offroad 首帧）不能抛
    snap = radar_snapshot(log.RadarState.new_message())
    assert snap["leadOne"]["status"] is False and snap["leadOne"]["trackId"] == -1
    assert snap["leadsCenterCount"] == 0 and snap["radarErrors"] == []


class TestRoadSample:
  """v6.3 road 段（契约 specs/mate-road-segment）。符号用例锚定地面真值：源为
  device frame 右正域（radard.py:164 yRel=-y[0]、ldw.py 左线 y<0），禁止源/期望
  同域对称构造——两处同时翻错时对称断言仍全绿（road-segment-plan rev2 §9 第一风险）。"""

  # 源（右正域）地面真值：左线负、右线正；x 为消息自带的恒定空间栅格（0→192m）
  _SRC_X = [192.0 * (i / 32.0) ** 2 for i in range(33)]

  def _msg(self, lines_y, probs, edges_y=None, leads=(), pos_x=None, pos_ystd=None,
           frame_id=123, z_const=0.5):
    # 注意：valid 是事件层旗标（sm.valid），ModelDataV2 结构体无此字段——帧门走
    # road_sample(m, gate, valid) 入参，不在消息构造里设
    xs = self._SRC_X
    if edges_y is None:
      edges_y = ([-6.0] * len(xs), [6.0] * len(xs))
    return log.ModelDataV2.new_message(
      frameId=frame_id,
      laneLineProbs=list(probs),
      laneLines=[{"x": xs, "y": list(ys), "z": [z_const] * len(xs)} for ys in lines_y],
      roadEdges=[{"x": xs, "y": list(ys), "z": [0.0] * len(xs)} for ys in edges_y],
      position={"x": list(pos_x or []), "yStd": list(pos_ystd or [])},
      leadsV3=[dict(ld) for ld in leads],
    )

  def test_shape_and_constants(self):
    # 恒定 y 输入 → 栅格值恒等（插值不破坏常数）；4 线 2 缘 7 点形状
    lines_y = ([-4.2] * 33, [-1.8] * 33, [1.8] * 33, [4.2] * 33)  # 源右正域
    road = road_sample(self._msg(lines_y, [0.9] * 4), RoadLineGate())
    assert road is not None
    assert road["dists"] == list(ROAD_DISTS)
    assert [len(l) for l in road["lines"]] == [7] * 4
    assert [len(e) for e in road["edges"]] == [7, 7]
    assert len(road["probs"]) == 4
    assert road["frameId"] == 123
    json.dumps(road)

  def test_sign_anchor_left_positive(self):
    # 锚点：源右正域左线 y[0]=-1.8（地面真值）→ 输出必须 +1.8（左正契约）
    lines_y = ([-4.2] * 33, [-1.8] * 33, [1.8] * 33, [4.2] * 33)
    road = road_sample(self._msg(lines_y, [0.9] * 4), RoadLineGate())
    assert all(v == 1.8 for v in road["lines"][1])
    assert all(v == -1.8 for v in road["lines"][2])
    assert all(v == 6.0 for v in road["edges"][0])   # 左缘（源 -6）→ +6
    assert all(h == 0.5 for h in road["heights"][0])  # z 原样透传不取负

  def test_invalid_frame_returns_none(self):
    # 帧门：事件层 valid 未过（sm.valid["modelV2"]）→ 整段不发
    road = road_sample(self._msg(([-1.8] * 33,), [0.9]), RoadLineGate(), valid=False)
    assert road is None

  def test_prob_drop_and_recover_hysteresis(self):
    lines_y = ([-4.2] * 33, [-1.8] * 33, [1.8] * 33, [4.2] * 33)
    gate = RoadLineGate()
    # 单线遮挡：跌落即时 null，其余正常
    road = road_sample(self._msg(lines_y, [0.9, 0.9, 0.2, 0.9]), gate)
    assert road["lines"][2] is None and road["heights"][2] is None
    assert road["lines"][1] is not None and road["lines"][3] is not None
    # 恢复需连续 2 帧：单帧过阈不闪现
    road = road_sample(self._msg(lines_y, [0.9] * 4), gate)
    assert road["lines"][2] is None
    road = road_sample(self._msg(lines_y, [0.9] * 4), gate)
    assert road["lines"][2] is not None

  def test_all_null_no_segment(self):
    # 4 线 probs 全低 + 2 缘 x 空 → 整段不发（对齐 webui「all None」语义）
    lines_y = ([-1.8] * 33,) * 4
    road = road_sample(self._msg(lines_y, [0.1] * 4, edges_y=([], [])), RoadLineGate())
    assert road is None

  def test_leads_sort_filter_heading(self):
    def lead(d, y0=0.0, y1=None, prob=0.8):
      return {"prob": prob, "x": [d, d + 2.0], "y": [y0, y1 if y1 is not None else y0],
              "v": [10.0, 10.0], "a": [0.0, 0.0], "xStd": [1.0, 1.0], "yStd": [0.4, 0.4]}
    # 槽序 80/20/45（≠距离序）→ 显式升序；prob=0.25 过滤；x[0]=1.5 出界过滤
    leads = [lead(80), lead(20), lead(45), lead(60, prob=0.25), lead(1.5)]
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4, leads=leads), RoadLineGate())
    assert [l["d"] for l in road["leads"]] == [20.0, 45.0, 80.0]
    assert all("i" not in l for l in road["leads"])  # webui 槽位号不照搬

  def test_lead_crossing_heading_positive(self):
    # 横穿锚点：源右正域 y 从 0 → -2（向左横穿）→ 输出 heading > 0（左正域）
    ld = {"prob": 0.8, "x": [30.0, 32.0], "y": [0.0, -2.0], "v": [5.0, 5.0],
          "a": [0.0, 0.0], "xStd": [1.0, 1.0], "yStd": [0.4, 0.4]}
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4, leads=[ld]), RoadLineGate())
    assert road["leads"][0]["heading"] > 0
    assert road["leads"][0]["y"] == 0.0
    assert abs(road["leads"][0]["heading"] - 0.785) < 1e-3  # atan2(2, 2)

  def test_lead_heading_degenerate_null(self):
    # 两样本差值≈0 → heading null；单样本 → null
    still = {"prob": 0.8, "x": [30.0, 30.0], "y": [1.0, 1.0], "v": [0.0, 0.0],
             "a": [0.0, 0.0], "xStd": [1.0, 1.0], "yStd": [0.4, 0.4]}
    single = {"prob": 0.8, "x": [30.0], "y": [1.0], "v": [0.0],
              "a": [0.0], "xStd": [1.0], "yStd": [0.4]}
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4, leads=[still, single]), RoadLineGate())
    assert [l["heading"] for l in road["leads"]] == [None, None]

  def test_lane_centers_survive_missing_inner(self):
    # 左内线（index 1）遮挡 null，外侧线仍在 → 中心线由剩余夹 0 对构造：
    # 左 +4.2（min）与右 -1.5（max）→ 1.35；webui 的 0.0 填充不照搬
    lines_y = ([-4.2] * 33, [-1.8] * 33, [1.5] * 33, [4.2] * 33)
    road = road_sample(self._msg(lines_y, [0.9, 0.1, 0.9, 0.9]), RoadLineGate())
    assert road["lines"][1] is None
    assert all(c == 1.35 for c in road["laneCenters"])

  def test_lane_centers_no_bracket_null(self):
    # 无夹 0 线对（全部在右）→ 每点 None 而非 0
    lines_y = ([-4.2] * 33, [-1.8] * 33, [-0.5] * 33, [0.1] * 33)  # 输出全正=全左侧
    road = road_sample(self._msg(lines_y, [0.9] * 4), RoadLineGate())
    assert all(c is None for c in road["laneCenters"])

  def test_path_std(self):
    # position.yStd 按 position.x 采样到 dists；恒定 0.6 → 全 0.6；无 position → null
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4,
                                 pos_x=self._SRC_X, pos_ystd=[0.6] * 33), RoadLineGate())
    assert road["pathStd"] == [0.6] * 7
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4), RoadLineGate())
    assert road["pathStd"] is None

  def test_negative_zero_normalized(self):
    # 设备实测（2026-11-28 注入验证）曾输出 "y": -0.0 / "heading": -0.0——
    # 直行 lead y=0、对称车道 laneCenters=0 都会触发；客户端格式化会出现负号
    ld = {"prob": 0.8, "x": [30.0, 32.0], "y": [0.0, 0.0], "v": [0.0, 0.0],
          "a": [0.0, 0.0], "xStd": [0.0, 0.0], "yStd": [1.0, 1.0]}
    lines_y = ([-1.8] * 33, [1.8] * 33)  # 输出 +1.8 / -1.8 → 中心 0
    road = road_sample(self._msg(lines_y, [0.9, 0.9, 0.9, 0.9], leads=[ld]), RoadLineGate())
    lead = road["leads"][0]
    for k in ("y", "v", "a", "xStd", "heading"):
      assert not (lead[k] == 0 and math.copysign(1, lead[k]) < 0), f"{k} 出现 -0.0"
    assert all(not (c == 0 and math.copysign(1, c) < 0) for c in road["laneCenters"])

  def test_frame_snapshot_same_object(self):
    # 同源同函数：road_sample 单次产物同时进 frame 窗口与快照（poller 主循环）
    road = road_sample(self._msg(([-1.8] * 33,), [0.9] * 4), RoadLineGate())
    payload = frame_payload(None, None, None, road)
    assert payload["road"] is road


class TestFramePayload:
  def test_segments(self):
    car = {"vEgo": 10.0}
    radar = {"leadOne": {"status": True}}
    carrot = {"desiredSpeed": 60}
    road = {"dists": list(ROAD_DISTS)}
    assert frame_payload(car, radar, carrot) == {"car": car, "radar": radar, "carrot": carrot}
    assert frame_payload(car, None) == {"car": car}          # 单段出现
    assert frame_payload(None, radar) == {"radar": radar}
    assert frame_payload(None, None, carrot) == {"carrot": carrot}  # v4: carrot 段独立出现
    assert frame_payload(None, None, None, road) == {"road": road}  # v6.3: road 段独立出现
    assert frame_payload(None, None) is None                 # 窗口全空不出帧


class TestFrameTicker:
  def test_window_accumulates_and_emits_once(self):
    t = FrameTicker(FRAME_PERIOD_S, now=100.0)
    assert t.tick(100.4) is None              # 未到点，持续积累窗口
    t.car = {"vEgo": 10.0}
    t.radar = {"leadOne": {"status": True}}
    t.carrot = {"desiredSpeed": 60}
    t.road = {"frameId": 123}
    p = t.tick(100.5)                          # 到点出帧
    assert p == {"car": {"vEgo": 10.0}, "radar": {"leadOne": {"status": True}},
                 "carrot": {"desiredSpeed": 60}, "road": {"frameId": 123}}
    assert t.tick(100.6) is None               # 出帧后窗口清空，下个节拍重新积累

  def test_no_update_skips_frame(self):
    # offroad（数据源停止）：到点但窗口无更新 → 不出帧，自然停推
    t = FrameTicker(FRAME_PERIOD_S, now=100.0)
    assert t.tick(100.5) is None
    assert t.tick(101.0) is None               # 下个节拍仍无更新

  def test_single_segment_only(self):
    t = FrameTicker(FRAME_PERIOD_S, now=100.0)
    t.radar = {"leadOne": {"status": False}}
    assert t.tick(100.5) == {"radar": {"leadOne": {"status": False}}}

  def test_carrot_segment_only(self):
    t = FrameTicker(FRAME_PERIOD_S, now=100.0)
    t.carrot = carrot_snapshot(custom.CarrotMan.new_message(
      nRoadLimitSpeed=100, xSpdLimit=60, xSpdDist=350, desiredSpeed=60,
      desiredSource="sdi", szPosRoadName="G4", leftSec=5, trafficState=2))
    p = t.tick(100.5)
    assert p["carrot"]["nRoadLimitSpeed"] == 100
    assert p["carrot"]["desiredSource"] == "sdi"
    assert p["carrot"]["szPosRoadName"] == "G4"
    assert set(p) == {"carrot"}

  def test_lag_catches_up_without_burst(self):
    # 轮询阻塞落后多个周期：追一个节拍（不积压连发），窗口照常清空
    t = FrameTicker(FRAME_PERIOD_S, now=100.0)
    t.car = {"vEgo": 1.0}
    assert t.tick(103.0) == {"car": {"vEgo": 1.0}}
    assert t.next_t == 103.5                   # now + period，而非连追三个周期
    assert t.car is None and t.radar is None and t.carrot is None


# ---------------- v5 快照段 ----------------

class TestDeviceSnapshots:
  def test_device_snapshot(self):
    ds = log.DeviceState.new_message(
      networkType="cell4G", networkStrength="good", networkMetered=True, started=True,
      freeSpacePercent=33.3, memoryUsagePercent=61, gpuUsagePercent=20,
      cpuUsagePercent=[10, 20, 30], powerDrawW=5.678, somPowerDrawW=3.2,
      cpuTempC=[45.6, 46.1], memoryTempC=44.5, maxTempC=46.1,
      thermalZones=[{"name": "cpu0", "temp": 45.6}],
      thermalStatus="warmDEPRECATED", fanSpeedPercentDesired=30,
    )
    d = device_snapshot(ds)
    assert d["networkType"] == "cell4G" and d["networkStrength"] == "good"
    assert d["started"] is True and d["networkMetered"] is True
    assert d["freeSpacePercent"] == 33.3 and d["memoryUsagePercent"] == 61
    assert d["cpuUsagePercent"] == [10.0, 20.0, 30.0]
    assert d["powerDrawW"] == 5.68 and d["cpuTempC"] == [45.6, 46.1]
    assert d["thermalZones"] == [{"name": "cpu0", "tempC": 45.6}]
    assert d["thermalStatus"] == "warmDEPRECATED"
    assert d["fanSpeedPercentDesired"] == 30
    json.dumps(d)  # 必须始终可序列化

  def test_device_snapshot_defaults_readable(self):
    d = device_snapshot(log.DeviceState.new_message())
    assert d["networkType"] == "none" and d["thermalStatus"] == "ok"
    assert d["cpuUsagePercent"] == [] and d["thermalZones"] == []
    json.dumps(d)

  def test_peripheral_snapshot(self):
    p = peripheral_snapshot(log.PeripheralState.new_message(
      pandaType="dos", voltage=5000, current=1500, fanSpeedRpm=3200))
    assert p == {"pandaType": "dos", "voltage": 5000, "current": 1500, "fanSpeedRpm": 3200}
    assert peripheral_snapshot(log.PeripheralState.new_message())["pandaType"] == "unknown"

  def test_manager_snapshot(self):
    ms = log.ManagerState.new_message(processes=[
      {"name": "card", "pid": 123, "running": True, "shouldBeRunning": True},
      {"name": "modeld", "pid": 124, "running": False, "shouldBeRunning": False, "exitCode": 1},
    ])
    d = manager_snapshot(ms)
    assert d["processes"][0] == {"name": "card", "pid": 123, "running": True, "shouldBeRunning": True, "exitCode": 0}
    assert d["processes"][1]["exitCode"] == 1 and d["processes"][1]["running"] is False
    json.dumps(d)

  def test_proc_snapshot(self):
    pl = log.ProcLog.new_message(
      mem={"total": 8 * 1048576, "free": 2 * 1048576, "available": 3 * 1048576},
      procs=[{"name": "card", "pid": 1, "cpuUser": 10.567, "cpuSystem": 2.1,
              "numThreads": 5, "memRss": 1048576, "memPss": 900000}],
    )
    d = proc_snapshot(pl)
    assert d["mem"] == {"totalMb": 8.0, "freeMb": 2.0, "availableMb": 3.0}
    p = d["procs"][0]
    assert p["name"] == "card" and p["cpuUser"] == 10.57 and p["cpuSystem"] == 2.1
    assert p["rssMb"] == 1.0 and p["threads"] == 5
    json.dumps(proc_snapshot(log.ProcLog.new_message()))  # 全默认可读

  def test_backup_snapshot(self):
    bm = custom.BackupManagerSP.new_message(
      backupStatus="inProgress", restoreStatus="idle", backupProgress=0.5,
      lastError="disk full", currentBackup={"deviceId": "dev1", "version": 3, "isEncrypted": True,
                                            "createdAt": "2026-11-08T00:00:00Z"},
    )
    d = backup_snapshot(bm)
    assert d["backupStatus"] == "inProgress" and d["restoreStatus"] == "idle"
    assert d["backupProgress"] == 0.5 and d["lastError"] == "disk full"
    assert d["currentBackup"]["deviceId"] == "dev1" and d["currentBackup"]["version"] == 3
    assert d["currentBackup"]["isEncrypted"] is True
    json.dumps(backup_snapshot(custom.BackupManagerSP.new_message()))  # 全默认可读

  def test_temp_snapshot(self):
    e = log.SensorEventData.new_message(timestamp=12345, source="lsm6ds3trc", temperature=30.56)
    d = temp_snapshot(e)
    assert d == {"timestamp": 12345, "source": "lsm6ds3trc", "temperatureC": 30.56}
    # temperature 分支未选中：pycapnp 读取会抛，兜底为 None（客户端判读为无效）
    assert temp_snapshot(log.SensorEventData.new_message())["temperatureC"] is None
    json.dumps(d)


class TestCarControlSnapshots:
  def test_car_params_snapshot(self):
    cp = car.CarParams.new_message(
      brand="byd", carFingerprint="SONG PLUS DM-i", carVin="VIN123", pcmCruise=False,
      flags=8, minSteerSpeed=5.0, wheelbase=2.76, steerRatio=15.2, steerControlType="torque",
      openpilotLongitudinalControl=True, transmissionType="direct", radarUnavailable=True,
      networkLocation="fwdCamera",
    )
    cps = custom.CarParamsSP.new_message(flags=1, safetyParam=2, pcmCruiseSpeed=True,
                                         enableGasInterceptor=False)
    d = car_params_snapshot(cp, cps)
    assert d["brand"] == "byd" and d["carFingerprint"] == "SONG PLUS DM-i"
    assert d["steerControlType"] == "torque" and d["transmissionType"] == "direct"
    assert d["networkLocation"] == "fwdCamera" and d["openpilotLongitudinalControl"] is True
    assert d["wheelbase"] == 2.76 and d["steerRatio"] == 15.2
    assert d["sp"] == {"flags": 1, "safetyParam": 2, "pcmCruiseSpeed": True,
                       "intelligentCruiseButtonManagementAvailable": False, "enableGasInterceptor": False}
    json.dumps(car_params_snapshot(car.CarParams.new_message(), custom.CarParamsSP.new_message()))

  def test_controls_snapshot(self):
    # 本仓 ControlsState 的 state/alert 字段在 deprecated group 下（carrot 树遗留布局）
    cs = log.ControlsState.new_message(
      deprecated={"state": "enabled", "enabled": True, "active": True,
                  "alertText1": "BRAKE!", "alertText2": "Risk of Collision", "alertType": "fcw",
                  "alertStatus": "critical", "alertSize": "full", "alertSound2": "prompt",
                  "decelForTurn": True},
      longControlState="pid", curvature=0.01234, desiredCurvature=0.01235, forceDecel=False,
    )
    d = controls_snapshot(cs)
    assert d["state"] == "enabled" and d["enabled"] is True and d["active"] is True
    assert d["alertText1"] == "BRAKE!" and d["alertType"] == "fcw"
    assert d["alertStatus"] == "critical" and d["alertSize"] == "full"
    assert d["alertSound"] == "prompt" and d["longControlState"] == "pid"
    assert d["curvature"] == 0.01234 and d["decelForTurn"] is True
    json.dumps(controls_snapshot(log.ControlsState.new_message()))  # 全默认可读

  def test_car_sp_snapshot(self):
    assert car_sp_snapshot(custom.CarStateSP.new_message(speedLimit=13.89)) == {"speedLimit": 13.89}
    assert car_sp_snapshot(custom.CarStateSP.new_message()) == {"speedLimit": 0.0}

  def test_control_snapshot(self):
    cc = car.CarControl.new_message(
      enabled=True, latActive=True, longActive=True, leftBlinker=True,
      currentCurvature=0.01,
      actuators={"torque": 0.52, "steeringAngleDeg": 12.3, "accel": -0.4, "gas": 0.2,
                 "brake": 0.0, "longControlState": "pid", "torqueOutputCan": 256.5, "speed": 12.0},
      hudControl={"setSpeed": 60.0, "visualAlert": "steerRequired", "leadDistanceBars": 2,
                  "leadVisible": True, "leftLaneVisible": True},
      cruiseControl={"resume": False, "override": True},
    )
    ccsp = custom.CarControlSP.new_message(mads={"enabled": True, "active": True,
                                                 "available": True, "state": "enabled"})
    d = control_snapshot(cc, ccsp)
    assert d["enabled"] is True and d["latActive"] is True and d["leftBlinker"] is True
    a = d["actuators"]
    assert a["torque"] == 0.52 and a["gas"] == 0.2 and a["torqueOutputCan"] == 256.5
    assert a["longControlState"] == "pid"
    assert d["hud"]["setSpeed"] == 60.0 and d["hud"]["visualAlert"] == "steerRequired"
    assert d["hud"]["leadDistanceBars"] == 2 and d["hud"]["leadVisible"] is True
    assert d["cruise"] == {"cancel": False, "resume": False, "override": True}
    assert d["mads"] == {"enabled": True, "active": True, "available": True, "state": "enabled"}
    json.dumps(control_snapshot(car.CarControl.new_message(), custom.CarControlSP.new_message()))

  def test_plan_snapshot(self):
    lp = log.LongitudinalPlan.new_message(
      hasLead=True, fcw=False, longitudinalPlanSource="lead0", aTarget=-0.52,
      shouldStop=False, allowThrottle=False, allowBrake=True, accelBoost=0.1,
      accels=[0.1, -0.2], speeds=[20.0, 19.8], jerks=[-0.1, -0.1], processingDelay=0.012,
    )
    lpsp = custom.LongitudinalPlanSP.new_message(
      longitudinalPlanSource="speedLimitAssist", vTarget=24.0, aTarget=-0.3,
      smartCruiseControl={"vision": {"state": "entering", "enabled": True, "active": True,
                                    "vTarget": 18.0, "aTarget": -0.5,
                                    "currentLateralAccel": 1.2, "maxPredictedLateralAccel": 2.5},
                          "map": {"state": "enabled"}},
      speedLimit={"resolver": {"speedLimit": 25.0, "distToSpeedLimit": 300.0, "source": "map",
                               "speedLimitOffset": 5.0, "speedLimitFinal": 30.0, "speedLimitValid": True},
                  "assist": {"state": "adapting", "enabled": True, "active": True,
                             "vTarget": 25.0, "aTarget": -0.8}},
      e2eAlerts={"greenLightAlert": True},
    )
    lmp = log.LateralManeuverPlan.new_message(desiredCurvature=0.01234)
    d = plan_snapshot(lp, lpsp, lmp)
    assert d["hasLead"] is True and d["source"] == "lead0"
    assert d["aTarget"] == -0.52 and d["allowBrake"] is True
    assert d["accels"] == [0.1, -0.2] and d["speeds"] == [20.0, 19.8] and d["jerks"] == [-0.1, -0.1]
    assert d["desiredCurvature"] == 0.01234
    sp = d["sp"]
    assert sp["source"] == "speedLimitAssist" and sp["vTarget"] == 24.0
    assert sp["sccVision"]["state"] == "entering" and sp["sccVision"]["maxPredictedLateralAccel"] == 2.5
    assert sp["sccMap"]["state"] == "enabled"
    assert sp["speedLimit"]["speed"] == 25.0 and sp["speedLimit"]["source"] == "map"
    assert sp["speedLimit"]["final"] == 30.0 and sp["speedLimit"]["assistState"] == "adapting"
    assert sp["e2eAlerts"] == {"greenLight": True, "leadDepart": False}
    json.dumps(plan_snapshot(log.LongitudinalPlan.new_message(),
                             custom.LongitudinalPlanSP.new_message(),
                             log.LateralManeuverPlan.new_message()))


class TestLocGpsMapSnapshots:
  def test_loc_snapshot(self):
    llk = log.LiveLocationKalman.new_message(
      status="valid", unixTimestampMillis=1791472951467, gpsWeek=2380, gpsTimeOfWeek=123.45,
      inputsOK=True, gpsOK=True, sensorsOK=True, deviceStable=True,
      timeSinceReset=12.3, timeToFirstFix=1.5,
      positionGeodetic={"value": [31.2345678, 121.4567890, 10.0], "std": [1.0, 1.0, 2.0], "valid": True},
      velocityNED={"value": [10.0, 0.1, 0.0], "std": [0.1, 0.1, 0.1], "valid": True},
      orientationNED={"value": [0.0, 0.0, 1.57], "std": [0.01, 0.01, 0.02], "valid": True},
    )
    d = loc_snapshot(llk)
    assert d["status"] == "valid" and d["unixTimestampMillis"] == 1791472951467
    assert d["posGeodetic"]["value"] == [31.2345678, 121.456789, 10.0]
    assert d["posGeodetic"]["valid"] is True
    assert d["velNED"]["value"] == [10.0, 0.1, 0.0]
    assert d["orientationNED"]["value"] == [0.0, 0.0, 1.57]
    assert d["gpsOK"] is True and d["timeToFirstFix"] == 1.5
    json.dumps(loc_snapshot(log.LiveLocationKalman.new_message()))  # 全默认可读

  def test_gps_snapshot(self):
    g = log.GpsLocationData.new_message(
      latitude=31.2345678, longitude=121.4567890, altitude=10.5, speed=10.2, bearingDeg=90.5,
      horizontalAccuracy=2.0, verticalAccuracy=4.0, bearingAccuracyDeg=1.0, speedAccuracy=0.5,
      unixTimestampMillis=1791472951000, source="ublox", vNED=[10.2, 0.0, 0.0],
      hasFix=True, satelliteCount=12,
    )
    d = gps_snapshot(g)
    assert d["latitude"] == 31.2345678 and d["longitude"] == 121.456789
    assert d["speed"] == 10.2 and d["bearingDeg"] == 90.5
    assert d["source"] == "ublox" and d["hasFix"] is True and d["satelliteCount"] == 12
    assert d["vNED"] == [10.2, 0.0, 0.0]
    json.dumps(gps_snapshot(log.GpsLocationData.new_message()))

  def test_navi_gps_snapshot(self):
    cn = custom.CarrotNaviState.new_message(vehicle={
      "meta": {"present": True, "sequence": 417, "sourceTimestampMillis": 1795885157026},
      "latitude": 22.54310347, "longitude": 113.9018959, "headingDeg": 359.64,
      "speedKph": 61.2, "roadName": "滨海大道", "virtualGps": False,
    })
    d = navi_gps_snapshot(cn)
    assert d["sequence"] == 417 and d["sourceTimestampMillis"] == 1795885157026
    assert d["latitude"] == 22.5431035 and d["longitude"] == 113.9018959  # lat 源 8 位小数被 round 7 收拢
    assert d["headingDeg"] == 359.6 and d["speedKph"] == 61.2
    assert d["roadName"] == "滨海大道" and d["virtualGps"] is False
    json.dumps(navi_gps_snapshot(custom.CarrotNaviState.new_message()))  # 全默认可读

  def test_map_snapshot(self):
    lmd = custom.LiveMapDataSP.new_message(
      speedLimitValid=True, speedLimit=25.0, speedLimitAheadValid=True, speedLimitAhead=30.0,
      speedLimitAheadDistance=500.5, roadName="G4 京港澳高速")
    d = map_snapshot(lmd)
    assert d["speedLimitValid"] is True and d["speedLimit"] == 25.0
    assert d["speedLimitAhead"] == 30.0 and d["speedLimitAheadDistance"] == 500.5
    assert d["roadName"] == "G4 京港澳高速"
    json.dumps(map_snapshot(custom.LiveMapDataSP.new_message()))


class TestModelSnapshots:
  def test_model_snapshot(self):
    m = log.ModelDataV2.new_message(
      frameId=100, frameDropPerc=0.0, modelExecutionTime=0.008, big=True, confidence="green",
      meta={"engagedProb": 0.95, "hardBrakePredicted": False,
            "laneChangeState": "laneChangeStarting", "laneChangeDirection": "left"},
      action={"desiredCurvature": 0.01234, "desiredAcceleration": -0.2, "shouldStop": False},
      laneLineProbs=[0.9, 0.8, 0.7, 0.6], laneLineStds=[0.1, 0.2, 0.2, 0.3],
      leadsV3=[{"prob": 0.92, "probTime": 0.0, "t": [0.0, 0.1], "x": [30.5, 31.0],
                "y": [-1.2, -1.2], "v": [25.0, 25.1], "a": [-1.0, -1.0]}],
    )
    msp = custom.ModelDataV2SP.new_message(
      laneTurnDirection="turnLeft", leftLaneChangeEdgeBlock=False, rightLaneChangeEdgeBlock=True,
      modelCurvature=0.012, blendfulCurvature=0.013, blendfulTrust=0.8,
      blendfulGoingAround=False, blendfulLeftProb=0.9, blendfulRightProb=0.1, blendfulLaneWidth=3.5)
    d = model_snapshot(m, msp)
    assert d["frameId"] == 100 and d["big"] is True and d["confidence"] == "green"
    assert d["engagedProb"] == 0.95 and d["hardBrakePredicted"] is False
    assert d["laneChangeState"] == "laneChangeStarting" and d["laneChangeDirection"] == "left"
    assert d["action"] == {"desiredCurvature": 0.01234, "desiredAcceleration": -0.2, "shouldStop": False}
    assert d["laneLineProbs"] == [0.9, 0.8, 0.7, 0.6]
    # leads 只留 t=0 首采样
    assert d["leads"] == [{"prob": 0.92, "probTime": 0.0, "t": 0.0, "x": 30.5, "y": -1.2, "v": 25.0, "a": -1.0}]
    assert d["sp"]["laneTurnDirection"] == "turnLeft" and d["sp"]["rightLaneChangeEdgeBlock"] is True
    assert d["sp"]["modelCurvature"] == 0.012 and d["sp"]["blendfulTrust"] == 0.8
    json.dumps(model_snapshot(log.ModelDataV2.new_message(), custom.ModelDataV2SP.new_message()))

  def test_dmodel_snapshot(self):
    dm = log.DrivingModelData.new_message(
      frameId=200, modelExecutionTime=0.007, big=False,
      action={"desiredCurvature": 0.01, "desiredAcceleration": 0.0, "shouldStop": False},
      laneLineMeta={"leftY": -1.8, "rightY": 1.9, "leftProb": 0.92, "rightProb": 0.88},
      meta={"laneChangeState": "off"},
      path={"xCoefficients": [0.0, 0.0, 0.0, 0.0], "yCoefficients": [0.1, 0.2, 0.3, 0.4],
            "zCoefficients": [0.0, 0.0, 0.0, 0.0]},
    )
    d = dmodel_snapshot(dm)
    assert d["frameId"] == 200 and d["big"] is False
    assert d["laneLineMeta"] == {"leftY": -1.8, "rightY": 1.9, "leftProb": 0.92, "rightProb": 0.88}
    assert d["laneChangeState"] == "off"
    assert d["path"]["y"] == [0.1, 0.2, 0.3, 0.4]
    assert d["action"]["desiredCurvature"] == 0.01
    json.dumps(dmodel_snapshot(log.DrivingModelData.new_message()))

  def test_odom_snapshot(self):
    co = log.CameraOdometry.new_message(
      frameId=300, trans=[10.2, 0.1, 0.0], rot=[0.0, 0.0, 0.012],
      transStd=[0.1, 0.1, 0.1], rotStd=[0.01, 0.01, 0.01],
      wideFromDeviceEuler=[0.0, 0.0, 0.01], wideFromDeviceEulerStd=[0.01, 0.01, 0.01])
    d = odom_snapshot(co)
    assert d["frameId"] == 300
    assert d["trans"] == [10.2, 0.1, 0.0] and d["rot"] == [0.0, 0.0, 0.012]
    assert d["transStd"] == [0.1, 0.1, 0.1]
    json.dumps(odom_snapshot(log.CameraOdometry.new_message()))


class TestCalibParamsSnapshots:
  def test_calib_snapshot(self):
    ec = log.ExtrinsicsCalibration.new_message(
      calStatus="calibrated", calPerc=100, calCycle=5, validBlocks=20,
      rpyCalib=[0.0, -0.02, 0.123], rpyCalibSpread=[0.001, 0.001, 0.002],
      height=[0.5], wideFromDeviceEuler=[0.0, 0.0, 0.01],
      extrinsicMatrix=[1.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 1.0])
    d = calib_snapshot(ec)
    assert d["status"] == "calibrated" and d["calPerc"] == 100 and d["validBlocks"] == 20
    assert d["rpyCalib"] == [0.0, -0.02, 0.123]
    assert d["extrinsicMatrix"][0] == 1.0 and len(d["extrinsicMatrix"]) == 9
    json.dumps(calib_snapshot(log.ExtrinsicsCalibration.new_message()))

  def test_params_snapshot(self):
    ltp = log.LateralTorqueParameters.new_message(
      valid=True, useParams=True, calPerc=80,
      latAccelFactorRaw=8.5, latAccelOffsetRaw=0.1, frictionCoefficientRaw=0.06,
      latAccelFactorFiltered=8.4, latAccelOffsetFiltered=0.12, frictionCoefficientFiltered=0.07)
    ld = log.LateralDelay.new_message(lateralDelay=0.24, lateralDelayEstimate=0.25,
                                      lateralDelayEstimateStd=0.01, validBlocks=15,
                                      status="estimated")
    vp = log.VehicleParameters.new_message(valid=True, steerRatio=15.2, steerRatioValid=True,
                                           stiffnessFactor=1.05, stiffnessFactorValid=True,
                                           angleOffsetDeg=0.1, angleOffsetAverageDeg=0.05,
                                           angleOffsetAverageValid=True, roll=0.001)
    d = params_snapshot(ltp, ld, vp)
    assert d["latTorque"]["latAccelFactorFiltered"] == 8.4 and d["latTorque"]["useParams"] is True
    assert d["lateralDelay"] == {"lateralDelay": 0.24, "estimate": 0.25, "estimateStd": 0.01,
                                 "validBlocks": 15, "status": "estimated"}
    assert d["vehicle"]["steerRatio"] == 15.2 and d["vehicle"]["stiffnessFactor"] == 1.05
    assert d["vehicle"]["angleOffsetAverageDeg"] == 0.05 and d["vehicle"]["roll"] == 0.001
    json.dumps(params_snapshot(log.LateralTorqueParameters.new_message(),
                               log.LateralDelay.new_message(),
                               log.VehicleParameters.new_message()))


class TestPushTick:
  # add-mate-toggle D2/D3：每轮刷 Hub flag + 翻转时 emit pushState（首轮静默——状态由 hello 给出）
  def test_tick_sets_flag_and_detects_flip(self):
    received: list[tuple] = []
    flags: list[bool] = []
    poller = MatePoller(emit=lambda kind, data: received.append((kind, data)), set_push=flags.append)

    assert poller._push_tick(False) is False
    assert flags == [False] and received == []  # 首轮不通知

    assert poller._push_tick(True) is True
    assert flags == [False, True] and received == [("pushState", {"enabled": True})]

    assert poller._push_tick(True) is False
    assert len(flags) == 3 and len(received) == 1  # 无翻转不发

  def test_tick_without_set_push_still_tracks(self):
    poller = MatePoller(emit=lambda kind, data: None)
    assert poller._push_tick(True) is False
    assert poller._push_tick(False) is True  # set_push=None 时仍追踪 prev（纯 API 模式无副作用）


# ---------------- 节拍架构（optimize-mate-poller-cpu） ----------------

class FakePoller:
  """msgq Poller 替身：按序返回预设 ready-socket 组，用尽后恒空。"""

  def __init__(self):
    self.rounds = []
    self.calls = 0

  def poll(self, timeout):
    self.calls += 1
    return self.rounds.pop(0) if self.rounds else []


class TickSM:
  """MatePoller._wait_tick/_pass/_drain 路径所需的 SubMaster 替身，update_msgs 镜像真实
  语义（整体重置 updated、单槽最新值、valid/logMonoTime 记录）。inbox 按 service 提供
  预置 Event 消息队列，配合 stub_recv 驱动 _drain。"""

  def __init__(self, inbox=None, **messages):
    base = {"carState": car.CarState.new_message(),
            "selfdriveState": selfdrive_state(),
            "selfdriveStateSP": custom.SelfdriveStateSP.new_message(),
            "carrotMan": custom.CarrotMan.new_message(),
            "onroadEvents": log.OnroadEvent.new_message()}
    base.update(messages)
    self._messages = base
    self.services = list(base)
    self.updated = dict.fromkeys(base, False)
    self.seen = dict.fromkeys(base, False)
    self.alive = dict.fromkeys(base, True)
    self.valid = dict.fromkeys(base, True)
    self.logMonoTime = dict.fromkeys(base, 0)
    self.recv_time = dict.fromkeys(base, time.monotonic())
    self.frame = 0
    self.sock = {s: object() for s in base}
    self.poller = FakePoller()
    self._inbox = {k: list(v) for k, v in (inbox or {}).items()}
    self.update_calls = 0

  def __getitem__(self, key):
    return self._messages[key]

  def update_msgs(self, cur_time, msgs):
    self.frame += 1
    self.updated = dict.fromkeys(self.services, False)
    for msg in msgs:
      if msg is None:
        continue
      s = msg.which()
      self.seen[s] = True
      self.updated[s] = True
      self._messages[s] = getattr(msg, s)
      self.logMonoTime[s] = msg.logMonoTime
      self.valid[s] = msg.valid

  def update(self, timeout):
    self.update_calls += 1
    self.update_msgs(time.monotonic(), [])


def stub_recv(monkeypatch, sm):
  """按 sock 身份把 sm._inbox 预置消息喂给 _drain/唤醒路径"""
  from openpilot.mate import poller as poller_mod

  def _recv(sock):
    for name, q in sm._inbox.items():
      if sm.sock.get(name) is sock and q:
        return q.pop(0)
    return None
  monkeypatch.setattr(poller_mod.messaging, "recv_one_or_none", _recv)


class FakeParams:
  def get_bool(self, key, block=False):
    return False


def cs_event(buttons=None, **kwargs):
  cs = {"vEgo": 5.0, **kwargs}
  if buttons:
    cs["buttonEvents"] = buttons
  return log.Event.new_message(carState=cs)


class TestTickWait:
  def test_wait_tick_idles_to_boundary(self, monkeypatch):
    p = MatePoller(emit=lambda kind, data: None)
    sm = TickSM()
    stub_recv(monkeypatch, sm)
    t0 = time.monotonic()
    p._wait_tick(sm, t0 + 0.03)
    assert time.monotonic() - t0 >= 0.02
    assert p._acc == set()  # 无消息：updated 全重置、acc 空

  def test_button_event_shortcut_returns_early(self, monkeypatch):
    p = MatePoller(emit=lambda kind, data: None)
    sm = TickSM()
    stub_recv(monkeypatch, sm)
    ev = cs_event(buttons=[{"type": "setCruise", "pressed": True}])
    sm.poller.rounds = [[sm.sock["carState"]]]
    sm._inbox["carState"] = [ev]
    p._wait_tick(sm, time.monotonic() + 5.0)  # 远端边界：靠捷径而非超时返回
    assert "carState" in p._acc
    assert sm.seen["carState"]

  def test_non_button_wakes_do_not_break_tick(self, monkeypatch):
    p = MatePoller(emit=lambda kind, data: None)
    sm = TickSM()
    stub_recv(monkeypatch, sm)
    ev = cs_event()  # buttonEvents 空
    sm.poller.rounds = [[sm.sock["carState"]] for _ in range(10)]
    sm._inbox["carState"] = [ev] * 10
    t0 = time.monotonic()
    p._wait_tick(sm, t0 + 0.02)
    assert time.monotonic() - t0 >= 0.01  # 等满节拍，未被空帧打穿
    assert "carState" in p._acc  # 数据已入，节拍照常用


class TestPassGating:
  def _mk(self, monkeypatch):
    states, emitted = [], []
    p = MatePoller(emit=lambda kind, data: emitted.append((kind, data)),
                   set_state=lambda kind, data: states.append(kind))
    sm = TickSM()
    stub_recv(monkeypatch, sm)
    return p, sm, states, emitted

  # （_mk 带 monkeypatch 参数：_drain 走 recv 替身）

  def test_segment_rebuild_deferred_to_frame_tick(self, monkeypatch):
    # 10Hz 节拍只跑轻边缘；昂贵段重建挂 2Hz 帧点（win 跨 pass 累计）
    p, sm, states, _ = self._mk(monkeypatch)
    t = time.monotonic()
    p._acc = {"carState"}
    p._pass(sm, FakeParams(), t)
    assert "car" not in states  # 未到帧点：不重建
    assert "meta" in states  # meta 1Hz 在快路
    p._acc = set()
    p._pass(sm, FakeParams(), t + FRAME_PERIOD_S)
    assert "car" in states  # 帧点到：win 里有 carState → 重建
    for seg in ("controls", "control", "model", "plan", "loc"):
      assert seg not in states  # 无更新不重建（ts 陈旧性可判读）
    assert p._acc == set()

  def test_offroad_window_semantics(self, monkeypatch):
    # win 全空的帧点：无 frame；carrotMan 入窗后的下一帧点才出帧（协议 v4 语义保持）
    p, sm, _, emitted = self._mk(monkeypatch)
    t = time.monotonic()
    p._pass(sm, FakeParams(), t)
    p._acc = set()
    p._pass(sm, FakeParams(), t + FRAME_PERIOD_S)  # 帧点 1：win 空
    assert [k for k, _ in emitted] == []
    p._acc = {"carrotMan"}
    p._pass(sm, FakeParams(), t + FRAME_PERIOD_S + 0.01)
    p._acc = set()
    p._pass(sm, FakeParams(), t + 2 * FRAME_PERIOD_S + 0.01)  # 帧点 2
    kinds = [k for k, _ in emitted]
    assert kinds == ["frame"]
    assert "carrot" in emitted[0][1]

  def test_sound_gated_by_acc(self, monkeypatch):
    p, sm, _, emitted = self._mk(monkeypatch)
    sm._messages["selfdriveState"] = selfdrive_state(alertSound="warningImmediate")
    now = time.monotonic()
    p._acc = {"selfdriveState"}
    p._pass(sm, FakeParams(), now)
    sounds = [d for k, d in emitted if k == "sound"]
    assert sounds and sounds[0]["sound"] == "warningImmediate"


class TestRunLoopIdle:
  def test_idle_sleeps_then_wakes_and_passes(self, monkeypatch):
    from openpilot.mate import poller as poller_mod
    sm = TickSM()

    def fake_submaster(services, poll=None, **kw):
      assert poll == "carState"
      return sm

    monkeypatch.setattr(poller_mod.messaging, "SubMaster", fake_submaster)
    stub_recv(monkeypatch, sm)
    monkeypatch.setattr(poller_mod, "Params", lambda *a: FakeParams())
    wake = threading.Event()
    wake.set()  # 模拟连接触发的唤醒

    class Hub:
      wake_event = wake

      def __init__(self):
        self.asks = 0

      def has_activity(self):
        self.asks += 1
        return self.asks >= 2  # 首轮空闲，之后活跃

    hub = Hub()
    p = MatePoller(emit=lambda kind, data: None, set_state=lambda kind, data: None, hub=hub)
    passes = []

    def spy(sm_, params_, now_):
      passes.append(now_)
      if len(passes) >= 2:
        raise KeyboardInterrupt
    p._pass = spy
    try:
      p.run()
    except KeyboardInterrupt:
      pass
    assert len(passes) == 2
    assert not wake.is_set()  # 唤醒后清旗
