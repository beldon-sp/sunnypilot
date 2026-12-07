"""
mate — 车机事件实时推送服务（局域网）

把 poller.py 推导的边沿事件（events / opstate / button / sound）与 2Hz 周期状态帧
（frame：car/radar/carrot/road 段，喂驾驶屏连续值与道路几何）通过 WebSocket 和 SSE 推给局域网客户端。

服务定位原则：mate 只推「op 能获取、而局域网客户端无法自产」的数据；数据源在
客户端侧的数据禁止回推——v2 的 navi kind（输入即 carrotmate 上行的导航数据）
因此移除。参考实现为 cp_byd local_collector，其中 admin 管理 API 与 10Hz 周期帧
均不移植（frame 为 2Hz 状态语义）。

接口：
  GET /ws                 WebSocket（heartbeat 20s）
  GET /stream             SSE（?kinds=events,sound 可过滤）
  GET /state                 一次性状态快照（car/radar/opstate/events/sound +
                             services/panda/meta，v5 起再扩 20 个纯快照段
                             device/…/params，v6.3 增 road（随 frame 推送），
                             v6.4 增 naviGps（carrotNavi 手机定位复述），
                             见 poller.py v5 小节；不周期推流）
  GET /health             健康检查（不鉴权；ok + state=active|idle|stale 三态 + onroad）
  GET /sounds/<file.wav>  播放 sound 事件对应的音效文件（随语言目录切换）
  POST /command           v6 动作命令（白名单 + offroad_only + 敏感鉴权；需确认命令回 pending）
  POST /command/confirm   v6 确认闭环回传（approve/deny，超时默认 deny）
  POST /route_geometry    v6 carrotmate 上行高分辨率路线几何（喂曲率预览，只降不升）

WS 客户端也可发 {"type":"snapshot"} 走同一条连接拿快照。协议文档见 mate/API.md。

v6.1（当前，PROTOCOL_VERSION 保持 6 的 additive 修订，kind 集不变）：
- 安全收口：集中 _guard_offroad 门控 + confirm approve 执行前复查（被拦
  broadcast blocked_offroad 终态，修 2026-11-15 审查 ② TOCTOU）；
  Hub.onroad() 先查 poller 心跳，超 POLLER_STALE_S 视为状态未知（修审查 ③）。
- param_changes 哈希链审计（mate/param_changes.py）：/param_changes 与
  /param_changes/verify；param_api / command / device / unknown 四来源；
  漂移观察 2s 节流旁路（车机 UI/按钮直写 Params 也入账）。
- 白名单 ParamSpec schema 化：/params/schema（UI 按此渲染）；
  IsLiveStreaming 入白名单（offroad_only=False）。
- WebRTC 信令代理：/webrtc/schema + /webrtc/offer（中转 localhost:5001
  webrtcd，媒体点对点不经过 mate；require_sensitive_auth 鉴权）。
- mate UI：/ui 静态托管（mate/web/，vanilla 无构建链；web/ 缺席 = 纯 API
  模式）+ auth_middleware；/command 系响应带 X-Mate-Auth 提示头
  （token 未配置 = none，决策点 1=A）；MATE_HOST 可配绑定（默认 0.0.0.0）。

协议 v6（当前，PROTOCOL_VERSION = 6，FLAVOR = "sunnypilot"）：kind 集
events/opstate/button/sound/frame/confirm 不变（v6 新增 confirm，见下）；
hello 带 fork 标识 flavor（客户端门控主键，非本 fork 的客户端按协议不匹配处理）；
frame 含 carrot 段（carrotMan 遥测，v4 引入）；/state 与 WS snapshot 扩展 20 个
纯快照段（device/peripheral/manager/proc/backup/temp/carParams/controls/carSP/
control/plan/loc/gps/map/model/dmodel/odom/calib/params，见 poller.py v5 小节与
API.md §5.3）。v6.3（additive）：frame 新增 road 段（modelV2 道路几何栅格采样，
快照与 frame 同源同函数，见 poller.py road 小节与 API.md §5.4）。v6.4（additive）：
快照新增 naviGps 段（carrotNavi.vehicle 手机定位复述，仅供与 gps 段对照排障，
不广播不补发，present=false 时不更新——段 ts 变旧即手机无新定位）。v6.5（additive，
add-mate-toggle）：新增 pushState 广播（推送 gate 翻转通知，恒通：绕过 gate 与 kinds
过滤，不进 replay/快照）；hello.data 新增 push 字段（当前推送开关态）；MatePushEnabled
=0 时除 pushState 外广播与 mirror 全停，/state /health /param_set 不受影响。
v6.5.1（实现层，协议不变，add optimize-mate-poller-cpu）：poller 合并为 20Hz 处理节拍
（100Hz 多 topic 交错不再放大循环），carState button 边沿走即时捷径；无 WS/SSE 客户端时
poller 空闲睡眠（add_client 即时唤醒，30s 迟滞）；快照新鲜度上界=一个节拍（50ms）；
/health 增 state=active|idle|stale 三态（idle=正常待机非故障）；onroad 门控改读 IsOffroad
param 权威源，不再依赖 poller 心跳。旧客户端按既有
约定忽略未知段/未知字段即可，无破坏性变更。历史：v5 = params 读写 API（双向控制）；
v4 = frame 增加 carrot 段；v3 = kind 收窄 + 2Hz frame（v3 客户端收到版本不符的
error 后自行停止重连）。

v6 新增（本协议面均需 MateToken 已配置才能调用，见 require_sensitive_auth）：
- POST /command：动作命令通道（白名单命令，offroad_only；需确认的命令走
  服务端确认闭环，broadcast confirm kind 并等待 POST /command/confirm）。
- POST /command/confirm：确认闭环回传端点（approve/deny；超时默认 deny）。
- POST /route_geometry：carrotmate 上行高分辨率路线几何（喂 RouteCurvaturePreview，
  替代 256 点 polyline 的粗分辨率；只降不升，fail-open）。
- param 写白名单扩容：控车相关参数（ALC/MADS/personality/SCC 等）标注
  offroad_only，行驶中（或 onroad 状态未知时）一律拒写（409/503）。

WS 鉴权失败在升级后发 {"type":"error"} 帧再关闭（SSE 仍为 HTTP 401）。

可选鉴权：params 写 MateToken 后，/ws /stream /state /sounds 必须带 ?token=xxx 或
Authorization: Bearer xxx。白名单外的 key 走 /data/params/d 文件直读。

注册方式（system/manager/process_config.py）：
  PythonProcess("mate", "openpilot.mate.server", always_run, restart_if_crash=True)
"""
import asyncio
import dataclasses
import datetime
import hmac
import math
import json
import os
import re
import socket
import struct
import threading
import time

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web

from openpilot.common.basedir import BASEDIR
from openpilot.common.params import Params
from openpilot.common.realtime import set_core_affinity
from openpilot.common.swaglog import cloudlog
from openpilot.mate import param_changes
from openpilot.mate.poller import IDLE_HOLD_S, MatePoller

PORT = int(os.environ.get("MATE_PORT", "8083"))
HOST = os.environ.get("MATE_HOST", "0.0.0.0")  # 决策点 1=A：可收窄（如 127.0.0.1 + ssh 隧道）
PROTOCOL_VERSION = 6  # v6：新增 confirm kind、/command、/command/confirm、/route_geometry 与 offroad_only 写门控
FLAVOR = "sunnypilot"  # 上游 fork 标识：sunnypilot / carrotpilot，客户端据此区分数据面差异（如 carrotMan、SP 段的有无）
ALL_KINDS = ("events", "opstate", "button", "sound", "frame", "confirm")
STATE_KINDS = ("events", "opstate", "sound")  # emit 时同步写进 /state 快照的类型；
# frame 不在其中——其 car/radar 段由 poller 显式喂快照，kind 本身只广播不进快照
REPLAY_KINDS = ("events", "sound")  # 新连接先补发这两类的当前状态（frame 走快照初始化）
TOKEN_PARAM = "MateToken"
SLOW_CLIENT_QUEUE = 256
SSE_KEEPALIVE_S = 15.0
POLLER_STALE_S = 2.0  # poller 活跃期每 1s 刷 meta，超这个秒数没刷且仍有客户端 = pass 停滞（health state=stale）

ASSETS_DIR = os.path.join(BASEDIR, "openpilot", "selfdrive", "assets")


def wallclock() -> float:
  """Unix 墙钟秒。time.time 被仓库 lint 禁用（monotonic 才是进程内计时），
  快照 ts 是跨机对时语义，必须墙钟；设备时钟错时客户端自行对齐。"""
  return datetime.datetime.now(datetime.UTC).timestamp()

_token_lock = threading.Lock()
_token_cache: tuple[float, str | None] = (0.0, None)


