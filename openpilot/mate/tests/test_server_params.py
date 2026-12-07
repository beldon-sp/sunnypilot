"""mate server params 读写端点测试（#6 双向控制）。

- 读：白名单内 key 回 BOOL→布尔 / INT→整数；白名单外 403
- 写：类型归一（bool/int）+ 距离参数界限（0..2000）；白名单外 403；
  MateToken 设了 token 必须验（401）
- 响应形状对齐 CarrotPilot 7000 carrot_server 契约（carrotmate 端同一解析）

环境无 pytest-asyncio/anyio 插件，async 测试体经 asyncio.run() 同步包装。
"""
import asyncio

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from openpilot.common.params import Params
from openpilot.mate import server


def _app() -> web.Application:
  app = web.Application()
  app.add_routes([
    web.get("/params", server.params_read_handler),
    web.get("/params/schema", server.params_schema_handler),
    web.post("/param_set", server.param_set_handler),
    web.get("/health", server.health_handler),
  ])
  return app


@pytest.fixture
def params_dir(tmp_path):
  p = Params(str(tmp_path))
  original = server.Params
  server.Params = lambda: p
  yield p
  server.Params = original


async def _client() -> TestClient:
  client = TestClient(TestServer(_app()))
  await client.start_server()
  return client


def _run(coro):
  return asyncio.run(coro)


class TestParamsRead:
  def test_read_bool_and_int(self, params_dir):
    params_dir.put("NaviGuidedLaneChangeEnabled", True, block=True)
    params_dir.put("NaviLaneChangeTurnDistance", 400, block=True)

    async def body():
      client = await _client()
      try:
        resp = await client.get("/params", params={"names": "NaviGuidedLaneChangeEnabled,NaviLaneChangeTurnDistance"})
        assert resp.status == 200
        data = await resp.json()
        assert data["ok"] is True
        assert data["values"]["NaviGuidedLaneChangeEnabled"] is True
        assert data["values"]["NaviLaneChangeTurnDistance"] == 400
      finally:
        await client.close()

    _run(body())

  def test_read_missing_key_returns_default(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.get("/params", params={"names": "NaviLaneChangeSignalDistance"})
        data = await resp.json()
        # 未写过 → 走 Params 默认值链（150）或 None，均为合法响应
        assert data["ok"] is True
        assert data["values"]["NaviLaneChangeSignalDistance"] in (150, None)
      finally:
        await client.close()

    _run(body())

  def test_read_whitelist_rejected(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.get("/params", params={"names": "DongleId"})
        assert resp.status == 403
      finally:
        await client.close()

    _run(body())

  def test_read_missing_names_400(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.get("/params")
        assert resp.status == 400
      finally:
        await client.close()

    _run(body())


class TestParamSet:
  def test_set_bool(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "NaviGuidedLaneChangeEnabled", "value": True})
        assert resp.status == 200
        data = await resp.json()
        assert data["ok"] is True
        assert data["value"] is True
        assert params_dir.get_bool("NaviGuidedLaneChangeEnabled") is True
      finally:
        await client.close()

    _run(body())

  def test_set_int_clamps_range(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "NaviLaneChangeTurnDistance", "value": 5000})
        assert resp.status == 400
        resp = await client.post("/param_set", json={"name": "NaviLaneChangeTurnDistance", "value": 250})
        data = await resp.json()
        assert data["ok"] is True and data["value"] == 250
      finally:
        await client.close()

    _run(body())

  def test_set_type_mismatch_400(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "NaviGuidedLaneChangeEnabled", "value": 3})
        assert resp.status == 400
      finally:
        await client.close()

    _run(body())

  def test_set_mate_push_enabled(self, params_dir):
    # add-mate-toggle 4.2：推送闸对手机开放（offroad_only=False，驾驶中也可拨）
    async def go():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "MatePushEnabled", "value": True})
        assert resp.status == 200
        body = await resp.json()
        assert body["ok"] and body["value"] is True
      finally:
        await client.close()
    _run(go())

  def test_set_mate_enabled_rejected(self, params_dir):
    # 进程总闸有意不进白名单——设备端保留（spec: 手机无法远程开关服务）
    async def go():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "MateEnabled", "value": True})
        assert resp.status == 403
      finally:
        await client.close()
    _run(go())

  def test_set_whitelist_rejected(self, params_dir):
    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "DongleId", "value": "x"})
        assert resp.status == 403
      finally:
        await client.close()

    _run(body())

  def test_set_requires_token_when_set(self, params_dir, monkeypatch):
    monkeypatch.setattr(server, "read_token", lambda: "secret")

    async def body():
      client = await _client()
      try:
        body_json = {"name": "CarrotRouteCurvatureEnabled", "value": True}
        resp = await client.post("/param_set", json=body_json)
        assert resp.status == 401
        resp = await client.post("/param_set", json=body_json, params={"token": "secret"})
        assert resp.status == 200
        assert (await resp.json())["value"] is True
      finally:
        await client.close()

    _run(body())


