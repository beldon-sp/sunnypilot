# BYD Song Plus DM-i — 横向/纵向控制调试记录（2026-12-05）

设备：comma `tici`（C3L clone）· sunnypilot `v2026.003.000` · 分支 `byd-tici` · 车型 `BYD_SONG_PLUS_DMI_22`
访问：`ssh comma@172.20.10.2 -i /Users/wujiafu/Documents/op/menmen.key`

## 0. 报告症状（开车时）
- **横向**：方向盘抖动、左右画龙、压线不居中。
- **纵向**：要踩油门才上速、有时不自动加速；（v3 后新增）**右转/弯道不减速、加速过快**。

## 1. 环境与排障要点（避免重复踩坑）
- 参数**持久化在 `/data/params/d_tmp`**（不是 dpsc）。INT 参数是 ASCII 文本；**跨进程 `Params.put` 不会刷新运行时 `mem_params` 共享内存**，改这类参数要么走 UI，要么直写 d_tmp + 重启。
- cereal 以 **`openpilot.cereal`** 导入（顶层 `cereal` 是残缺副本，SubMaster 会 KeyError/卡死）。venv：`/usr/local/venv/bin/python`。
- 本 fork 把 `LiveParameters` 改名 **`VehicleParameters`**，service 名 **`vehicleParameters`**；无 `liveParameters`/`lateralCalibration`/`lateralControlState` 独立服务——`lateralControlState` 在 `controlsState` 里。capnp 反序列化用 **`with Cls.from_bytes(b) as x:`**。
- 扭矩 PID 的 **kp/ki/kf 不在 `CP.lateralTuning.torque`**（`deprecated.kp/ki/kf=0`）；真实增益在 **`openpilot/selfdrive/controls/lib/latcontrol_torque.py`**，且 **byd 强制 `ki=0`**。`CP.mass` 在本 fork 为 None（模型字段移出 CarParams）。
- `controlsd` 被绑单核 **core 4**；本端口注释：card 停发 0x316 会让 EPS 锁 ADAS 故障 → **不要热杀 card**，用重启/点火 off→on。
- 排除项：非过热（锁满频、idle 42%）、非标定（`VehicleParameters` valid，learned steerRatio≈18.0、stiffness≈0.98、angleOffset≈-0.1°）、override/NN/jerk 全关、BYD 横向代码上次改动是 11-22（release），非当日。

## 2. 遥测证据（采集脚本）
采集：`/data/v2_capture.py`（长驻，已装开机自启），输出 `/data/v2_log.csv`、`/data/v2_capture.out`。
列：`t,engaged,vEgoKph,cruiseKph,accelGap,gas,brake,standstill,resume,plan_aTarget,plan_shouldStop,cc_longActive,cc_enabled,cc_accel,cc_jerk,lead_dRel,lead_vRel,lat_ctrl_mode,desiredCurv,cc_torque,cc_steerAngle,meas_steerAngle,drv_torque,lat_err,lat_cmd,lat_sat,NOACCEL,SHAKE`。
`NOACCEL` = engaged ∧ 无油门刹车 ∧ 非静止 ∧ (cruise-vEgo)>1 ∧ aTarget>-0.1 ∧ cc_accel<0.1。

关键读盘（v2 后那次完整行驶）：
- 直道 std(meas_steerAngle)：30-40kph ≈ **2.4°**，40-50kph ≈ **0.76°**，0-20kph 大 → **低速慢幅画龙**。
- `desiredCurv` 极平滑、`lat_sat` **恒 0（从不饱和）**、`|ΔmeasSA|>40°/帧` 毛刺 **= 0** → 排除感知抖与方向盘角/CAN 噪声；判定为**扭矩环过冲/欠阻尼**。
- 左右弯道对称：cc_accel 右 max 0.70 / 左 0.64；左弯道事件更多（n 2281 vs 794）→ "右转加速过快" 非左右 bug，而是**弯道里 OP 持续加速回巡航**。
- 待办信号：`lead_dRel` 全程 nan（合成前车未进 radarState）、**NOACCEL ≈ 10%（1481/14450）**、`|cc_jerk| p95=8.58 max=12.7`。