def read_token() -> str | None:
  """读取鉴权 token，1 秒缓存；Params 对白名单外 key 抛 UnknownKeyName，
  回落到直读 params 目录文件（本仓多个 daemon 同样做法）。"""
  global _token_cache
  with _token_lock:
    ts, cached = _token_cache
    if time.monotonic() - ts < 1.0:
      return cached
    val = None
    try:
      got = Params().get(TOKEN_PARAM)
      val = got.decode("utf-8", "ignore") if isinstance(got, (bytes, bytearray)) else str(got or "") or None
    except Exception:
      try:
        with open(os.path.join(Params().get_param_path(), TOKEN_PARAM), "rb") as f:
          val = f.read().decode("utf-8", "ignore") or None
      except OSError:
        val = None
    _token_cache = (time.monotonic(), val)
    return val


def resolve_wav_path(filename: str) -> str | None:
  """本仓 soundd 无多语言音效目录（与 soundd 加载逻辑一致，单 sounds 目录）"""
  path = os.path.join(ASSETS_DIR, "sounds", filename)
  return path if os.path.isfile(path) else None


def auth_ok(request: web.BaseRequest) -> bool:
  token = read_token()
  if not token:
    return True
  auth = request.headers.get("Authorization", "")
  provided = request.query.get("token") or (auth[7:] if auth.startswith("Bearer ") else "")
  return hmac.compare_digest(provided, token)


def check_auth(request: web.BaseRequest) -> None:
  """HTTP 语义的鉴权（SSE/state/sounds）：失败抛 401。WS 用 auth_ok 走 error 帧。"""
  if not auth_ok(request):
    raise web.HTTPUnauthorized(text='{"error":"invalid token"}', content_type="application/json")


def _guard_offroad(*, what: str) -> web.Response | None:
  """集中 offroad 门控（v6.1，webui offroad_guard 的形状 + mate「未知即拒」口径）：
  onroad 拒（409），onroad 状态未知拒（503）。param 写与命令执行（含 confirm
  批准时刻）共用这一个三态判断——明确不采纳 webui 的 except→False fail-open
  （读不到状态 = 默认可执行），读不到状态宁可拒服务。返回 None 表示放行。"""
  onroad = hub.onroad()
  if onroad is True:
    return json_response({"ok": False, "error": f"{what} is offroad_only (driving)"}, status=409)
  if onroad is None:
    return json_response({"ok": False, "error": f"{what} is offroad_only but onroad state unknown"}, status=503)
  return None


# ── params 读写（#6 双向控制 + v6.1 W4 schema 化）──────────────────────
# 读：白名单内任意 key；写：白名单 + MateToken 鉴权 + offroad_only 门控。
# 响应形状对齐 CarrotPilot 7000 carrot_server 契约（{ok, values} / {ok, name, value}），
# carrotmate 端 CarrotParamClient 可按同一解析逻辑对接任一端口。
#
# 白名单条目 ParamSpec（webui panel_catalog 思想，v6.1 起数据驱动）：
# - kind：bool / int / float（lo/hi 为 None 表示无值域约束）
# - offroad_only=True 的键在 onroad（或 onroad 状态未知）时一律拒写——这些参数
#   直接改变控车行为，远程改写必须停车操作（controls-safety 门禁）。
#   v5 既有 8 键保持任意时刻可写（兼容既有客户端行为）。
# - group：navi（导航变道闸门）/ slc（自动变道）/ mads / long（纵向巡航）/
#   misc；调参 UI（V2 M1）按 group 分组渲染，审计按 group 过滤——M1 依赖它，
#   不是预留字段。
# - desc：行内说明，UI 直接展示。
# 加键 = 加一行数据，门控/coerce/审计/UI 渲染零代码改动。
@dataclasses.dataclass(frozen=True)
class ParamSpec:
  kind: str                  # bool / int / float
  lo: float | None
  hi: float | None
  offroad_only: bool
  group: str                 # navi / slc / mads / long / misc
  desc: str


PARAM_GROUPS = ("navi", "slc", "mads", "long", "misc")

PARAMS_WHITELIST: dict[str, ParamSpec] = {
  # ── navi：导航变道闸门（carrotmate 上行，fail-open）──
  "NaviGuidedLaneChangeEnabled": ParamSpec("bool", None, None, False, "navi", "导航引导变道总开关"),
  "NaviLaneChangeDirectionEnabled": ParamSpec("bool", None, None, False, "navi", "拨杆方向冲突抑制"),
  "NaviLaneChangeTurnDistance": ParamSpec("int", 0, 2000, False, "navi", "转弯提前变道距离 (m)"),
  "NaviLaneChangeCrossroadDistance": ParamSpec("int", 0, 2000, False, "navi", "路口提前变道距离 (m)"),
  "NaviLaneChangeSignalDistance": ParamSpec("int", 0, 2000, False, "navi", "红绿灯提前变道距离 (m)，路口缺席时兜底"),
  "NaviLaneChangeDirectionDistance": ParamSpec("int", 0, 2000, False, "navi", "方向冲突窗口距离 (m)"),
  "CarrotRouteCurvatureEnabled": ParamSpec("bool", None, None, False, "navi", "匝道/弯道曲率预减速（SCC-M）"),
  # ── slc：自动变道（selfdrive/controls/lib/auto_lane_change.py）──
  "AutoLaneChangeTimer": ParamSpec("int", -1, 5, True, "slc", "-1=Off 0=Nudge 1=Nudgeless 2..5=0.5/1/2/3s"),
  "AutoLaneChangeBsmDelay": ParamSpec("bool", None, None, True, "slc", "BSM 阻断变道延时"),
  "LaneTurnDesire": ParamSpec("bool", None, None, True, "slc", "低速打灯变道"),
  "LaneTurnValue": ParamSpec("float", 0, 100, True, "slc", "低速阈值 (mph，默认 19)"),
  # ── mads ──
  "Mads": ParamSpec("bool", None, None, True, "mads", "MADS 总开关"),
  "MadsMainCruiseAllowed": ParamSpec("bool", None, None, True, "mads", "允许主巡航"),
  "MadsSteeringMode": ParamSpec("int", 0, 2, True, "mads", "转向模式"),
  "MadsUnifiedEngagementMode": ParamSpec("bool", None, None, True, "mads", "统一接管模式"),
  # ── long：纵向 / 巡航 ──
  "LongitudinalPersonality": ParamSpec("int", 0, 2, True, "long", "0=relaxed 1=standard 2=rapid"),
  "SpeedLimitMode": ParamSpec("int", 0, 2, True, "long", "限速模式"),
  "SmartCruiseControlMap": ParamSpec("bool", None, None, True, "long", "地图 SCC"),
  "SmartCruiseControlVision": ParamSpec("bool", None, None, True, "long", "视觉 SCC"),
  "IntelligentCruiseButtonManagement": ParamSpec("bool", None, None, True, "long", "智能巡航按键管理"),
  # ── misc ──
  "ExperimentalMode": ParamSpec("bool", None, None, False, "misc", "cem 实验模式"),
  "IsLiveStreaming": ParamSpec("bool", None, None, False, "misc",
                               "直播旁路开关（拉起 stream_encoderd+webrtcd；旁路与驾驶路径物理隔离）"),
  "UiMirrorEnabled": ParamSpec("bool", None, None, False, "misc",
                               "车机屏幕镜像抓帧（10fps PNG /dev/shm，仅在有客户端订阅时消耗 CPU）"),
  "MatePushEnabled": ParamSpec("bool", None, None, False, "misc",
                               "mate 推送门控（0=停止向手机发包，快照/健康检查保留，可远程拨回；进程总闸 MateEnabled 不开放）"),
}


def _param_readable(name: str) -> bool:
  return name in PARAMS_WHITELIST


def _param_check_offroad(name: str) -> web.Response | None:
  """offroad_only 键的写前门控：onroad 拒写（409），onroad 状态未知也拒写（503）。
  状态未知时宁可拒服务也不放行——「宁可迟钝不可错记」。返回 None 表示放行。"""
  if not PARAMS_WHITELIST[name].offroad_only:
    return None
  return _guard_offroad(what=name)


