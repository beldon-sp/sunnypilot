import asyncio
import json

from aiohttp import WSMsgType, web
from aiohttp.test_utils import TestClient, TestServer

from openpilot.mate import server
from openpilot.mate.server import ALL_KINDS, PROTOCOL_VERSION, SLOW_CLIENT_QUEUE, Hub, ws_handler


class TestHubSnapshot:
  def test_set_state_stamped(self):
    hub = Hub()
    hub.set_state("car", {"vEgo": 10.0})
    snap = hub.state_snapshot()
    assert snap["data"]["car"] == {"ts": snap["data"]["car"]["ts"], "data": {"vEgo": 10.0}}
    assert snap["data"]["car"]["ts"] > 1_700_000_000  # unix 墙钟秒
    json.dumps(snap)

  def test_emit_updates_state_for_state_kinds_only(self):
    hub = Hub()  # loop 未绑定：emit 只落快照/补发，不广播
    hub.emit("opstate", {"state": "enabled", "enabled": True, "active": True, "engageable": True})
    hub.emit("button", {"button": "setCruise", "pressed": True})
    snap = hub.state_snapshot()
    assert snap["data"]["opstate"]["data"]["state"] == "enabled"
    assert "button" not in snap["data"]  # 边沿瞬时事件不进快照

  def test_frame_kind_and_v5_whitelist(self):
      # v3：navi 移除（回声——输入即客户端上行数据）；frame 为周期状态帧，
      # kind 本身不进快照也不补发（car/radar 段由 poller 显式喂快照）
      # v4：frame 增加 carrot 段（carrotMan 遥测），kind 白名单不变
      # v5：/state 与 WS snapshot 扩展 18 个纯快照段，kind 白名单仍不变
      # v6：新增 confirm kind（命令确认闭环 broadcast），其余 kind 集不变
      hub = Hub()
      hub.emit("frame", {"car": {"vEgo": 10.0}, "radar": {"leadOne": {"status": False}}})
      snap = hub.state_snapshot()
      assert "frame" not in snap["data"]
      assert hub.replay_snapshot() == []
      assert "navi" not in ALL_KINDS and "frame" in ALL_KINDS
      assert PROTOCOL_VERSION == 6
      assert "confirm" in ALL_KINDS
      assert set(ALL_KINDS) == {"events", "opstate", "button", "sound", "frame", "confirm"}

  def test_frame_reaches_only_subscribed_clients(self):
    hub = Hub()
    hub.push_enabled = True  # 广播行为测试：显式开推送闸（add-mate-toggle 默认关）
    loop = asyncio.new_event_loop()
    hub.loop = loop
    try:
      q_all = hub.add_client(ALL_KINDS)
      q_other = hub.add_client(("events",))  # 未订 frame 的客户端收不到 frame
      hub.emit("frame", {"car": {"vEgo": 1.0}})
      hub.emit("events", {"added": [], "removed": [], "active": []})
      for _ in range(2):
        loop.run_until_complete(asyncio.sleep(0))
      assert q_other.get_nowait()[0] == "events"  # 只收到其订阅的 events
      assert q_other.empty()
      kinds = [q_all.get_nowait()[0] for _ in range(2)]
      assert kinds == ["frame", "events"]
    finally:
      loop.close()

  def test_slow_client_drops_oldest_last_wins(self):
    # frame 是状态语义：队列满丢最旧 ≈ last-wins，最新状态总能进队
    hub = Hub()
    hub.push_enabled = True  # 同上：显式开闸
    loop = asyncio.new_event_loop()
    hub.loop = loop
    try:
      q = hub.add_client(ALL_KINDS)
      for i in range(SLOW_CLIENT_QUEUE):
        # 手动塞满队列（信封格式与 emit 输出一致）
        q.put_nowait(("frame", json.dumps({"type": "frame", "data": {"seq": i}})))
      hub.emit("frame", {"seq": SLOW_CLIENT_QUEUE})
      for _ in range(2):
        loop.run_until_complete(asyncio.sleep(0))
      assert q.qsize() == SLOW_CLIENT_QUEUE  # 不增长（不积压）
      seqs = [json.loads(q.get_nowait()[1])["data"]["seq"] for _ in range(SLOW_CLIENT_QUEUE)]
      assert seqs[0] == 1 and seqs[-1] == SLOW_CLIENT_QUEUE  # 最旧 seq=0 被丢
    finally:
      loop.close()

  def test_replay_follows_events_and_sound(self):
    hub = Hub()
    hub.emit("events", {"added": ["doorOpen"], "removed": [], "active": [{"name": "doorOpen"}]})
    assert len(hub.replay_snapshot()) == 1
    hub.emit("events", {"added": [], "removed": ["doorOpen"], "active": []})
    assert hub.replay_snapshot() == []  # 告警清空后不再补发
    assert hub.state_snapshot()["data"]["events"]["data"]["active"] == []  # 但快照保留空态

    hub.emit("sound", {"sound": "stopStop", "file": "audio_stopstop.wav", "loop": True,
                       "alertText1": "", "alertText2": ""})
    assert len(hub.replay_snapshot()) == 1
    hub.emit("sound", {"sound": "none", "file": None, "loop": False, "alertText1": "", "alertText2": ""})
    assert hub.replay_snapshot() == []