## 3. SCC-Vision 为何「缓弯不减速」（根因）
`openpilot/sunnypilot/selfdrive/controls/lib/smart_cruise_control/vision_controller.py` 是状态机，触发阈值：`_ENTERING_PRED_LAT_ACC_TH=1.3`、`_TURNING_LAT_ACC_TH=1.6 m/s²`。**中/缓弯 lat-acc < 1.3 → 状态停在 ENABLED → `a_target=a_ego`（不减速也不限速）** → OP 顶回巡航速度。开关 `SmartCruiseControlVision`/`ExperimentalMode` 其实都是 1，问题在阈值太高、且曲率用 `abs()` 故左右无差别。

## 4. 改动（v1→v4，仓库+设备同步，均 py_compile，备份 `.bak-vN`）
| 版本 | 文件 | 改动 | 治什么 | git |
|---|---|---|---|---|
| v1 | `opendbc …/byd/interface.py` | steerActuatorDelay 0.3→0.15；deadzone 0.1→0.05；非转向态增益 +0.3→0.0；longDelay 0.4→0.25 | 画龙/抖动 | 子 `20f31be8` / 主 `709dce4fd` |
| v2 | `…/byd/interface.py` | 禁用 siglin 非线性力矩模型（走 stock 线性） | 偏置/泵振 | 子 `2be1356c` / 主 `4f397741b` |
| v3 | `latcontrol_torque.py` + `interface.py` | **BYD 横向 kp ×0.7**；deadzone 0.05→0.10 | 低速过冲画龙（**体感大幅好转**） | 子 `6d1977d2` / 主 `dd62fa097` |
| v4a | `vision_controller.py` + `smart_cruise_control.py` + `longitudinal_planner.py` | **BYD 门控**：`SmartCruiseControl(CP.brand)`，SCC-Vision 阈值 ×0.55（1.3/1.6→~0.7/0.9，缓弯也减速） | 弯道不减速/加速过快 | 主 `4494c6756` |
| v4b | `…/byd/interface.py` | longDelay 0.25→0.40；`LongitudinalPersonality 2→1`（参数） | 出弯猛冲/高 jerk | 子 `f2e90ba9` / 主 `4494c6756` |

设备文件：
- `opendbc/car/byd/interface.py`（v1-v4b）
- `openpilot/selfdrive/controls/lib/latcontrol_torque.py`（v3）
- `openpilot/sunnypilot/selfdrive/controls/lib/smart_cruise_control/{vision_controller,smart_cruise_control}.py` + `lib/longitudinal_planner.py`（v4a）
- 参数 d_tmp：`LongitudinalPersonality=1`、`AutoCurveSpeedFactor=85`（120→85）
- 自启钩子：`/data/openpilot/launch_openpilot.sh` 加 `( setsid /usr/local/venv/bin/python /data/v2_capture.py >/data/v2_capture.out 2>&1 & )`（刷机覆盖后需重加；脚本本体在 `/data` 不受影响）

生效链：interface.py→CarParams（card 重启重算）；latcontrol_torque→controlsd；vision/longitudinal_planner→plannerd。统一**重启 + 点火 off→on** 全部加载。已确认重启后：`longDelay=0.40 steerDelay=0.15 deadzone=0.100`，`VehicleParameters` valid。

## 5. 当前状态 / 待办
- ✅ 横向 v3 后**明显好转**；v4 弯道减速改动已上线，**待本次行车复测**（右/缓弯是否提前收油）。
- ⬜ v3 那次 0-20kph 直道 std≈26° 仍偏大 → 极低速可能还在摆或混入转弯，待 v4 drive 数据确认。
- ⬜ **v5（纵向未解）**：`lead_dRel` 全 nan + **NOACCEL ~10%** → BYD 合成前车没稳定进 `radarState`，AlphaLongitudinal 会话门拿不到雷达 → 偶发不上速。查 `opendbc …/byd/radar_interface.py`（0x109 合成）+ carcontroller `_update_longitudinal` 的 `session_active`。
- ⬜ v4 drive 跑完拉 `v2_log.csv` 复看 NOACCEL/弯道减速量化。