def _param_coerce(name: str, value) -> object:
  """按白名单类型归一写入口的值；类型或值域不符抛 ValueError。

  BOOL 键宽容归一（真布尔 / 1|0 / "true"|"false"），兼容 carrotmate 现有
  value:1|0 的 carrot 7000 请求形态与 mate 的 value:true|false 形态。
  """
  spec = PARAMS_WHITELIST[name]
  if spec.kind == "bool":
    if isinstance(value, bool):
      return value
    if isinstance(value, int) and value in (0, 1):
      return bool(value)
    if isinstance(value, str) and value.strip().lower() in ("true", "1"):
      return True
    if isinstance(value, str) and value.strip().lower() in ("false", "0"):
      return False
    raise ValueError(f"{name} 需要 bool")
  if spec.kind == "int":
    if isinstance(value, bool) or not isinstance(value, (int, float)):
      raise ValueError(f"{name} 需要 int")
    iv = int(value)
    if (spec.lo is not None and iv < spec.lo) or (spec.hi is not None and iv > spec.hi):
      raise ValueError(f"{name} 超出 [{spec.lo}, {spec.hi}]")
    return iv
  if spec.kind == "float":
    if isinstance(value, bool) or not isinstance(value, (int, float)):
      raise ValueError(f"{name} 需要 float")
    fv = float(value)
    if (spec.lo is not None and fv < spec.lo) or (spec.hi is not None and fv > spec.hi):
      raise ValueError(f"{name} 超出 [{spec.lo}, {spec.hi}]")
    return fv
  raise ValueError(f"{name} 类型不支持写入")


def _param_out(name: str, raw) -> object:
  """读出口归一：BOOL 键回真布尔，INT 键回整数，FLOAT 键回浮点，异常路径回 None。"""
  kind = PARAMS_WHITELIST[name].kind
  try:
    if isinstance(raw, (bytes, bytearray)):
      raw = raw.decode("utf-8", "ignore").strip()
      raw = {"1": True, "0": False, "true": True, "false": False}.get(raw.lower(), raw) if kind == "bool" else raw
    if kind == "bool":
      return bool(raw)
    if kind == "int":
      return int(float(raw))
    if kind == "float":
      return float(raw)
  except (TypeError, ValueError):
    return None
  return raw


async def params_schema_handler(request: web.Request) -> web.Response:
  """GET /params/schema：白名单 schema（V2 调参页按此渲染，加键零前端改动）。"""
  check_auth(request)
  return json_response({"ok": True, "groups": PARAM_GROUPS, "params": {
    name: dataclasses.asdict(spec) for name, spec in sorted(PARAMS_WHITELIST.items())
  }})


async def params_read_handler(request: web.Request) -> web.Response:
  names = [n for n in (request.query.get("names") or "").split(",") if n]
  if not names:
    return json_response({"ok": False, "error": "names required"}, status=400)
  unknown = [n for n in names if not _param_readable(n)]
  if unknown:
    return json_response({"ok": False, "error": f"keys not allowed: {','.join(unknown)}"}, status=403)
  params = Params()
  values = {}
  for name in names:
    try:
      raw = params.get(name)
    except Exception:
      raw = None
    values[name] = _param_out(name, raw)
  return json_response({"ok": True, "values": values})


async def param_set_handler(request: web.Request) -> web.Response:
  check_auth(request)
  try:
    body = await request.json()
  except Exception:
    return json_response({"ok": False, "error": "body must be json"}, status=400)
  name, value = body.get("name"), body.get("value")
  if not _param_readable(name):
    return json_response({"ok": False, "error": f"key not allowed: {name}"}, status=403)
  offroad_reject = _param_check_offroad(name)
  if offroad_reject is not None:
    return offroad_reject
  try:
    coerced = _param_coerce(name, value)
  except ValueError as e:
    return json_response({"ok": False, "error": str(e)}, status=400)
  try:
    prev_raw = Params().get(name)
  except Exception:
    prev_raw = None
  try:
    Params().put(name, coerced, block=True)
  except Exception as e:
    return json_response({"ok": False, "error": f"param put failed: {e}"}, status=500)
  # 审计记账（v6.1 W3）：append 永不抛异常，失败不影响本次写入
  param_changes.append_param_change(name, _param_out(name, prev_raw), coerced,
                                    source="param_api", engaged=hub.onroad())
  # 写后立即读回，回显设备侧实际值（客户端读回确认以此对账）
  try:
    echo = _param_out(name, Params().get(name))
  except Exception:
    echo = coerced
  return json_response({"ok": True, "name": name, "value": echo})


# ── v6 动作命令通道（/command + /command/confirm）──────────────────────
# 边界（controls-safety 门禁）：
# - 命令白名单严格收敛，只收编「仓库内有真实消费方」的机制，不发明伪造钩子
#   （manager 退出后 launch 脚本不重启 openpilot，故无 restart 命令——机制核实
#   前宁可没有）。
# - 全部命令 offroad_only；需确认的命令走服务端确认闭环：POST /command 先回
#   pending + broadcast confirm kind，客户端 POST /command/confirm 回传，超时
#   默认 deny。
# - 鉴权用 require_sensitive_auth：与 check_auth 同口径——MateToken 未配置即放行
#   （车内私有网络自用场景），已配置则强制比对（401）。
COMMANDS: dict[str, dict] = {
  # backup_manager（sunnypilot/sunnylink/backups/manager.py:253）轮询该 param 触发备份
  "trigger_backup": {"title": "创建参数备份", "confirm": False, "offroad_only": True},
  # 本地清理过期 swaglog / crash 日志（文件删除，必须二次确认）
  "clear_logs": {"title": "清理过期日志", "confirm": True, "offroad_only": True},
  # 设备重启：manager.py:183 主循环轮询 DoReboot → 退出 → HARDWARE.reboot()
  # （真钩子）。没有「只重启 openpilot 不重启设备」的机制——manager 退出后
  # launch 脚本只挂起不重启，故不提供 restart_openpilot 伪命令。
  "reboot_device": {"title": "重启设备", "confirm": True, "offroad_only": True},
}
CONFIRM_TIMEOUT_S = 60.0
LOG_SWAGLOG_KEEP_DAYS = 7
LOG_CRASH_KEEP_DAYS = 30

_confirm_lock = threading.Lock()
_pending_confirms: dict[str, dict] = {}  # id -> {command, deadline, ts, title}


def require_sensitive_auth(request: web.Request) -> None:
  """v6 敏感端点鉴权：与 check_auth 同口径——token 未配置即放行（车内私有
  网络自用，设备上不配 MateToken 即可全程免 token）；已配置则强制比对。
  想上锁的用户只需设置 MateToken，无需改代码。"""
  if not read_token():
    return
  if not auth_ok(request):
    raise web.HTTPUnauthorized(text='{"error":"invalid token"}', content_type="application/json")


def _command_check_offroad(name: str) -> web.Response | None:
  """命令的 offroad 门控：onroad 拒执行（409），状态未知拒执行（503）。"""
  if not COMMANDS[name]["offroad_only"]:
    return None
  return _guard_offroad(what=f"command {name}")


def _exec_trigger_backup() -> str:
  """触发参数备份：backup_manager 仅在 offroad 轮询到该 param 时执行（真钩子）。"""
  prev = Params().get_bool("BackupManager_CreateBackup")
  Params().put("BackupManager_CreateBackup", True, block=True)
  param_changes.append_param_change("BackupManager_CreateBackup", prev, True,
                                    source="command", engaged=hub.onroad())
  return "BackupManager_CreateBackup set; backup_manager (offroad) will consume it"


def _exec_reboot_device() -> str:
  """设备重启：manager 主循环轮询到 DoReboot 后退出并 HARDWARE.reboot()（真钩子）。"""
  prev = Params().get_bool("DoReboot")
  Params().put("DoReboot", True, block=True)
  param_changes.append_param_change("DoReboot", prev, True, source="command", engaged=hub.onroad())
  return "DoReboot set; manager will exit and reboot the device"


def _exec_clear_logs(now: float | None = None) -> str:
  """删除过期日志：swaglog 超 7 天、crash 超 30 天。返回删除计数摘要。"""
  from openpilot.common.hardware.hw import Paths
  now = wallclock() if now is None else now
  removed = 0
  for root, keep_days in ((Paths.swaglog_root(), LOG_SWAGLOG_KEEP_DAYS), (Paths.crash_log_root(), LOG_CRASH_KEEP_DAYS)):
    try:
      entries = os.listdir(root)
    except OSError:
      continue
    for entry in entries:
      path = os.path.join(root, entry)
      try:
        if os.path.isfile(path) and now - os.path.getmtime(path) > keep_days * 86400:
          os.remove(path)
          removed += 1
      except OSError:
        continue
  return f"removed {removed} old log files (swaglog>{LOG_SWAGLOG_KEEP_DAYS}d, crash>{LOG_CRASH_KEEP_DAYS}d)"


_EXECUTORS = {
  "trigger_backup": _exec_trigger_backup,
  "clear_logs": _exec_clear_logs,
  "reboot_device": _exec_reboot_device,
}


