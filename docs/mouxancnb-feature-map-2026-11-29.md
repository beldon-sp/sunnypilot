# mouxancnb/openpilot 功能域深挖 · 功能地图（2026-11-29）

> 源库：`/Users/wujiafu/Documents/work/op/newsp/mouxancnb/openpilot`（cnb.cool/mouxancnb/openpilot，master @ `c67d86f1c`）。
> 前三轮笔记覆盖基建面（AGNOS、virtual sensord、字体、locationd、时钟、swaglog、CI 等），见
> `mouxancnb-second-pass-notes-2026-11-28.md`、`mouxancnb-third-pass-notes-2026-11-28.md`、
> `virtual-sensord-porting-plan-2026-11-28.md`。本轮 = **功能域视角**：导航、交通灯、纵向控制集、设备适配基建。
> 本文所有 `文件:行号` 均相对源库；本文是探索结论沉淀，不是移植排期。

## 0. 一句话结论

这个分支的功能面是**一套为中国 clone 设备设计的降级-取证-自愈-自学习体系**（没 IMU 用 CAN yaw 补、
没算力走 shadow+CPU 预算、没灯态 CAN 三源自采、调不好让 PAVA 在线学），且它的 carrot 子系统与
本仓库 `openpilot/selfdrive/carrot/` **同源分叉、且是功能超集**——存在 diff 式升级通道。

## 1. 最重要发现：carrot 同源分叉

本仓库 `openpilot/selfdrive/carrot/`（11 文件 / ~5.2k 行）与源库 `openpilot/sunnypilot/carrot/`
（70+ 模块）类名逐一对应（`CarrotNaviReceiver`、`DEFAULT_PORT=7714` 等），属同一祖先分叉
（源库侧路径从 `selfdrive/carrot` 迁到了 `sunnypilot/carrot`）。

| 模块 | 本仓库 | 源库 | 源库独有增量 |
|---|---|---|---|
| carrot_navi.py | 1330 | 1458 | subscription 协商细化 |
| carrot_navi_cereal.py | 349 | 504 | laneHD（腾讯探针）+ 媒体发布（CNV2 40B 头 / fMP4） |
| carrot_navi_control.py | 294 | 316 | section/灯别门控细化 |
| gps_sources.py | 38 | 84 | 三源 GPS 仲裁（纯函数，可注入时间戳回放） |
| carrot_navi_fusion.py | ―─ | 独有 | 三源车道信号「只增不减」合入 `carStateSP.carrotLeft/RightLineBlocked`（fusion:210-271，调用点 card.py:326） |
| carrot_navi_coordination.py | ―─ | 独有 | 导航→变道约束协调器（modeld/selfdrived 共用） |
| amap_navi.py | ―─ | 独有 | 7706 legacy JSON 数据适配器 |
| server/ + web/ | ―─ | 独有 | 7000 全套 web 面板 + carrot_navi bridge（/ws/carrot_navi/state、/media fMP4） |

**导航域零车型 CAN 依赖、零 AMap key/云服务**（地图数据全部来自手机 App），fusion/coordination/
gps_sources/control 均为纯逻辑可离线导入（源库有 `test_carrot_navi_no_aiohttp.py` 强制此约束）。
移植成本 ≈ 改 import 路径 + card.py 接线。

### 7714 v2 协议面（对 mate 接入直接相关）

- 28 项 catalog：13 JSON + 14 image + 1 render；协商流 `requirements_query → subscription_manifest
  → manifest_applied`；JSON 投递分 on_change / periodic / on_change_with_heartbeat。
- 二进制带 40 字节 CNV2 头（carrot_navi.py:90）；控制 socket ws ping 15s；cereal 心跳 0.5s；
  7705 beacon 1s 携带 engagement，本 fork 额外带 `port`/`active` 字段（carrot_navi.py:187-243）。