## 6. 常用命令
```
# 手动起采集（重启后其实已自启）
ssh comma@172.20.10.2 -i …/menmen.key 'cd /data && setsid /usr/local/venv/bin/python /data/v2_capture.py >/data/v2_capture.out 2>&1 </dev/null & echo ok'
# 拉日志
scp -i …/menmen.key comma@172.20.10.2:/data/v2_log.csv ./debug_docs/v2_log.csv
# 回滚设备某版本
ssh … 'cp <file>.bak-vN <file>'   # v1..v4 各有 .bak-vN
# 仓库回滚：git -C opendbc_repo / git 对应 commit
```

---

## 7. 续：标定后复测 + 纵向反转（同日下午）

复测症状：① 车速上不去、不跟 ACC 设定（路况好也不爬）；② 红绿灯停车太靠前/压人行道；③ **重做相机标定后车道居中仍偏右**。

### 7.1 关键反转：issue1/2 不是雷达，是 `ExperimentalMode`
实测 `longitudinalPlan.longitudinalPlanSource = e2e`，且 `cruiseState.speed` 取自 `ACC_HUD_ADAS.SetSpeed`（巡航目标其实读对了）。
→ `ExperimentalMode=1` 让纵向走**模型 e2e 加速轨迹**，**不跟踪设定速度** → 空旷路 `aTarget≈0.035`、低于巡航 19kph 也不提速；shouldStop 时 vision 停点 → 太靠前。
→ **修正：`ExperimentalMode 1→0`**（设备参数已写，需 plannerd 重启生效）。可逆。之前怀疑的「radar lead 全 nan」很可能是**采集字段读错**或那几段**本就没前车**（parked 时 `hasLead=True`）→ 雷达未必坏。

### 7.2 issue3 偏右：标定已生效、且无居中偏置参数
- `CalibrationParams` mtime = **当天 08:25** → 重标定**确实写入了**，但仍偏右 → 非“没存上”。
- grep 本 fork **没有任何 lane-offset / steering-angle-offset 参数**。
- 最可能根因：**v2 关掉 siglin** 去掉了厂商 siglin 的**左右非对称路拱补偿**（f5 vs f5·f6、f3 vs f7，中国靠右路面右倾）。`dCurv≈0/lat_err≈0` 也符合：按已被右拽影响的结果闭环，所以误差小但位置偏。
- v3（kp×0.7+deadzone 0.10）治好了“抖/摆”，所以 v2 关 siglin 对“抖”其实无关，反而带出“偏右”。

### 7.3 采集脚本升级（`/data/v2_capture.py`，已自启）
- `laneOff` 修正：本 fork **ego 车道线是 `modelV2.laneLines[1]` 与 `[2]`**（[0]/[3] 是相邻线）；旧版误用 [0]&[1] → 恒 ≈-3 无效。新值 `laneOff=(ll[1].y[1]+ll[2].y[1])/2`（**正=偏右**）。
- 新增 **`hasLead`**（取 `longitudinalPlan.hasLead`）判断雷达是否真有前车。
- 现表头尾列：`…,NOACCEL,SHAKE,laneOff,hasLead`。

### 7.4 本次（重启后）待验证清单
1. `ExperimentalMode=0` 后：路况好是否**跟设定速度爬升**、**停车点正常**（→ 修 issue1/2）。
2. 直道 `laneOff` 稳态均值：偏右多少 / 还是偏左（→ issue3 量化）。
3. `hasLead`：跟车时是否为 1（→ 判定雷达是否真坏）。

### 7.5 决策树
- 若关掉实验模式后**仍不提速** → 才真正查 AlphaLong 链路（雷达合成/`radar_interface`/0x109 + carcontroller `_update_longitudinal` 的 `session_active` 门）= 原 v5。
- 若 `laneOff` 稳态**偏右** → 先**回退 v2（重新启用 siglin 路拱补偿）**复测；仍偏 → 支架几何 → 加手动 steering/lane 偏置（需小改代码，无现成参数）。
- 若 `hasLead` 长期 0 且跟车异常 → 雷达确坏，转 v5 修合成。

### 7.6 配置/改动增量（device-only，未提交 git）
- 参数 d_tmp：`ExperimentalMode=0`、`LongitudinalPersonality=1`、`AutoCurveSpeedFactor=85`。
- `/data/v2_capture.py`：laneOff(1&2) + hasLead（脚本本体在 `/data`，刷机不丢；自启钩子在 `/data/openpilot/launch_openpilot.sh`，刷机被覆盖需重加）。
- git 仍停在 v4：子模块 `f2e90ba9` / 主仓库 `4494c6756`。