def _create_confirm(command: str) -> dict:
  """登记一条待确认命令并 broadcast confirm 事件（所有默认订阅客户端可见）。"""
  import uuid
  meta = COMMANDS[command]
  confirm_id = uuid.uuid4().hex[:16]
  record = {
    "id": confirm_id,
    "command": command,
    "title": meta["title"],
    "ts": wallclock(),
    "deadline": time.monotonic() + CONFIRM_TIMEOUT_S,
  }
  with _confirm_lock:
    _pending_confirms[confirm_id] = record
  hub.emit("confirm", {
    "id": confirm_id, "command": command, "title": meta["title"],
    "timeout_s": CONFIRM_TIMEOUT_S, "status": "pending", "ts": record["ts"],
  })
  return {"id": confirm_id, "command": command, "title": meta["title"], "timeout_s": CONFIRM_TIMEOUT_S}


def _resolve_confirm(confirm_id: str, status: str) -> None:
  """确认终态（approved/denied/expired）broadcast，客户端据此关闭对应弹窗。"""
  hub.emit("confirm", {"id": confirm_id, "status": status, "ts": wallclock()})


def _pop_confirm(confirm_id: str) -> dict | None:
  with _confirm_lock:
    record = _pending_confirms.pop(confirm_id, None)
    if record is None:
      return None
    if time.monotonic() > record["deadline"]:
      return {"expired": True}
    return record


async def command_handler(request: web.Request) -> web.Response:
  require_sensitive_auth(request)
  try:
    body = await request.json()
  except Exception:
    return json_response({"ok": False, "error": "body must be json"}, status=400)
  name = body.get("command")
  if name not in COMMANDS:
    return json_response({"ok": False, "error": f"unknown command: {name}"}, status=400)
  offroad_reject = _command_check_offroad(name)
  if offroad_reject is not None:
    return offroad_reject
  if COMMANDS[name]["confirm"]:
    pending = _create_confirm(name)
    return json_response({"ok": True, "status": "pending", "confirm": pending})
  try:
    detail = await asyncio.to_thread(_EXECUTORS[name])
  except Exception as e:
    return json_response({"ok": False, "error": f"command failed: {e}"}, status=500)
  return json_response({"ok": True, "status": "executed", "command": name, "detail": detail})


async def command_confirm_handler(request: web.Request) -> web.Response:
  require_sensitive_auth(request)
  try:
    body = await request.json()
  except Exception:
    return json_response({"ok": False, "error": "body must be json"}, status=400)
  confirm_id, approve = body.get("id"), body.get("approve")
  if not confirm_id or not isinstance(approve, bool):
    return json_response({"ok": False, "error": "id and approve(bool) required"}, status=400)
  record = _pop_confirm(confirm_id)
  if record is None:
    return json_response({"ok": False, "error": "unknown confirm id"}, status=404)
  if record.get("expired"):
    _resolve_confirm(confirm_id, "expired")
    return json_response({"ok": False, "error": "confirm expired (default deny)"}, status=410)
  command = record["command"]
  if not approve:
    _resolve_confirm(confirm_id, "denied")
    return json_response({"ok": True, "status": "denied", "command": command})
  # v6.1 TOCTOU 复查（修 2026-11-15 审查 ②）：发起时 offroad ≠ 批准时 offroad，
  # pending 窗口内车辆可能已 onroad，approve 执行前必须再过一遍门控。
  # 被拦即 broadcast blocked_offroad 终态；confirm 已 pop 不再可执行，
  # 客户端想执行需重新发起 /command（重新过入口门控）。
  offroad_reject = _command_check_offroad(command)
  if offroad_reject is not None:
    _resolve_confirm(confirm_id, "blocked_offroad")
    # 状态码沿用守卫口径：onroad 409 / 状态未知 503
    return json_response(
      {"ok": False, "status": "blocked_offroad", "command": command,
       "error": "command is offroad_only at approval time"}, status=offroad_reject.status)
  _resolve_confirm(confirm_id, "approved")
  try:
    detail = await asyncio.to_thread(_EXECUTORS[command])
  except Exception as e:
    return json_response({"ok": False, "error": f"command failed: {e}"}, status=500)
  return json_response({"ok": True, "status": "executed", "command": command, "detail": detail})


# ── v6 路线几何上行（/route_geometry）──────────────────────────────────
# carrotmate 用高德路线 API 拿到全程几何（远高于 7706 polyline 的 256 点降采样），
# 原子写本地 JSON 文件；plannerd 侧 RouteCurvaturePreview 按 mtime 新鲜度消费
# （见 selfdrive/carrot/route_curvature.py MateGeometrySource）。只降不升、fail-open。
GEOMETRY_MAX_POINTS = 1024
GEOMETRY_MIN_POINTS = 3
GEOMETRY_PATH_DEFAULT = "/data/mate/route_geometry.json"


def geometry_path() -> str:
  return os.environ.get("MATE_GEOMETRY_PATH", GEOMETRY_PATH_DEFAULT)


def _norm_geometry_points(points) -> list[dict]:
  """归一上行点集：[[lat,lon],...] 或 [{"latitude","longitude"},...]；非法点抛 ValueError。"""
  out = []
  for p in points:
    if isinstance(p, dict):
      lat, lon = p.get("latitude"), p.get("longitude")
    elif isinstance(p, (list, tuple)) and len(p) == 2:
      lat, lon = p[0], p[1]
    else:
      raise ValueError("point format must be [lat,lon] or {latitude,longitude}")
    if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)) or isinstance(lat, bool) or isinstance(lon, bool):
      raise ValueError("point coordinates must be numbers")
    lat, lon = float(lat), float(lon)
    if not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0) or lat != lat or lon != lon:
      raise ValueError(f"point out of range: {lat},{lon}")
    out.append({"latitude": lat, "longitude": lon})
  return out


async def route_geometry_handler(request: web.Request) -> web.Response:
  """POST /route_geometry {"points": [...], "sequence": 可选}。导航是行驶态活动，
  故不做 offroad 门控；限流靠点数上限与原子写。"""
  check_auth(request)
  try:
    body = await request.json()
  except Exception:
    return json_response({"ok": False, "error": "body must be json"}, status=400)
  points = body.get("points")
  if not isinstance(points, list):
    return json_response({"ok": False, "error": "points must be a list"}, status=400)
  if not (GEOMETRY_MIN_POINTS <= len(points) <= GEOMETRY_MAX_POINTS):
    return json_response({"ok": False, "error": f"points size must be {GEOMETRY_MIN_POINTS}..{GEOMETRY_MAX_POINTS}"}, status=400)
  try:
    norm = _norm_geometry_points(points)
  except ValueError as e:
    return json_response({"ok": False, "error": str(e)}, status=400)
  seq = body.get("sequence")
  seq = int(seq) if isinstance(seq, (int, float)) and not isinstance(seq, bool) else int(wallclock())
  path = geometry_path()
  payload = {"ts": wallclock(), "sequence": seq, "points": norm}
  try:
    await asyncio.to_thread(_atomic_write_json, path, payload)
  except OSError as e:
    return json_response({"ok": False, "error": f"write failed: {e}"}, status=500)
  return json_response({"ok": True, "points": len(norm), "sequence": seq})


def _atomic_write_json(path: str, payload: dict) -> None:
  """tmp + os.replace 原子写，消费侧永远不会读到半截 JSON。"""
  os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
  tmp = f"{path}.tmp"
  with open(tmp, "w", encoding="utf-8") as f:
    json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))
  os.replace(tmp, path)


# ── v6.1 W3 审计端点（/param_changes + /param_changes/verify）─────────
async def param_changes_handler(request: web.Request) -> web.Response:
  """GET /param_changes?limit=&name=&source=：变更记录（新在前）。
  source ∈ param_api / command / device / unknown。"""
  check_auth(request)
  try:
    limit = max(0, int(request.query.get("limit") or 0))
  except ValueError:
    return json_response({"ok": False, "error": "limit must be int"}, status=400)
  records = param_changes.read_param_changes(
    limit=limit, name=request.query.get("name") or "", source=request.query.get("source") or "")
  return json_response({"ok": True, "count": len(records), "records": records})


async def param_changes_verify_handler(request: web.Request) -> web.Response:
  """GET /param_changes/verify：哈希链重走校验；断链报 broken_at + reason
  （截断 / 篡改 / 半行写坏都定位到第一条不可信记录）。"""
  check_auth(request)
  return json_response(param_changes.verify_param_changes())


def _read_whitelist_values(keys: list[str]) -> dict:
  """漂移观察的原始读数：白名单全部键的归一值（读失败记 None）。"""
  params = Params()
  out = {}
  for key in keys:
    try:
      raw = params.get(key)
    except Exception:
      raw = None
    out[key] = _param_out(key, raw)
  return out