class FakeGateParams:
  """onroad 门控的 Params 替身（mate-poller-efficiency D5：权威源=IsOffroad param）"""

  def __init__(self, value, raises=False):
    self.value = value
    self.raises = raises

  def get(self, key):
    if self.raises:
      raise RuntimeError("params unreadable")
    return self.value


class TestHubServiceState:
  def test_poller_age(self):
    hub = Hub()
    assert hub.poller_age() is None  # meta 未写入 = poller 没跑过
    hub.set_state("meta", {"frame": 7})
    age = hub.poller_age()
    assert age is not None and age < 1.0

  def test_onroad_reads_is_offroad_param(self, monkeypatch):
    # v6.5.1 起 onroad 权威源 = IsOffroad param（每次新建句柄，monkeypatch server.Params）
    hub = Hub()
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams(None))
    assert hub.onroad() is None  # 台架无 param 文件 = 未知（门控按 503 拒）
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams(b"1"))
    assert hub.onroad() is False
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams(b"0"))
    assert hub.onroad() is True
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams("junk"))
    assert hub.onroad() is None

  def test_status_sections_snapshot_only(self):
    hub = Hub()
    hub.set_state("services", {"carState": {"seen": False}})
    hub.set_state("panda", {"count": 0, "pandas": []})
    hub.set_state("radar", {"leadOne": {"status": False}})  # poller 显式喂的新段
    assert hub.replay_snapshot() == []  # 状态段只进 /state，不广播不补发
    snap = hub.state_snapshot()
    assert snap["data"]["services"]["data"]["carState"] == {"seen": False}
    assert snap["data"]["panda"]["data"] == {"count": 0, "pandas": []}
    assert snap["data"]["radar"]["data"]["leadOne"]["status"] is False

  def test_onroad_param_unreadable_returns_unknown(self, monkeypatch):
    # 门控对"读不到"的口径不变：宁可 503 拒也不放行（v6.1 审查③语义迁移到 param 源）
    hub = Hub()
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams(b"0", raises=True))
    assert hub.onroad() is None

  def test_onroad_independent_of_poller_liveness(self, monkeypatch):
    # 空闲模式硬前提：poller 长眠（meta 永旧）时 onroad 仍判读正常
    hub = Hub()
    monkeypatch.setattr(server, "Params", lambda: FakeGateParams(b"1"))
    hub.set_state("meta", {"frame": 1, "onroad": False})
    hub.snapshot["meta"]["ts"] = server.wallclock() - 3600  # 模拟睡眠 1 小时
    assert hub.onroad() is False  # 不再 None——门控 503 锁死问题已消除


class TestHubIdle:
  def test_activity_hysteresis(self):
    import time as _time
    hub = Hub()
    assert not hub.has_activity()  # 从未有客户端 → 启动即空闲
    q = hub.add_client(server.ALL_KINDS)
    assert hub.has_activity() and hub.wake_event.is_set()  # 连接置唤醒
    hub.remove_client(q)
    assert hub.has_activity()  # 断开后迟滞窗内仍活跃（吸收重连抖动）
    hub._last_client_t = _time.monotonic() - server.IDLE_HOLD_S - 1
    assert not hub.has_activity()

  def test_add_client_wakes_poller(self):
    hub = Hub()
    hub.wake_event.clear()
    hub.add_client(server.ALL_KINDS)
    assert hub.wake_event.wait(timeout=0)  # 空闲中连接必须即时唤醒

  def test_health_activity_state(self):
    hub = Hub()
    assert hub.activity_state() == "idle"  # 无客户端 = 正常待机，非故障
    q = hub.add_client(server.ALL_KINDS)
    assert hub.activity_state() == "stale"  # 有客户端但 meta 从未写入 = pass 停滞
    hub.set_state("meta", {"frame": 1})
    assert hub.activity_state() == "active"
    hub.snapshot["meta"]["ts"] = server.wallclock() - (server.POLLER_STALE_S + 0.5)
    assert hub.activity_state() == "stale"  # 心跳停滞 = 真故障