---

## 8. v5 收尾（同日更晚）：数据丢失事故 + e2e 认知纠正 + 最后一次行车

### 8.1 §7 的 ExperimentalMode→e2e 推断【错误，已作废】
设 `ExperimentalMode=0` 并重启后，live 仍是 `longitudinalPlanSource = e2e`。
→ **e2e 是本 fork（现代 openpilot）的默认纵向源**（`longitudinal_planner.py` 里 `self.source = best`，在 cruise/sccVision/sccMap/sla/e2e 里取最小 v_target，e2e 常胜出），**与 ExperimentalMode 无关**。"不跟设定速度/不提速"不能靠关实验模式解决。

### 8.2 新线索（待干净数据确认）
- live 探针 `longitudinalPlan.vCruise = None` → 很可能巡航目标没传进 planner = "车速上不去/不跟设定"真因。
- 停车太靠前：`long_mpc.py STOP_DISTANCE=6.0` 是跟车间距；红/人行道无前车时走 vision/road-edge 停线，**停线余量太紧**——无现成参数，需代码/标定。

### 8.3 采集数据丢失事故（教训）
本圈 `/data/v2_log.csv` 仅 602 行、`engaged=0` → **被多个采集进程用 `w` 打开互相覆盖**（boot 钩子 + 我反复手动起没清干净 = 2+ 实例）。
→ 修复：`/data/v2_capture.py` 加 **`fcntl.flock` 单实例锁**（多余实例直接退出）+ **不中途截断**（仅超 200MB 轮转到 `.prev`）。boot 钩子只起 1 个。

### 8.4 v5 决策（用户要求：保留 AlphaLongitudinal，不交回 DiPilot）
| 项 | 决定 | 治什么 |
|---|---|---|
| 居中偏右 | **重新启用 siglin**（回退 v2）恢复路拱非对称补偿；v3 的 kp×0.7+deadzone 0.10 仍防摆 | 偏右/不居中 |
| 纵向提速 | **保留 `AlphaLongitudinal=1`**；`LongitudinalPersonality → 2`（更积极够设定速度） | 不跟设定速度 |
| 不交回原厂 | 否决"关 AlphaLong"方案（用户不需要 stock ACC） | — |

### 8.5 当前设备状态 / commits
- 子模块 `d16f0200`（v5 re-enable siglin）/ 主仓库 `09149fbb4`（bump）。已推送。
- device d_tmp：`AlphaLongitudinalEnabled=1`、`LongitudinalPersonality=2`、`ExperimentalMode=0`（无关紧要，可留 0 或恢复 1）、`AutoCurveSpeedFactor=85`。
- 已触发重启加载（siglin 进 card 重算、Personality、flock 采集自启）。
- 备份链：`interface.py.bak-v1..v4`、各文件 `.bak-vN`；回滚 = 还原对应 `.bak` 或 `git checkout`。

### 8.6 最后一次行车要验证/采集
1. 居中：直道 `laneOff`(已用正确 ego 线 1&2) 均值与符号 → 判定 siglin 回退是否消除右偏。
2. 提速：跟设定速度情况；`longitudinalPlan.vCruise`/`plan_aTarget`/`accelGap` 关系。
3. 停车：shouldStop 时 `hasLead`/`lead_dRel` → 区分 vision 停线(太靠前) vs 跟车停。
拉回：`scp …:/data/v2_log.csv ./debug_docs/v2_log_v5.csv`（现单实例，数据不再被冲）。

### 8.7 下一步（拿到干净数据后）
- 若 `vCruise` 仍 None → 查 pcmCruise 路径 v_cruise 注入（carstate `cruiseState.speed` → planner）。
- 若停车仍太靠前 → 加/调 stop-line 余量（roadEdge 停止目标）。
- 若居中仍偏右（siglin 回来也没用）→ 改判支架几何/模型偏，上手动 steering/lane 偏置（无现成参数，小改代码）。

---

## 9. 会后数据分析（2026-12-05 晚，离线 qlog/rlog 批量解析，130 段）