async def _drift_observer():
  """设备侧漂移观察（v6.1 W3，决策点 3=做）：2s 节流旁路读白名单全部键，
  与已知值比对——车机 UI / 拨轮按钮直接写 Params 永远不经过 mate，
  漂移即补 source=device 审计记录。跑在事件循环上（to_thread 读盘），
  与 poller 线程解耦，无循环导入。"""
  keys = sorted(PARAMS_WHITELIST)
  while True:
    await asyncio.sleep(2.0)
    try:
      values = await asyncio.to_thread(_read_whitelist_values, keys)
      param_changes.observe_param_values(values, allowed=set(keys))
    except Exception:
      cloudlog.exception("mate drift observer failed")


# ── v6.1 V1 WebRTC 视频流代理（webrtcd 信令中转）──────────────────────
# webui 并没有自己的视频实现——它只是代理 localhost:5001 的 webrtcd。
# 本仓基建全齐：stream_encoderd（H.264 直播旁路）+ webrtcd 均由 IsLiveStreaming
# param 门控（system/manager/process_config.py），mate 只需中转信令。
# 红线（webui WEBRTC_OPTIMIZATION.md §1.1）：不为直播改感知/控制进程、
# encoderd 主路与 camerad 采集参数——本代理层天然不碰。
# 鉴权走 require_sensitive_auth（对齐 /command 口径）：行车画面（尤其 driver
# 摄像头）是隐私敏感面。媒体面走 ICE/UDP 点对点（浏览器 ↔ webrtcd），
# mate 只中转 SDP，不碰媒体。
WEBRTCD_PORT = 5001
WEBRTC_CAMERAS = ("road", "wideRoad", "driver")
_WEBRTC_CAMERA_ALIASES = {
  "roadCameraState": "road",
  "narrowRoadCameraState": "road",
  "wideRoadCameraState": "wideRoad",
  "driverCameraState": "driver",
  "cabinCameraState": "driver",
}


def _normalize_camera(camera) -> str:
  """客户端可传 topic 名或短名；非法值回落 road（不信任输入）。"""
  cam = _WEBRTC_CAMERA_ALIASES.get(str(camera or ""), str(camera or ""))
  return cam if cam in WEBRTC_CAMERAS else "road"


def _wakeup_livestream() -> None:
  """v6.3.1 自愈：webrtcd 在上游语义里是一次性开关——任一 stream session 结束
  5 秒后无活跃流即自写 IsLiveStreaming=false（webrtcd.py schedule_teardown），
  行车中 manager 随即杀掉 webrtcd + stream_encoderd，视频页从此永远 502。
  用户在视频页明确点「开始」= 重新授权的开启意图：置回参数并记审计，
  由随后的 wait_for_webrtcd 轮询等 manager 拉起（秒级）。仅 offer 路径触发；
  /webrtc/schema 是切页探测，不带起三进程链。"""
  params = Params()
  prev = params.get_bool("IsLiveStreaming")
  if not prev:
    params.put_bool("IsLiveStreaming", True, block=True)  # 必须落盘可见——随后 manager 轮询门控靠它拉起进程
    param_changes.append_param_change("IsLiveStreaming", prev, True,
                                      source="webrtc_offer_autoup", engaged=hub.onroad())


# ── v6.3.1 mDNS 候选改写 ──────────────────────────────────────────────
# iOS Safari / Android Chrome 的 WebRTC offer 只带 xxxx.local 形式的 mDNS
# 候选（苹果/谷歌的隐私匿名化，浏览器侧无法关闭）。本仓 webrtcd 引擎是
# libdatachannel——不做 mDNS 解析 → ICE 拿不到对端地址 → DTLS 连不上 →
# 「已应答但黑屏」（2026-11-29 手机 Safari 实锤：offer_candidates 全 .local；
# 且 iPhone 热点是路由非桥接，组播查询无应答，mdns unresolved 事件 ×2）。
# 修法：offer 转发前自己发 mDNS A 查询——单播直发 offer 来源 IP（QU 位请求
# 单播应答，Apple mDNSResponder 支持）+ 组播兜底（普通路由器网段），把解析
# 到的 IPv4 写回 SDP；解析不到保留原样（不劣于改动前）。不依赖 avahi。
_MDNS_NAME_RE = re.compile(r"candidate:\S+ 1 udp \d+ ([A-Za-z0-9-]+\.local) ")
# a=candidate:<foundation> <comp> <proto> <prio> <addr> <port> typ host…
_MDNS_CAND_LINE_RE = re.compile(
  r"a=candidate:(\S+) (\d+) (\w+) (\d+) ([A-Za-z0-9-]+\.local) (\d+) typ host")
_MDNS_PORT = 5353
_MDNS_GROUP = "224.0.0.251"


def _mdns_encode_name(name: str) -> bytes:
  out = b""
  for label in name.split("."):
    out += bytes([len(label)]) + label.encode("ascii", "ignore")
  return out + b"\x00"


def _mdns_build_query(name: str) -> bytes:
  # QU 位（QCLASS 最高比特）= 请求单播应答（RFC 6762 §5.4）
  header = struct.pack(">HHHHHH", 0x4D23, 0x0000, 1, 0, 0, 0)
  question = _mdns_encode_name(name) + struct.pack(">HH", 1, 1 | 0x8000)  # A + QU
  return header + question


def _mdns_parse_answer(data: bytes, name: str) -> str | None:
  """从 mDNS 响应抠目标名的 A 记录（处理 DNS 指针压缩；忽略自己的组播回环）。"""
  try:
    _txid, flags, qd, an, _ns, _ar = struct.unpack(">6H", data[:12])
    if not flags & 0x8000:  # QR=0 → 是自己查询的回环
      return None
    i = 12

    def skip_name(pos):
      while pos < len(data):
        ln = data[pos]
        if ln & 0xC0:
          return pos + 2
        pos += 1 + ln
        if ln == 0:
          return pos
      return pos

    for _ in range(qd):
      i = skip_name(i) + 4
    target = name.lower()
    for _ in range(an):
      labels = []
      compressed_tail = False
      while i < len(data) and data[i] & 0xC0 == 0:
        ln = data[i]
        if ln == 0:
          i += 1
          break
        labels.append(data[i + 1:i + 1 + ln].decode("ascii", "ignore"))
        i += 1 + ln
      if i < len(data) and data[i] & 0xC0:  # 指针 → 名字续接 question（即目标名）
        compressed_tail = True
        i += 2
      rname = (".".join(labels) if labels else target) if not compressed_tail else target
      if i + 10 > len(data):
        return None
      rtype, _rclass, _ttl, rdlen = struct.unpack(">HHIH", data[i:i + 10])
      rdata = i + 10
      if rname.lower() == target and rtype == 1 and rdlen == 4:
        return ".".join(str(b) for b in data[rdata:rdata + 4])
      i = rdata + rdlen
    return None
  except Exception:
    return None


def _resolve_mdns(name: str, peer_ip: str | None, timeout_s: float = 2.0) -> str | None:
  """单播发向 offer 来源 IP + 组播兜底，任一命中即返回 IPv4。"""
  query = _mdns_build_query(name)
  sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
  sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
  if hasattr(socket, "SO_REUSEPORT"):
    try:
      sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEPORT, 1)
    except OSError:
      pass
  try:
    sock.bind(("", _MDNS_PORT))  # 应答的目的端口是发起方端口——bind 5353 才收得到
  except OSError:
    pass  # 被 avahi 独占：仍可 sendto，但收不到单播应答（尽力而为）
  try:
    sock.settimeout(0.4)
    targets = [(_MDNS_GROUP, _MDNS_PORT)]
    if peer_ip:
      targets.append((peer_ip, _MDNS_PORT))
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
      for addr in targets:
        try:
          sock.sendto(query, addr)
        except OSError:
          pass
      while True:
        try:
          data, _src = sock.recvfrom(4096)
        except (TimeoutError, socket.timeout, OSError):
          break
        ip = _mdns_parse_answer(data, name)
        if ip:
          return ip
  except OSError:
    return None
  finally:
    sock.close()
  return None


def _rewrite_mdns_candidates(sdp: str, peer_ip: str | None = None) -> tuple[str, dict[str, str], int]:
  """返回 (改写后 sdp, {name: ip} 解析映射, peer 兜底候选数)。无 .local 候选
  时原样返回。兜底原理：offer 的 TCP 连接来自发起浏览器，peer_ip 即其在本
  网段的真实 IP——每个 .local host 候选后面派生一条同端口、明文 IP 的候选
  （foundation 另起避免混淆），不依赖目标设备回 mDNS 应答（iPhone 热点连
  组播查询都不回）。"""
  resolved: dict[str, str] = {}
  for name in dict.fromkeys(_MDNS_NAME_RE.findall(sdp)):  # 保序去重，通常 ≤2 个
    ip = _resolve_mdns(name, peer_ip)
    if ip:
      resolved[name] = ip
  sdp_out = sdp
  for name, ip in resolved.items():
    sdp_out = sdp_out.replace(name, ip)
  peer_added = 0
  if peer_ip and ".local" in sdp_out:
    lines: list[str] = []
    for line in sdp_out.split("\r\n"):
      lines.append(line)
      m = _MDNS_CAND_LINE_RE.match(line)
      if m:
        _foundation, comp, proto, prio, _addr, port = m.groups()
        if proto == "udp":
          lines.append(f"a=candidate:matepeer {comp} udp {prio} {peer_ip} {port} typ host")
          peer_added += 1
    sdp_out = "\r\n".join(lines)
  return sdp_out, resolved, peer_added