- 协议全文在源库 `carrot_navi_api.md`；手机对端是补丁版 TMAP APK。

### 进程门控教训（源库 README 明文记录）

「**进程 gate 不是用户开关的家**」：manager 只在周期里重估 gate，进程卡在 `CarrotEnabled` 后面会
造成 App 连上来的瞬间起不来（源库实录 "7705 未激活" 故障）。正确分层：骨干进程 `always_run` +
`restart_if_crash`，用户开关做成**行为开关**由消费者每 tick 自查，card 侧在 `params_thread` 刷新
做到免重启生效。→ mate/carrot 编排照此对齐。

### GPS 仲裁参考实现

`gps_sources.py:20-32,78-84`：`external_navi > phone > device`，各 3s 新鲜窗，phone 需
accuracy<15m；纯函数、无 Params 无时钟、时间戳由调用方注入可回放。→ 本仓库 v6.4 naviGps
手机定位复述的仲裁逻辑应向其对齐。

## 2. 交通灯 signal_* 家族（12 模块 + 16 测试文件 ~213 用例 + 专用 CI workflow）

灯态三路来源，**无任何车机 CAN 灯态依赖**：

1. 主模型行为推断：modelV2 停车模型 x/v → stop/start_sign（carrot_functions.py:1123-1181）
2. 手机导航投影：`CarrotNaviStateSP.trafficState`（custom.capnp:934；左转绿灯 3 只信手机）
3. 摄像头观测（shadow 进程写 /dev/shm JSON）：经典颜色分类 / neural（CPU 或 qcom NPU）/ YOLOv8

行为面（signal_assist mode 0=off / 1=shadow / 2=control，全默认关，params_keys.h:704-777）：

- **红灯预减速**：housing_range 几何估距 25-140m（signal_stop_prepare.py:74-105），红组确认
  ≥4 帧且 ≥0.6s → 只降 `output_a_target`：温和 cap -0.5 m/s²，雷达无重叠且停车包络落在距离区间
  才升级 -1.2，RAMP 0.25 缓入（longitudinal_planner.py:701-747）。
- **绿灯起步否决**：红→绿确认才释放；红灯停住置 hold，hold 把 stop_model_x 置 0（只 release
  不直接授权加速）（signal_start_guard.py:294-307；carrot_functions.py:1541-1585）。
- **路口策略**：转向灯 turning → 红灯不挂 hold 不 prepare；高速（roadCategory 0/1）挂起；
  掉头 yaw>1.5° 拒入（signal_assist.py:178-181；signal_stop_prepare_runtime.py:107）。
- **shadow 纯观察者**：`control_enabled` 恒 False，绝不改 v/a，证据走 cloudlog 上传链路
  （signal_shadow.py:1-90）。
- YOLO 模型是**仓库内资产** `sunnypilot/assets/vision_models/signal_light_detector.onnx`
  （sha256 校验装到 /data/signal-yolo-shadow/），OpenCV DNN CPU 推理 416 squash，
  **≤2Hz + 25% CPU 占空**预算（signal_yolo_shadow.py:24-66）。

移植门槛唯一在**摄像头几何**：`signal_geometry.py:95-106` 已抽象参考帧但只认 comma 3/3X，
BYD 需标定自己的参考帧。弱算力降级路径：保持 mode 0，只吃第 1、2 路。
「shadow→control 两级灰度」结构适用于本仓库任何灯态类新功能。

## 3. 纵向控制功能集（明显针对中国路况）