数据：logs/2026-12-05/realdata（qlog 无 modelV2，laneOff 用 rlog）。路线→版本映射（按 initData.wallTimeNanos + 提交时间）：
route13=v0(06:52)、14/15=v1/v2、16=v2、17=v3(07:55)、18=v4a(08:14)、19=v4b(08:23)、1a=v4b、1b/1c=v5(09:03)。
脚本：`debug_docs/analyze{,2,3,4,5}_20261205.py`，汇总 `debug_docs/analysis_20261205.json`。

### 9.1 问题2+4 同根因：planner min-accel 仲裁中 e2e 无条件参战
`longitudinal_planner.py:117-121`：`candidates=[(a_mpc,mpc), (a_cruise,cruise), (a_e2e,e2e)]`，**按最小 aTarget 取胜**；`a_e2e = modelV2.action.desiredAcceleration`（modeld.py:72-83 生成），**无 ExperimentalMode 门控**（stock OP 只在实验模式用 e2e）。
- 低于巡航时模型 desired accel≈0（甚至负）→ e2e 恒压住 cruise 追赶加速。
- 实锤案例（v4b，"低于巡航+无前车+无踏板"过滤，analyze5）：
  - 19/3 t=227.5：巡航 50、实速 27.8（gap +22 kph），src=e2e 100%，aT=-0.57，**8s 不提速**。
  - 19/4 t=263：gap +29.4，e2e，aT=-1.2，8s 不提速。
  - 19/4 t=242：gap +15，首个正加速延迟 5.58s。
  - 18/3 t=185.5：SET 后 e2e 立即 -2.17（弯道减速场景，SCC-Vision v4a 参与，合理）。
- 全程量化（phase1）：below_cruise_frac 0.46~1.0，below 时 aTarget 均值 ≈ 0.00~0.08 m/s²。
- "SET 后等一会才控车"主要是同一机制在接管瞬间的表现：横向 latActive 0~0.1s 即生效，纵向却先 coast/soft-brake。
- 次要因素：BYD session 门（carcontroller `_update_longitudinal` 要求 radar bus2 帧 AccControlActive && AccReqNotStandstill）偶发 1.3~1.9s 才放行 longActive（v0/v2/v4a/v4b 各 1-2 例）。大延迟案例多为油门 override 恢复（gas=1 → longActive=0），非 bug。
- 注意测量陷阱：engage"正加速延迟"需带 cruiseKph 上下文过滤，超巡航时减速到设定是正常行为（18/4 t=246 即此类误报）。

### 9.2 问题1 停车太前：两条机制
- **e2e 无前车停线**：19/4 t=273 实锤（无 lead、无踏板、src=e2e、aT_min=-1.2 停住）。停点由大模型 plan 决定，无余量参数（modeld `action.shouldStop` 直接透传）。日志无法量化压线米数，需实车标注红灯点位。
- **跟车停距离偏紧**：1c 直行排队 stop 时 radar dRel 稳定 2.2~3.8m（40 例），而 long_mpc `STOP_DISTANCE=6.0`（gap 目标）→ 实际停车 gap 明显小于 6m，需核对 radar dRel 原点/MPC 收敛。
- v4b/v5 无人为踏板的 OP 停车各仅 1 例入样本（其余多为跟车/用户刹车），样本少，待补采（v2_capture 加 `modelV2.action.shouldStop/desiredAcceleration`、leads v3 x）。

### 9.3 问题3 偏右：量化 + 根因确认
- 符号核对：modelV2 y 正方向=向右（ll1≈-1.4 左线、ll2≈+2.1 右线）；laneOff=(ll1+ll2)/2，**正=车道中心在右=车偏左；负=车偏右**（debug 文档 §7.3 的"正=偏右"说法反了）。
- 直道（|steer|<3, vEgo>8, active）laneOff 均值：v0 +0.139（偏左 0.14，std 0.34 画龙）；v2/v3 **-0.12（偏右 0.12m，siglin 关）**；v4b -0.05；**v5（siglin 回开）-0.07（残留右偏 0.07m）**，std 0.27 游走仍大。
- 结论：v2 关 siglin 造成右偏被数据证实；v5 回开消掉一半，剩余 0.07m 偏置 + ±0.27m 游走 = 用户仍觉"偏右、保持不理想"。
- 根因方向：BYD 横向强制 ki=0（无积分）→ 常值偏置无法收敛；游走大与 kp×0.7 欠阻尼/低速有关。