def _post_webrtc_offer(sdp: str, camera: str) -> dict:
  """阻塞信令转发：等 webrtcd 就绪后 POST SDP offer 换 answer（线程池跑）。
  不可达时自愈一次（直播参数被上游 teardown 关掉的情形）。"""
  from openpilot.system.webrtc.helpers import StreamRequestBody, post_stream_request, wait_for_webrtcd
  try:
    wait_for_webrtcd(max_retries=4)
  except TimeoutError:
    _wakeup_livestream()
    wait_for_webrtcd(max_retries=24)  # ≈12s：manager 轮询 + webrtcd 冷启动
  body = StreamRequestBody(
    sdp=sdp, cameras=[camera], enabled=True, bridge_services_in=[], bridge_services_out=[])
  return post_stream_request(body)


async def _fetch_webrtcd_schema() -> tuple[int, dict | None]:
  async with ClientSession() as sess:
    async with sess.get(f"http://127.0.0.1:{WEBRTCD_PORT}/schema",
                        timeout=ClientTimeout(total=3)) as resp:
      return resp.status, (await resp.json() if resp.ok else None)


async def webrtc_schema_handler(request: web.Request) -> web.Response:
  """GET /webrtc/schema：透传 webrtcd /schema。不可达 = 直播未开启
  （IsLiveStreaming 未设或进程未起），客户端据此引导用户开直播。"""
  require_sensitive_auth(request)
  try:
    status, schema = await _fetch_webrtcd_schema()
  except Exception as e:
    return json_response({"ok": False, "error": f"webrtcd unreachable: {e}", "port": WEBRTCD_PORT}, status=503)
  if status == 200 and schema is not None:
    return json_response({"ok": True, "schema": schema, "port": WEBRTCD_PORT})
  return json_response({"ok": False, "error": f"webrtcd http {status}", "port": WEBRTCD_PORT}, status=502)


async def ui_mirror_snapshot_handler(request: web.Request) -> web.Response:
  """GET /ui/mirror → 最近一帧 UI 镜像 PNG（快照口径，供客户端轮询或
  预览首帧；连续帧走 WS mirror 二进制通道）。镜像未产出时 503。"""
  check_auth(request)
  try:
    data = await asyncio.to_thread(_read_ui_mirror_frame)
  except OSError:
    return json_response({"ok": False, "error": "ui mirror not active"}, status=503)
  return web.Response(body=data, content_type="image/png",
                      headers={"Cache-Control": "no-store"})


async def webrtc_offer_handler(request: web.Request) -> web.Response:
  """POST /webrtc/offer {"sdp": "...", "camera": "road|wideRoad|driver"} →
  SDP answer。信令面 3 秒级超时；webrtcd 未就绪报 502。"""
  require_sensitive_auth(request)
  try:
    body = await request.json()
  except Exception:
    return json_response({"ok": False, "error": "body must be json"}, status=400)
  sdp = body.get("sdp")
  if not isinstance(sdp, str) or not sdp.strip():
    return json_response({"ok": False, "error": "sdp required"}, status=400)
  camera = _normalize_camera(body.get("camera"))
  # mDNS(.local) 候选改写：iOS/Android 浏览器 offer 只有 .local，libdatachannel
  # 不解析 → 必黑屏。转发前用 avahi 换成 IPv4（见 _rewrite_mdns_candidates）。
  peer = request.transport.get_extra_info("peername") if request.transport else None
  peer_ip = peer[0] if peer else None
  sdp, mdns_resolved, peer_added = await asyncio.to_thread(_rewrite_mdns_candidates, sdp, peer_ip)
  if ".local" in sdp and peer_added == 0:
    cloudlog.event("mate webrtc mdns unresolved",
                   left=sdp.count(".local"), resolved=len(mdns_resolved),
                   peer=peer_ip, camera=camera)
  try:
    result = await asyncio.to_thread(_post_webrtc_offer, sdp, camera)
  except Exception as e:
    return json_response({"ok": False, "error": str(e), "camera": camera,
                          "mdns_resolved": mdns_resolved,
                          "mdns_peer_candidates": peer_added}, status=502)
  return json_response({"ok": True, "camera": camera, "mdns_resolved": mdns_resolved,
                        "mdns_peer_candidates": peer_added, **result})


# ── v6.1 V2 mate UI（同端口托管，same-origin 消灭 CORS 面）────────────
# UI_DIR 不存在时跳过静态路由（纯 API 模式零开销）。API handler 自带
# check_auth / require_sensitive_auth；静态资产无 handler 级门控，由
# auth_middleware 统一收口。API 一律不带 CORS 头 = 跨域一律拒。
UI_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "web")

# ── v6.2 UI 屏幕镜像（UiMirrorEnabled 门控，selfdrive/ui/mirror.py 抓帧）──
# UI 进程把渲染帧 PNG 原子写 UI_MIRROR_PATH；有消费者（WS mirror 订阅）时
# mate 触碰 UI_MIRROR_ACTIVE 哨兵文件，UI 侧 stat 一下才知道"有人在看"，
# 没人看零抓帧开销。测试用环境变量覆盖注入。
UI_MIRROR_PATH = os.environ.get("MATE_UI_MIRROR_PATH", "/dev/shm/mate_ui_mirror.png")
UI_MIRROR_ACTIVE_PATH = os.environ.get("MATE_UI_MIRROR_ACTIVE_PATH", "/dev/shm/mate_ui_mirror.png.active")
UI_MIRROR_POLL_S = 0.1  # 广播轮询周期，≈抓帧 fps 上限


def _read_ui_mirror_frame() -> bytes:
  """读最近一帧镜像 PNG（async 调用方经 to_thread 使用，避免阻塞事件循环）。"""
  with open(UI_MIRROR_PATH, "rb") as f:
    return f.read()


@web.middleware
async def auth_middleware(request: web.Request, handler) -> web.StreamResponse:
  """静态资产（/ui/*）鉴权收口：MateToken 已配置则全部门禁一致。
  /command 系响应附带 X-Mate-Auth 提示头（决策点 1=A）：token 未配置时
  为 none，客户端可感知当前是否处于裸奔状态。"""
  if request.path.startswith("/ui") and not auth_ok(request):
    raise web.HTTPUnauthorized(text='{"error":"invalid token"}', content_type="application/json")
  resp = await handler(request)
  if request.path.startswith("/command"):
    resp.headers["X-Mate-Auth"] = "none" if read_token() is None else "token"
  if request.path.startswith("/ui") and isinstance(resp, web.FileResponse):
    # web.static 不带缓存头——手机浏览器启发式缓存会吃旧 app.js/index.html，
    # 服务端修好了页面还报旧错。UI 是排障工具，实时性优先于省流量。
    resp.headers["Cache-Control"] = "no-store"
  return resp


async def ui_index_handler(request: web.Request) -> web.Response:
  raise web.HTTPFound("/ui/index.html")


# ── JSON 序列化收口（v6.3.1）：NaN/Infinity 消毒 ──────────────────────
# 数据源可携带 float("nan")——实车复现：GPS 未定位时 liveLocationKalman 的
# posGeodetic/velNED std 三元组全 NaN，进 loc 快照段后 json.dumps 默认
# allow_nan=True 输出裸 NaN。裸 NaN/Infinity 不是合法 JSON：浏览器
# JSON.parse 直接抛，/state 表现为「Cannot read properties of null
# (reading 'data')」，WS frame/snapshot 消息被 onmessage 静默吞掉。
# 收口方式：先严格模式序列化（allow_nan=False，常见路径零开销），仅在
# 违例时递归 sanitize 一遍（NaN/Inf → None，客户端按缺值处理）。
def _sanitize_json(obj):
  if isinstance(obj, float) and not math.isfinite(obj):
    return None
  if isinstance(obj, dict):
    return {k: _sanitize_json(v) for k, v in obj.items()}
  if isinstance(obj, (list, tuple)):
    return [_sanitize_json(v) for v in obj]
  return obj


def _json_dumps(obj, **kwargs) -> str:
  kwargs.setdefault("ensure_ascii", False)
  kwargs["allow_nan"] = False
  try:
    return json.dumps(obj, **kwargs)
  except ValueError:
    return json.dumps(_sanitize_json(obj), **kwargs)