class TestWhitelistShape:
  def test_whitelist_covers_carrot_params(self):
    # 本批 1-7 号功能涉及的全部 param 都必须在白名单内（防止端到端断链）
    for key in ("NaviGuidedLaneChangeEnabled", "NaviLaneChangeDirectionEnabled",
                "NaviLaneChangeTurnDistance", "NaviLaneChangeCrossroadDistance",
                "NaviLaneChangeSignalDistance", "NaviLaneChangeDirectionDistance",
                "CarrotRouteCurvatureEnabled", "ExperimentalMode"):
      assert key in server.PARAMS_WHITELIST

  def test_whitelist_covers_v6_control_params(self):
    # v6 控车相关扩容：全部存在且标注 offroad_only
    for key in ("AutoLaneChangeTimer", "AutoLaneChangeBsmDelay", "LaneTurnDesire",
                "LaneTurnValue", "Mads", "MadsMainCruiseAllowed", "MadsSteeringMode",
                "MadsUnifiedEngagementMode", "LongitudinalPersonality", "SpeedLimitMode",
                "SmartCruiseControlMap", "SmartCruiseControlVision",
                "IntelligentCruiseButtonManagement"):
      spec = server.PARAMS_WHITELIST[key]
      assert spec.kind in ("bool", "int", "float")
      assert spec.offroad_only is True, f"{key} 必须标注 offroad_only"

  def test_v5_keys_remain_anytime_writable(self):
    # 兼容既有客户端：v5 8 键不得改为 offroad_only
    for key in ("NaviGuidedLaneChangeEnabled", "NaviLaneChangeDirectionEnabled",
                "NaviLaneChangeTurnDistance", "NaviLaneChangeCrossroadDistance",
                "NaviLaneChangeSignalDistance", "NaviLaneChangeDirectionDistance",
                "CarrotRouteCurvatureEnabled", "ExperimentalMode"):
      assert server.PARAMS_WHITELIST[key].offroad_only is False

  def test_no_other_params_leak(self):
    # 防扩散：白名单严格收敛，不得混入无关 key
    assert "MateToken" not in server.PARAMS_WHITELIST
    assert "MateEnabled" not in server.PARAMS_WHITELIST  # 进程总闸留设备端（信任边界，D4）
    assert len(server.PARAMS_WHITELIST) == 24  # 21 既有键 + IsLiveStreaming + UiMirrorEnabled + MatePushEnabled

  def test_no_credential_like_keys(self):
    # 凭据类键永远不得进入白名单（写通道只对控行为）
    for key in ("MateToken", "AccessToken", "GithubSshKeys", "SecOCKey", "DongleId"):
      assert key not in server.PARAMS_WHITELIST


class TestOffroadOnlyGate:
  """v6 offroad_only 门控：onroad 拒写 409，状态未知拒写 503，offroad 放行。"""

  def _patch_onroad(self, monkeypatch, value):
    class _HubStub:
      def onroad(self):
        return value
    monkeypatch.setattr(server, "hub", _HubStub())

  def test_control_param_rejected_onroad(self, params_dir, monkeypatch):
    self._patch_onroad(monkeypatch, True)

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "AutoLaneChangeTimer", "value": 1})
        assert resp.status == 409
        assert params_dir.get("AutoLaneChangeTimer") is None
        # v5 既有键不受影响
        resp = await client.post("/param_set", json={"name": "ExperimentalMode", "value": True})
        assert resp.status == 200
      finally:
        await client.close()

    _run(body())

  def test_control_param_rejected_when_state_unknown(self, params_dir, monkeypatch):
    self._patch_onroad(monkeypatch, None)

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "Mads", "value": False})
        assert resp.status == 503
        assert params_dir.get("Mads") is None
      finally:
        await client.close()

    _run(body())

  def test_control_param_allowed_offroad(self, params_dir, monkeypatch):
    self._patch_onroad(monkeypatch, False)

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "AutoLaneChangeTimer", "value": 1})
        assert resp.status == 200
        assert params_dir.get("AutoLaneChangeTimer") == 1
      finally:
        await client.close()

    _run(body())

  def test_gate_reads_param_not_poller_meta(self, params_dir, monkeypatch):
    # 空闲模式硬前提（D5）：poller 从未跑过（meta 缺失=旧实现必 503）时，
    # 门控经 IsOffroad param 直读仍放行；/health 报 idle 且 ok
    from openpilot.mate.server import Hub

    # params_dir fixture 已把 server.Params 指到 tmp 目录，写入 IsOffroad=1 即可驱动门控
    params_dir.put_bool("IsOffroad", True)
    hub = Hub()
    monkeypatch.setattr(server, "hub", hub)

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "Mads", "value": False})
        assert resp.status == 200
        resp = await client.get("/health")
        assert resp.status == 200
        data = await resp.json()
        assert data["state"] == "idle" and data["ok"] is True
        assert data["onroad"] is False
      finally:
        await client.close()

    _run(body())