### 9.4 修复建议（均需设备部署+实车复测，No-Go 门禁不变）
| 问题 | 建议 | 风险 |
|---|---|---|
| 2+4 | planner：`v_ego < v_cruise-1 且无 lead 且 a_e2e > -0.3` 时把 e2e candidate 下限抬到 0（`max(a_e2e, 0.0)`），保住"模型主动刹车/红灯停"不受影响 | 低；仅影响低于巡航无前车窗口 |
| 1 | 先补数据：v2_capture 增采 modelV2.action/leads v3，实车标注红灯点位后再定停线余量方案；核对 STOP_DISTANCE 与 radar dRel 原点 | — |
| 3 | 先复测 v5 laneOff（已 0.07）；若仍偏右→试小 ki（如 stock 的 0.1 倍，带 anti-windup）或手动 lane 偏置 | ki 回调可能复现画龙，需 A/B |
| 4 | session 门 1.3~1.9s 放行延迟：可评估放宽回 AccControlActive 单条件（原实现因 standstill-hold 误放行而收紧，改前需确认 standstill 场景） | 中；涉 standstill 控车语义 |

---

## 10. 修复部署（2026-12-05 10:06，commit 2914676c5，本地 byd-tici 未推送）

### 10.1 修复 1：e2e catchup gate（问题 2+4）
- 新增 `openpilot/selfdrive/controls/lib/e2e_catchup.py`（纯函数，无重依赖），`longitudinal_planner.py` 在 accel_boost 之后、candidates 仲裁之前调用。
- 分档逻辑（仅"低于巡航 1m/s+ + 无前车 + 非 standstill + 模型无 shouldStop"窗口）：
  - 模型未主动刹（a_e2e > -0.3）→ e2e 下限抬到 `self.a_cruise`，即 e2e 退出竞争、恢复 stock 的 min(mpc, cruise)（注：仅抬到 0 不够——e2e=0 仍会在 min 里赢过巡航正加速度，实测推演确认）；
  - 模型轻刹（-1.2 ~ -0.3）→ 下限抬 0（coast，不压速度也不加速进弯）；
  - 重刹 ≤-1.2 / shouldStop / 有前车 → 不干预；standstill 不干预（保持 2026-10-05 静止不自动起步决策）。
- 离线验证（19/1a/1c rlog 全帧回放门函数）：4052 帧抬到巡航追赶、1123 帧抬 0 coast、3403 帧不变。
- 单测 `test_e2e_catchup_gate.py` 9 例；controls 测试 26 passed（test_following_distance 因本机未编译 acados 收集失败，环境固有）。
- 坑：本 fork radarState LeadData 字段是 `present` 不是 stock 的 `status`，首版补丁写错已修正（rlog 回放时发现）。

### 10.2 修复 2：BYD 横向小积分（问题 3）
- `latcontrol_torque.py:46`：byd ki 0 → **0.1×KI=0.015**（stock 0.15）。
- 抗饱和：PIDController 积分钳位在输出限位内 + 既有 freeze_integrator（steeringPressed / vEgo<5 / safety limited）。
- 预期：-0.07m 直道右偏置缓慢收敛（量级估算 ~30-60s 常值误差收敛）；若画龙复发，A/B 回退点就是这一行（0.1→0.0）。

### 10.3 设备部署与验证
- 部署前差异核对：设备文件 vs 本地 HEAD 仅差补丁块（今日 v1~v5 热补丁已在本地提交，无覆盖丢失）。
- 备份：`/data/hotfix_backup_20261205/`（longitudinal_planner.py、latcontrol_torque.py）。
- 上传 3 文件 → 设备 py_compile OK → import 验证（gate(-0.57,...)→0.0）→ 重启。
- 重启后 manager 正常，pandad packet version mismatch 为最老 swaglog 已有的固有启动噪音；无新增 Traceback。
- **回滚**：`cp /data/hotfix_backup_20261205/*.py /data/openpilot/openpilot/selfdrive/controls/lib/` + 重启。
- 未推 origin/byd-tici，No-Go 门禁不变；下次出车重点复测：SET 后纵向响应、低于巡航追赶提速、直道 laneOff（v6 ki）、红灯停点（未改，预期不变）。

---

## 11. 四维深挖（2026-12-05 晚第二轮：横向/纵向/转弯/雷达，脚本 analyze6/7/8）