def json_response(obj, **kwargs):
  """web.json_response 收口版：全模块 JSON 出口统一走 _json_dumps。
  no-store：/state 等响应必须实时（曾出现浏览器启发式缓存吃到旧体，
  NaN 消毒修好后页面仍报「Cannot read properties of null」）。"""
  kwargs.setdefault("dumps", _json_dumps)
  headers = dict(kwargs.pop("headers", None) or {})
  headers.setdefault("Cache-Control", "no-store")
  kwargs["headers"] = headers
  return web.json_response(obj, **kwargs)


class Hub:
  """poller 线程 -> 事件循环 -> 各客户端队列的广播中心，并维护最新状态快照。"""

  def __init__(self):
    self.loop: asyncio.AbstractEventLoop | None = None
    self.clients: dict[asyncio.Queue, frozenset[str]] = {}
    self.mirror_consumers: set[asyncio.Queue] = set()  # v6.2 订阅 mirror 二进制帧的 WS 队列
    self.replay: dict[str, str] = {}  # kind -> 最新 envelope（供新连接补发）
    self.snapshot: dict[str, dict] = {}  # kind -> 最新 data（GET /state 用）
    self._snapshot_lock = threading.Lock()
    self.start_time = time.monotonic()
    self.push_enabled = False  # MatePushEnabled cached flag：poller 线程每轮写、事件循环读（bool 赋值原子）
    # 空闲模式（mate-poller-efficiency D4）：add_client 置 wake_event 唤醒 poller；
    # _last_client_t 由 add/remove 双侧更新，IDLE_HOLD_S 迟滞吸收断连重连抖动。
    # 事件循环写、poller 线程读——float 赋值原子，GIL 下安全。
    self.wake_event = threading.Event()
    self._last_client_t = 0.0  # 0 = 从未有客户端 → 启动即空闲

  def set_push(self, enabled: bool) -> None:
    self.push_enabled = enabled

  def has_activity(self) -> bool:
    """poller 活跃判定：有客户端，或最后一个客户端离开后未超迟滞窗。
    与 MatePushEnabled 无关——推送 gate 只管发包，空闲判定只看连接存在性
    （mate-toggle「关推送但快照保持」场景的前提即"客户端已连接"=活跃态）。"""
    return bool(self.clients) or time.monotonic() - self._last_client_t < IDLE_HOLD_S

  def add_client(self, kinds) -> asyncio.Queue:
    q: asyncio.Queue = asyncio.Queue(maxsize=SLOW_CLIENT_QUEUE)
    self.clients[q] = frozenset(kinds)
    self._last_client_t = time.monotonic()
    self.wake_event.set()  # 空闲中立即唤醒；活跃中无副作用（clear 由 poller 负责）
    return q

  def remove_client(self, q: asyncio.Queue) -> None:
    self.clients.pop(q, None)
    self._last_client_t = time.monotonic()  # 断开时刻 = 迟滞倒计时起点

  # ── v6.2 UI 镜像消费者 ──
  def add_mirror_consumer(self, q: asyncio.Queue) -> None:
    """WS 客户端订阅 mirror 二进制帧。首个订阅者触碰 .active 哨兵，
    UI 侧据此开始抓帧（无人看时 UI 零开销）。"""
    first = not self.mirror_consumers
    self.mirror_consumers.add(q)
    if first:
      try:
        with open(UI_MIRROR_ACTIVE_PATH, "w") as f:
          f.write(str(int(wallclock())))
      except OSError:
        pass

  def remove_mirror_consumer(self, q: asyncio.Queue) -> None:
    self.mirror_consumers.discard(q)
    if not self.mirror_consumers:
      try:
        os.unlink(UI_MIRROR_ACTIVE_PATH)
      except OSError:
        pass

  def broadcast_mirror(self, data: bytes) -> None:
    """镜像帧广播（mirror_broadcaster 任务调用）：payload 为 bytes，
    pump 端按二进制帧发送。慢消费者直接丢帧——镜像宁可掉帧不积压。"""
    for q in list(self.mirror_consumers):
      try:
        q.put_nowait(("mirror", data))
      except asyncio.QueueFull:
        pass

  def set_state(self, kind: str, data: dict) -> None:
    """car/services/panda/meta 这类状态段只进快照，不广播、不补发。每段带自己的写入时间。"""
    with self._snapshot_lock:
      self.snapshot[kind] = {"ts": wallclock(), "data": data}

  def poller_age(self) -> float | None:
    """poller 心跳距今秒数；None=meta 从未写入（线程死在启动或根本没起）。"""
    with self._snapshot_lock:
      meta = self.snapshot.get("meta")
    if meta is None:
      return None
    return max(0.0, round(wallclock() - meta["ts"], 1))

  def activity_state(self) -> str:
    """/health 三态：active=有客户端且 pass 新鲜；idle=无客户端（空闲睡眠，正常态）；
    stale=有客户端却 pass 停滞（真故障）。纯事件循环侧判定，不 touch poller。"""
    if not self.clients:
      return "idle"
    age = self.poller_age()
    return "active" if (age is not None and age < POLLER_STALE_S) else "stale"

  def onroad(self) -> bool | None:
    """onroad 三态：True/False/None（未知）。权威源 = manager 维护的 IsOffroad param
    （mate-poller-efficiency D5）——poller 空闲模式可能长眠，v6.1 的 meta 心跳缓存路径
    会让睡眠期所有 offroad_only 写被 503 锁死；param 单点直读无此依赖。
    缺失/不可读返回 None，门控按未知拒（503 语义不变，「宁可迟钝不可错记」）。
    Params 句柄不缓存、每次新建（低频调用；import 期持有多实例会干扰 C 后端路径隔离）。"""
    try:
      raw = Params().get("IsOffroad")
    except Exception:
      return None
    if raw is None:
      return None
    if isinstance(raw, bool):
      return not raw
    if isinstance(raw, (bytes, bytearray)):
      raw = raw.decode("utf-8", "ignore")
    s = str(raw).strip().lower()
    if s in ("1", "true"):
      return False
    if s in ("0", "false"):
      return True
    return None

  def emit(self, kind: str, data: dict) -> None:
    """任意线程可调。events/sound 同时维护补发快照（低频，dumps 留在本线程无碍）；
    STATE_KINDS 进 /state（dict 引用，零序列化）。**广播 payload 的序列化后移到
    事件循环线程**（_broadcast）——采集线程不做 JSON dumps，无订阅者时连 dumps
    都跳过（mate-poller-efficiency D6，frame 是 dumps 大头）。data dict 为每次新建
    对象，跨线程传递后 poller 不再改写，安全。"""
    if kind in STATE_KINDS:
      self.set_state(kind, data)
    if kind in REPLAY_KINDS:
      payload = _json_dumps({"type": kind, "data": data}, ensure_ascii=False)
      active = kind == "events" and data.get("active")
      playing = kind == "sound" and data.get("sound", "none") != "none"
      if active or playing:
        self.replay[kind] = payload
      else:
        self.replay.pop(kind, None)
    if self.loop is None:
      return
    self.loop.call_soon_threadsafe(self._broadcast, kind, data)

  def _broadcast(self, kind: str, data: dict) -> None:
    """事件循环线程：先算目标再序列化——零订阅场景（含 push gate 关闭）完全免 dumps。
    pushState 恒通：推送 gate 与 kinds 订阅过滤都放行它——否则"关推送"的确认包自己发不出去。"""
    push = kind == "pushState" or self.push_enabled
    targets = [q for q, kinds in self.clients.items()
               if push and (kind == "pushState" or kind in kinds)]
    if not targets:
      return
    payload = _json_dumps({"type": kind, "data": data}, ensure_ascii=False)
    for q in targets:
      try:
        if q.full():  # 慢客户端丢最旧（事件频率很低，正常不会触发）
          q.get_nowait()
        q.put_nowait((kind, payload))
      except (asyncio.QueueEmpty, RuntimeError):
        self.remove_client(q)

  def replay_snapshot(self) -> list[str]:
    return [self.replay[k] for k in REPLAY_KINDS if k in self.replay]

  def state_snapshot(self) -> dict:
    """当前全量状态快照；未收到过的段不出现（客户端据此判断数据新鲜度）"""
    with self._snapshot_lock:
      return {"ts": datetime.datetime.now(datetime.UTC).timestamp(), "data": dict(self.snapshot)}


hub = Hub()


async def ws_reject(ws: web.WebSocketResponse) -> None:
  """WS 鉴权失败：完成升级后发 error 帧再关闭——客户端（carrotmate 的 AuthFailed
  分支）按消息语义处理，而非笼统的连接失败。"""
  await ws.send_str(_json_dumps({"type": "error", "data": {"msg": "invalid token"}}, ensure_ascii=False))
  await ws.close()