| 功能 | 机制要点 | 默认 | 文件 |
|---|---|---|---|
| Curve Speed | 纯视觉曲率恢复（ωz/v），三节点中值 + 距离包络提前减速 + 快收紧慢释放；Gentle/Normal/Sporty = 横加速上限 ×0.85/1.0/1.1 | Profile=1 | curve_speed.py:87-194, curve_speed_profile.py:19-31 |
| Curve Speed Learning | 学「曲率→驾驶员实际舒适横加速」：24 对数桶 + **PAVA 单调拟合**，先验 (0.001,1.5)→(0.1,2.9)；只在手动/巡航>5m/s/无前车/无灯采样，刹车触发 nudge 0.15；数据存 param `CurveComfortData` JSON | 关 | curve_speed_learning/learning.py:20-33,101,187-195; runtime.py:197-216 |
| Lead Forecast | modelV2 leadsV3 的 **10s 速度轨迹替换** MPC 指数外推；慢速 lead 禁「预测加速」+ LaunchGate 起步解禁；radar lead 需 track 匹配（±5m/±2m/s）且前 3s 实测 aLeadK 交接 | **开**（含 Radar） | lead_forecast/forecast.py:9-36,66-112; 注入点 longitudinal_planner.py:810-813 |
| Set Speed Assist (e2e_set_speed) | e2e 候选「只抬不压」到 chill 地板；弯道/减速计划 fade→lift 归零 = 更滑行 | 开 | e2e_set_speed/controller.py:9-26,59-65 |
| Cruise Coasting | 只松超速刹车不给油门；`_coasting_vetoed` 十条否决门（reset/非 op long/MPC 非 cruise/油门/刹车/standstill/softHold/should_stop/变道/有 lead） | 关 | longitudinal_planner.py:313-351; controlsd_ext.py:94-98 |
| section_average 区间测速 | SDI(nSdiType=4) 限速 + 自身里程积分，低均值攒时间、1km 视界兑换超速额度 | ―─ | section_average.py:1-18,62-70（carrot_serv 消费） |
| traffic_mode 排队 | 低速专用 profile：时距 0.75s / 舒适刹车 0.35x，长按距离键切换 | 关 | traffic_mode.py:9-43 |
| traffic_stop 红绿灯停车 | E2E model stop 点 × 静止模型 lead 匹配（2m 偏置 5 帧确认），**只作 MPC 障碍修正不改规划** | ―─ | traffic_stop.py:11-52 |
| deceleration_source | 减速来源分类（cam/section/bump/police/waze/road/turn/route/school/gas/vturn/model + hda 系），**纯 UI 文案/颜色**，分色区分手机 vs 车机 CAN 导航 | ―─ | deceleration_source.py:21-58,66-89 |
| lead_tracking | StarPilot 系 LeadDetector（跟踪/跟随一致性滤波、radarless hold 0.45s），供 CEM 用非控制输出 | ―─ | lead_tracking.py |
| lead_brake_lights | road camera RGB 裁剪检测前车刹车灯，`control_permission: False` 硬编码 = 纯显示/记录 | 关 | lead_brake_lights.py:1-14,140-167 |

**移植评估**：除 `carrot/radar/radarcan.py`（车型 radar_interface 重建）、deceleration_source 的
hda 系（现代 0x4BE CAN）、cluster（需 USB 外屏硬件）外，其余输入均为标准消息
（modelV2/radarState/carState/controlsState/params），**可直接搬**。traffic_stop 的「只做障碍修正」
低侵入接法适合 BYD 首轮验证。

## 4. 设备适配基建（功能面）

### 4.1 虚拟 sensord / chassis yaw（详见 `virtual-sensord-porting-plan-2026-11-28.md`）

本轮补充确认的功能细节：

- 门控严格互补（process_config.py:99-104）：`virtual = onroad && !imu_present() && VirtualSensordEnabled`，
  `real = onroad && (imu_present() || 未开虚拟)`——任何时刻恰好一对发布者，杜绝双源打架。
  `imu_present()` 探 sysfs LSM6DS3，**探测失败保守视为有 IMU**（:81-88）。