### 11.1 横向稳定性
- **v5 是当天最稳版本**：直道 laneOff -0.002m（几乎完美）、转矩 chatter p95 398 tq/s（v0-v4b 均 770-1150）、latErr 0.118。chatter 与居中都在 v5 收敛。
- **弯道系统性右偏 0.2~0.55m（新发现，方向无关）**：按曲率分桶，v4b 右弯 -0.235m；v5 双向 -0.35~-0.42m（样本 R≈145-167m、29-38kph）。直道无此偏 → 高侧向负载下出现方向无关右偏。疑似弯道内 lane line 检测偏移（模型自参考）或横向支撑不足，**需实车复核真伪**（仪表视角/摄像头）。
- **近直道满轨饱和实锤（ki=0 病理）**：19/5 t≈314.8，44.4kph、R=-352m、转角≈-0.9°、**tq=+300 满轨持续**；v3/v4a/v4b 曲线内 |tq|≥290 帧各数千。ki=0 无法吸收常值扰动（侧风/路面拱度）→ 比例项硬扛到满轨。v6（0.1×ki）已部署，若复测仍满轨 → ki 提到 0.2~0.3× 或查 FF 增益。
- 曲率符号约定：本 fork modelV2.action.desiredCurvature 与 steeringAngleDeg **异号为主（3416 vs 721）**，方向判读必须先对表。

### 11.2 纵向稳定性
- cmd jerk 逐版改善：p95 1.32(v0) → 0.94(v5)；|j|>2 计数 v4b 31 → v5 7。**命令层已经很平稳**。
- 稳态巡航无前车窗口 aEgo：v4b 均值 -0.129/std 0.503（e2e 压制呼吸），v5 +0.015/0.280。v6 catchup gate（10:06 部署）预期进一步收敛，待复测。
- OP 停车质量：maxDec -0.71 ~ -1.45 m/s²，柔和；有前车停车 gap 3.1~4.5m；无前车 e2e 停线无数据（待补采）。v5 1c 双 stop 窗口（340.8/342.8 等）是 v<0.5 阈值抖动伪影，非真实二次停车。
- src 分布 v5 已均衡：e2e 60% / lead0 28% / cruise 12%。
- 测量纪律：aEgo 差分 jerk 在日志采样率下噪声 ±14 m/s³ 级，**只能用 actuators.accel 命令差分做舒适性指标**。

### 11.3 转弯 / 左转
- 大转角段（|ang|>25°）OP 弯中减速 aMin -2.5 ~ -3.2 m/s²（v0 -3.24 最狠）——弯中减速偏大但物理合理；弯道减速来源待区分 SCC-M / e2e。
- 转向灯窗口 latActive 全程保持（ Assist-less 正常），窗口内 laneOff v3/v4a -0.22m（右变道起始+右弯主导，非异常）。
- disengage 9 次、多数 cause='other'（非刹车/大打轮/cancel）——建议下次出车抓现场确认退出路径。

### 11.4 雷达
- leadOne 几乎全为 vision-only（radar matched 0.6~9.1%）——0x109 合成 lead 出场率低，跟车决策实际由视觉主导。
- dRel 跳变（|Δd|>5m/0.5s）共 588 次（v4b/v5 各 110+）：track 换车/身份切换频繁，**但与 cmd-jerk 耦合 0%**——仲裁层已吸收，未转化为纵向冲击，降级为观察项。
- radar ghost（雷达有、视觉无，prob<0.3）仅 6~18 帧——误检极少。

### 11.5 拟人化优先级（下一轮迭代）
| 优先级 | 项目 | 动作 |
|---|---|---|
| P0 | 弯道右偏 0.2~0.55m | 实车复核真伪；真偏→查弯道 FF/latAccelFactor 拟合；伪偏→model lane 检测置信度 |
| P0 | 近直道满轨饱和（ki=0 病理） | v6 复测；仍满轨→ki 0.2~0.3× A/B |
| P1 | e2e 停线余量（压斑马线） | v2_capture 增采 modelV2.action/leadsV3 + 实车标注红灯点 |
| P2 | 雷达 track 切换 588 次 | capture 采 leadOne.vLeadK/切换瞬间 modelProb，评估长期稳定性 |
| P2 | disengage 'other' 原因 | 出车时复现一次抓 buttonEvents/状态 |