async def ws_handler(request: web.Request):
  ws = web.WebSocketResponse(heartbeat=20)
  await ws.prepare(request)
  if not auth_ok(request):
    await ws_reject(ws)
    return ws

  kinds = set(ALL_KINDS)
  q = hub.add_client(kinds)
  cloudlog.event("mate ws connected", n=len(hub.clients))
  await ws.send_str(_json_dumps({
    "type": "hello",
    "data": {"service": "mate", "version": PROTOCOL_VERSION, "flavor": FLAVOR, "port": PORT, "kinds": list(ALL_KINDS),
             "push": hub.push_enabled},
  }, ensure_ascii=False))
  for payload in hub.replay_snapshot():
    await ws.send_str(payload)

  async def pump():
    while True:
      kind, payload = await q.get()
      if isinstance(payload, bytes):  # v6.2 mirror 二进制帧（raw PNG）
        await ws.send_bytes(payload)
      else:
        await ws.send_str(payload)

  pump_task = asyncio.create_task(pump())
  try:
    async for msg in ws:
      if msg.type != WSMsgType.TEXT:
        continue
      try:
        req = json.loads(msg.data)
      except json.JSONDecodeError:
        continue
      rtype = req.get("type")
      if rtype == "subscribe":
        picked = {k for k in req.get("kinds", []) if k in ALL_KINDS}
        kinds.clear()
        kinds.update(picked or ALL_KINDS)
        await ws.send_str(_json_dumps({"type": "subscribed", "data": {"kinds": sorted(kinds)}}))
      elif rtype == "snapshot":
        await ws.send_str(_json_dumps({"type": "snapshot", "data": hub.state_snapshot()}, ensure_ascii=False))
      elif rtype == "mirror":
        # v6.2 屏幕镜像订阅开关。enable=true 时首个消费者触碰 .active 哨兵
        # 文件，UI 侧（UiMirrorEnabled 参数开启时）据此开始抓帧。
        enable = bool(req.get("enable"))
        if enable:
          hub.add_mirror_consumer(q)
        else:
          hub.remove_mirror_consumer(q)
        await ws.send_str(_json_dumps({"type": "mirrorState", "data": {"enabled": enable}}, ensure_ascii=False))
      elif rtype == "ping":
        await ws.send_str(_json_dumps({"type": "pong", "data": {"ts": time.monotonic()}}))
      # 未知消息忽略
  except (ConnectionResetError, RuntimeError):
    pass
  finally:
    pump_task.cancel()
    hub.remove_client(q)
    hub.remove_mirror_consumer(q)  # 幂等：非消费者时无事发生
    cloudlog.event("mate ws disconnected", n=len(hub.clients))
  return ws


async def sse_handler(request: web.Request):
  check_auth(request)
  picked = {k for k in request.query.get("kinds", "").split(",") if k in ALL_KINDS}
  q = hub.add_client(picked or ALL_KINDS)

  resp = web.StreamResponse(headers={
    "Content-Type": "text/event-stream",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
    "X-Accel-Buffering": "no",
  })
  await resp.prepare(request)
  cloudlog.event("mate sse connected", n=len(hub.clients))
  try:
    await resp.write(b": connected\n\n")
    for payload in hub.replay_snapshot():
      kind = json.loads(payload)["type"]
      await resp.write(f"event: {kind}\ndata: {payload}\n\n".encode())
    while True:
      try:
        kind, payload = await asyncio.wait_for(q.get(), timeout=SSE_KEEPALIVE_S)
      except TimeoutError:
        await resp.write(b": ping\n\n")
        continue
      await resp.write(f"event: {kind}\ndata: {payload}\n\n".encode())
  except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError):
    pass
  finally:
    hub.remove_client(q)
  return resp


async def sounds_handler(request: web.Request):
  """GET /sounds/<file>.wav：sound 事件的配套音效，目录逻辑与 soundd 一致"""
  check_auth(request)
  filename = request.match_info.get("filename", "")
  if filename != os.path.basename(filename) or not filename.endswith(".wav"):
    raise web.HTTPNotFound(text='{"error":"sound not found"}', content_type="application/json")
  path = await asyncio.to_thread(resolve_wav_path, filename)
  if path is None:
    raise web.HTTPNotFound(text='{"error":"sound not found"}', content_type="application/json")
  return web.FileResponse(path)


async def state_handler(request: web.Request):
  """GET /state：一次性全量快照（car/opstate/events/sound/panda 最新值 + 各自 ts，
  外加 services/meta 两段服务状态，每轮 poller 循环刷新）。
  未收到过的数据段不出现；data 全空时看 meta（poller 是否活着）与 services
  （哪个 topic 见过数据）定位原因。car 段在 offroad 后保持最后一次 onroad 状态并随 ts 变旧。"""
  check_auth(request)
  return json_response(hub.state_snapshot())


async def health_handler(request: web.Request):
  """三态健康（mate-poller-efficiency D5）：active=有客户端且 pass 新鲜；
  idle=无客户端（空闲睡眠是正常态，不是故障）；stale=有客户端却 pass 停滞。
  纯事件循环应答：不 touch poller、不依赖其心跳线程活着才能答"我活着"。"""
  state = hub.activity_state()
  return json_response({
    "ok": state != "stale",
    "state": state,
    "service": "mate",
    "uptime": round(time.monotonic() - hub.start_time, 1),
    "clients": len(hub.clients),
    "token_auth": read_token() is not None,
    "poller_age": hub.poller_age(),
    "onroad": hub.onroad(),
  })


async def _mirror_broadcaster() -> None:
  """v6.2 镜像帧广播：有消费者时按 mtime 变化读 PNG 喂给各订阅队列。
  mtime 没变 = UI 侧没出新帧（没人看/抓帧停用），不读文件。"""
  last_ts = 0.0
  while True:
    await asyncio.sleep(UI_MIRROR_POLL_S)
    if not hub.push_enabled:  # 推送闸关=连抓屏读盘都不做（add-mate-toggle D2）
      last_ts = 0.0
      continue
    if not hub.mirror_consumers:
      last_ts = 0.0
      continue
    try:
      ts = os.stat(UI_MIRROR_PATH).st_mtime
    except OSError:
      last_ts = 0.0
      continue
    if ts <= last_ts:
      continue
    last_ts = ts
    try:
      data = await asyncio.to_thread(_read_ui_mirror_frame)
    except OSError:
      continue
    if data:
      hub.broadcast_mirror(data)


async def _bind_loop(_app: web.Application) -> None:
  hub.loop = asyncio.get_running_loop()
  _app["drift_observer_task"] = asyncio.create_task(_drift_observer(), name="mate-drift-observer")
  _app["mirror_broadcaster_task"] = asyncio.create_task(_mirror_broadcaster(), name="mate-mirror-broadcaster")


def main():
  try:
    set_core_affinity([0, 1, 2, 3])
  except Exception:
    cloudlog.exception("mate: failed to set core affinity")

  threading.Thread(target=MatePoller(hub.emit, hub.set_state, hub.set_push, hub).run, name="mate-poller", daemon=True).start()

  app = web.Application(middlewares=[auth_middleware])
  app.on_startup.append(_bind_loop)
  routes = [
    web.get("/ws", ws_handler),
    web.get("/stream", sse_handler),
    web.get("/state", state_handler),
    web.get("/health", health_handler),
    web.get("/sounds/{filename}", sounds_handler),
    web.get("/params", params_read_handler),
    web.get("/params/schema", params_schema_handler),
    web.post("/param_set", param_set_handler),
    web.post("/command", command_handler),
    web.post("/command/confirm", command_confirm_handler),
    web.post("/route_geometry", route_geometry_handler),
    web.get("/webrtc/schema", webrtc_schema_handler),
    web.post("/webrtc/offer", webrtc_offer_handler),
    web.get("/ui/mirror", ui_mirror_snapshot_handler),
    web.get("/param_changes", param_changes_handler),
    web.get("/param_changes/verify", param_changes_verify_handler),
    web.get("/", ui_index_handler),
    web.get("/ui", ui_index_handler),
    # 带斜杠 /ui/ 同走 302（web.static 无 index_name，目录直达默认 403——v6.3 修）
    web.get("/ui/", ui_index_handler),
  ]
  if os.path.isdir(UI_DIR):  # 纯 API 模式（web/ 缺席）零开销
    routes.append(web.static("/ui/", UI_DIR))
  app.add_routes(routes)
  cloudlog.event("mate listening", port=PORT, host=HOST)
  web.run_app(app, host=HOST, port=PORT, print=None)


if __name__ == "__main__":
  main()