- 合成（sensor_synth.py）：yaw ← CAN carState.yawRate，**brand==hyundai 且 CHASSIS_YAW_RATE
  extFlag 且非 100.0 哨兵且 <10 rad/s 才认**（:62-71）；gyro = camodo roll/pitch + CAN yaw 覆盖
  z 轴（:22-40）；accel = [9.81, vEgo·yawRate, -aEgo]（:43-59）；source=velodyne（locationd
  接受但排除出撞击检测白名单）。`ImuCalibrationEnabled=1` 时直接退出（virtual_sensord.py:67-69）。
- chassis_yaw 注入法（chassis_yaw.py:13-30）：yaw 旋转进设备系后以 **yaw-only 观测**注入
  PHONE_GYRO，roll/pitch 方差放大到 1e6 主动屏蔽（宁可不要也别信错）；每帧读 param
  `ChassisYawAvailable`（locationd.py:259-263）。
- 互斥校验链完整：合成 gyro 仍走 ROTATION_SANITY_CHECK + camodo yaw 交叉校验，vEgo<1 m/s 豁免
  （gyro_crosscheck.py:19-37，停车打方向车身扭转误触发）。
- **BYD 接口就在那个 brand 白名单**：加 BYD 分支 + fingerprint extFlag，整套无 IMU fallback 现成。
- 测试：test_virtual_sensord_contract.py（时间戳/source/门控互斥/符号锁定）、test_chassis_yaw.py。

### 4.2 自愈分层（自动 vs 人工要分开）

- `recovery/server.py`（2592 行）**不是自动监控器**，是人工应急后门：PTY shell + git pull/reset/
  工厂重置 + tmux 日志抓取 + cloudflared 隧道 + 远程重启；`CarrotRecoveryEnabled` 默认 0
  （process_config.py:284-287），README 明说只在可信网络开。第三方回传目的地默认全空。
- **自动症状处置在 UI 侧**（system/ui/lib/application.py）：
  - RLSW 哨兵：从 **ELF symtab** 定位 LOCAL 符号（dlsym 拿不到），每帧 ctypes 直读矩阵栈计数器
    （0x668/0x66C/0x670 须 1≤ctr≤cap 且矩阵槽非零），不健康 → 记帧号（定位触发事件）→
    `os._exit(1)` 让 manager 重拉，不黑屏卡死（:356-435, 965-971）。
  - SIGSEGV bailout：signal-safe dump 栈 + 快照 RLSW 后 `os._exit(1)`，不留尸体进程（:451-492）。
  - ui 进程 watchdog_max_dt（process_config.py:415-416）。
- `system_monitor`：/proc 无阻塞采样（CPU/每核/内存/磁盘/网络），按 carrot 线程拆 CPU 占用，
  进程存活读 `/proc/<pid>/stat` 内容**防 pid 复用**（system_monitor.py:8-11）。

### 4.3 无相机自动禁用 DM（BYD clone 即插即用）

dmonitoringmodeld.py:28,126-143：VISION_STREAM_CABIN 连接失败满 60s = 无驾驶摄像头硬件
（clone C3/C4s 两种出货），翻转用户级 `DisableDM` 并退出，manager 的 dm_process 门下一周期停
两个 DM 进程。注意：装回相机需用户手动关回 DisableDM。

### 4.4 xiaoge BSD 双源融合（ONNX 生命周期范本）

- 数据源是 openpilot 自己的相机（wide→BSD 分类 / narrow→车道分类，v_asm_server.py:726,860），
  非第三方盒子。模型 352×352 三分类，**CPU 推理 + EMA 平滑 + 0.15 滞回**（v_asm_inference.py:135-167）。
- 生命周期：`OnnxBsdEnabled` 变更 → `bsd_generation+1` → **锁外** load/unload
  （v_asm_server.py:301-331）；generation 检查防在途推理发布过期结果（:742-753）。
- 门控：双车侧持续监测、无速度门，仅要求 modelV2 车道宽≥2.0m 且该侧已配置多边形（:572-598）。
- **双源分记再合并**：card.py:349-371 把 OEM 信号与 ONNX 推断分别写 `leftBlindspotOem/Onnx`
  再合并进 `carState.leftBlindspot`——来源可追溯，BYD 接原厂盲点 CAN 时套此模式。