class TestWsAuth:
  def test_auth_failure_sends_error_frame_then_closes(self, monkeypatch):
    # v3：WS 鉴权失败不再抛 HTTP 401，而是完成升级 → error 帧 → 关闭
    # （carrotmate 的 AuthFailed 分支按消息语义处理）
    monkeypatch.setattr(server, "read_token", lambda: "secret")

    async def run():
      app = web.Application()
      app.add_routes([web.get("/ws", ws_handler)])
      client = TestClient(TestServer(app))
      await client.start_server()
      try:
        ws = await client.ws_connect("/ws?token=wrong")
        msg = json.loads((await ws.receive()).data)
        assert msg == {"type": "error", "data": {"msg": "invalid token"}}
        assert (await ws.receive()).type == WSMsgType.CLOSE
      finally:
        await client.close()

    loop = asyncio.new_event_loop()
    try:
      loop.run_until_complete(run())
    finally:
      loop.close()


class TestPushGate:
  def test_frame_blocked_when_push_off(self):
    # add-mate-toggle D2：gate 关 = 广播全停，但 set_state 快照照写
    hub = Hub()
    assert hub.push_enabled is False  # 默认关（与 MatePushEnabled 默认 "0" 对齐）
    loop = asyncio.new_event_loop()
    hub.loop = loop
    try:
      q = hub.add_client(ALL_KINDS)
      hub.emit("frame", {"car": {"vEgo": 1.0}})
      hub.emit("opstate", {"state": "disabled", "enabled": False, "active": False, "engageable": True})
      for _ in range(2):
        loop.run_until_complete(asyncio.sleep(0))
      assert q.empty()
      assert hub.state_snapshot()["data"]["opstate"]["data"]["state"] == "disabled"
    finally:
      loop.close()

  def test_push_state_always_reaches(self):
    # pushState 恒通：绕过推送 gate 与 kinds 订阅过滤（否则"关推送"的确认包自己发不出）
    hub = Hub()
    loop = asyncio.new_event_loop()
    hub.loop = loop
    try:
      q = hub.add_client(("events",))  # 未订 pushState 的客户端也须收到
      hub.emit("pushState", {"enabled": True})
      for _ in range(2):
        loop.run_until_complete(asyncio.sleep(0))
      kind, payload = q.get_nowait()
      assert kind == "pushState" and json.loads(payload)["data"]["enabled"] is True
    finally:
      loop.close()

  def test_gate_flip_resumes_delivery(self):
    hub = Hub()
    loop = asyncio.new_event_loop()
    hub.loop = loop
    try:
      q = hub.add_client(ALL_KINDS)
      hub.emit("frame", {"seq": 1})
      loop.run_until_complete(asyncio.sleep(0))
      assert q.empty()
      hub.set_push(True)
      hub.emit("frame", {"seq": 2})
      loop.run_until_complete(asyncio.sleep(0))
      kind, payload = q.get_nowait()
      assert kind == "frame" and json.loads(payload)["data"]["seq"] == 2
    finally:
      loop.close()


class TestWsHelloPush:
  def test_hello_contains_push_state(self):
    async def run():
      app = web.Application()
      app.add_routes([web.get("/ws", ws_handler)])
      client = TestClient(TestServer(app))
      await client.start_server()
      prev = server.hub.push_enabled
      server.hub.push_enabled = True
      try:
        ws = await client.ws_connect("/ws")
        msg = json.loads((await ws.receive()).data)
        assert msg["type"] == "hello" and msg["data"]["push"] is True
        await ws.close()
      finally:
        server.hub.push_enabled = prev
        await client.close()

    loop = asyncio.new_event_loop()
    try:
      loop.run_until_complete(run())
    finally:
      loop.close()