class TestFloatParams:
  def test_float_roundtrip(self, params_dir, monkeypatch):
    class _HubStub:
      def onroad(self):
        return False
    monkeypatch.setattr(server, "hub", _HubStub())

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "LaneTurnValue", "value": 25.5})
        assert resp.status == 200
        data = await resp.json()
        assert data["value"] == 25.5
        resp = await client.get("/params", params={"names": "LaneTurnValue"})
        assert (await resp.json())["values"]["LaneTurnValue"] == 25.5
        # 越界拒写
        resp = await client.post("/param_set", json={"name": "LaneTurnValue", "value": 500})
        assert resp.status == 400
        # bool 冒充 float 拒写
        resp = await client.post("/param_set", json={"name": "LaneTurnValue", "value": True})
        assert resp.status == 400
      finally:
        await client.close()

    _run(body())


class TestIntRangeV6:
  def test_alc_timer_range(self, params_dir, monkeypatch):
    class _HubStub:
      def onroad(self):
        return False
    monkeypatch.setattr(server, "hub", _HubStub())

    async def body():
      client = await _client()
      try:
        resp = await client.post("/param_set", json={"name": "AutoLaneChangeTimer", "value": -1})
        assert resp.status == 200
        resp = await client.post("/param_set", json={"name": "AutoLaneChangeTimer", "value": 5})
        assert resp.status == 200
        resp = await client.post("/param_set", json={"name": "AutoLaneChangeTimer", "value": 6})
        assert resp.status == 400
      finally:
        await client.close()

    _run(body())


class TestWhitelistSchema:
  """v6.1 W4 schema 化元测试：白名单本身的结构完整性。"""

  def test_spec_integrity(self):
    assert len(server.PARAMS_WHITELIST) == 24  # 21 既有键 + IsLiveStreaming + UiMirrorEnabled + MatePushEnabled
    for name, spec in server.PARAMS_WHITELIST.items():
      assert spec.kind in ("bool", "int", "float"), name
      assert spec.group in server.PARAM_GROUPS, name
      assert spec.desc, f"{name} 缺 desc（UI 行内说明用）"
      if spec.lo is not None and spec.hi is not None:
        assert spec.lo <= spec.hi, name
    # 控车键必须 offroad_only（controls-safety 门禁不许回退）
    for name in ("AutoLaneChangeTimer", "Mads", "LongitudinalPersonality"):
      assert server.PARAMS_WHITELIST[name].offroad_only is True, name
    # 导航闸门/直播旁路键任意时刻可写
    for name in ("NaviGuidedLaneChangeEnabled", "IsLiveStreaming", "ExperimentalMode", "MatePushEnabled"):
      assert server.PARAMS_WHITELIST[name].offroad_only is False, name

  def test_groups_covered(self):
    groups = {spec.group for spec in server.PARAMS_WHITELIST.values()}
    assert groups == set(server.PARAM_GROUPS)  # 每个分组至少有一个键

  def test_schema_endpoint(self):
    async def body():
      client = await _client()
      try:
        resp = await client.get("/params/schema")
        data = await resp.json()
        assert data["ok"] is True
        assert data["groups"] == list(server.PARAM_GROUPS)
        spec = data["params"]["AutoLaneChangeTimer"]
        assert spec == {"kind": "int", "lo": -1, "hi": 5, "offroad_only": True,
                        "group": "slc", "desc": "-1=Off 0=Nudge 1=Nudgeless 2..5=0.5/1/2/3s"}
      finally:
        await client.close()

    _run(body())


if __name__ == "__main__":
  pytest.main([__file__])