- 结果发布走 `customReservedRawData0`（type=xiaogeVision，含 lane/blindspot by-side 时间戳）。

## 5. 明确「别学」清单

- **radar_motion/ 12k 行**：源库 README 自证上游也是**离线/验证工具链**，行车路径只消费
  `radar_motion/lane_change_gap.py`（carrot_functions 的变道间隙逻辑）。整包搬 = 搬死代码。
- **cluster/ 33k 行**：USB 外屏第二屏应用（gadget + TuringUsbDisplay JPEG/H264），产品决策不移植；
  其 `cluster_view/` 子集（1151 行，HUD 叠屏，param `ClusterHud`）若要参考也仅值其形态。
- **cweb_push.py**：每 5s 向第三方 POST {deviceId, ip, port}，URL XOR 混淆存盘——源库明确
  「不做显式决策不移植」（隐私/出网面）。本仓库 Mate 的 mDNS 方案（v6.3.1）是不出网的等价替代，
  保持此姿态。
- **recovery/server.py 无认证 PTY**：默认关 + 仅可信网络。本仓库如需同类通道，必须先过认证设计。

## 6. 方法论观察（功能侧）

- **README 即对等地图**：`sunnypilot/carrot/README.md`（198 行）逐模块记录 ported / 有意不移植
  及理由（含上游体量，方便 scoping），本仓库 carrot 尚无此文档。
- **audit_param_consistency.py**：交叉核对 params_keys.h / config.py / nav_params.json，把
  「UI 有开关但没人读」的死旋钮全报出来；加设置前先跑——「无消费者的旋钮就是假旋钮」。
- **capnp 契约守卫**：`test_capnp_contract_guard.py` 断言 CarState 新字段 ordinal 只追加且
  为本 fork 保留（car.capnp @71 后追加 vCluRatio/speedLimitDistance/logCarrot）。
- **开关默认值纪律**：灯态全家、YOLO、LeadBrakeLights、TrafficMode、Coasting、ClusterHud、
  RecoveryServer 全默认 0（shadow/试验先攒证据）；LeadForecast、ExperimentalModeSetSpeed
  验证充分后才默认 1。

## 7. BYD 移植分层表（本轮最终裁定的索引）

```
第一梯队 · 纯逻辑/标准消息/直接对症
  ├ virtual sensord BYD 分支（brand 白名单+extFlag，见 §4.1 + porting-plan 旧文）
  ├ section_average 区间测速（吃 7706/7714 SDI 供数，mate 链路现成）
  ├ traffic_mode / traffic_stop（低侵入 MPC 障碍修正接法）
  ├ lead_forecast（vision-only 分支先行，radar 匹配按 BYD radar_multitarget 校准）
  ├ curve_speed + PAVA learning（BYD 车重不同，正需自学习）
  └ e2e_set_speed / coasting veto（行为门控模板）

第二梯队 · 同源分叉 diff 即得（见 §1）
  ├ carrot_navi_fusion / coordination / gps_sources / cereal laneHD+媒体
  ├ 7714 v2 协议对齐（mate 对端 = 补丁版 TMAP APK）
  └ 进程门控分层重构（always_run 骨干 + 行为开关）

第三梯队 · 需补前置件
  ├ signal_* 全家（先标定 BYD 相机几何参考帧；先上 shadow）
  ├ xiaoge BSD 双源模式（接 BYD 原厂盲点信号）
  ├ DM 无相机自动禁用（即插即用）
  └ RLSW 哨兵 + SIGSEGV bailout + coredump 取证（本仓库 UI 同为 raylib wheel 即可搬）

不学：radar_motion 整包 / cluster / cweb_push / 无认证 recovery
```
