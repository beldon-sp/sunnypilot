# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## 项目定位

本仓库是 [sunnypilot](https://github.com/sunnyhaibin/sunnypilot)（openpilot 的 fork），当前分支 `byd-tici` 是针对 **BYD 宋 PLUS DM-i (2022)** 的定制移植，运行在 **C3L 克隆机**（comma 3X lite clone，上报机型为 `tici`）上。主线之外还集成了 carrot/carrotpilot 的导航生态（carrot_navi / carrot_man / mate / mapd）。PR 基线是上游 `master`，本分支日常开发以 `byd-tici` 为工作分支。

## 常用命令

### 构建
- 通用构建：`scons -u`（增量构建，缓存目录 `/tmp/scons_cache`，设备端为 `/data/scons_cache`）
- 设备端构建：`cd openpilot/system/manager && ./build.py`（内存受限，按 `-j` → `-j4` → `-j1` 重试）
- Mac 上跑 scons 需先 `export PATH="$PWD/.venv/bin:$PATH"`（SConscript 会 shell 出裸 `python3`）
- capnp / cython / C++ 代码生成均由 scons 驱动，生成物在 `openpilot/cereal/gen/` 等目录，不要手改

### 运行
- 启动：`./launch_openpilot.sh` → 依次 source `launch_env.sh`（环境变量）→ `launch_chffrplus.sh`（激活 venv、拉起 manager）
- manager 是唯一入口，子进程定义见「架构」一节

### 代码检查（lint）
- 全量：`tools/op.sh lint`（底层是 `scripts/lint/lint.sh`：ruff / ty / codespell / 缩进 / shebang 检查）
- 快速：`tools/op.sh lint --fast`（跳过 ty、codespell 等慢项；post-commit hook 自动跑这个）
- 只跑某项：`tools/op.sh lint ty ruff`；跳过某项：`tools/op.sh lint --skip ty`
- 代码风格：缩进 2 空格（ruff `indent-width=2`），行宽 160；禁用 `time.time`（用 `time.monotonic`）等 ruff banned-api 规则见 `pyproject.toml`

### 测试
- 全量：`tools/op.sh test`（`tools/test_runner.py`，多进程 unittest）
- 单测：`tools/op.sh test <路径或模块>[::Class::method]`（支持目录/文件/点分模块名），加 `-k <子串>` 按 test id 过滤
- 部分测试文件可直接执行：`./openpilot/selfdrive/test/test_onroad.py TestChestnutOnroad`
- CI（Jenkinsfile）在真机 tizi/tici/mici 设备上跑 onroad/replay/pandad/camerad 等硬件测试，本地无真机时这些不可跑
- BYD 专用 bench：`scripts/byd_bench_gate.py` / `scripts/byd_replay_bench.py` + golden 基线 `scripts/byd_bench_golden.json`（横向/纵向回归门）

### Python 环境
- uv 管理（`uv sync`），Python 3.12.3；子模块 `msgq_repo` / `opendbc_repo` / `panda` / `rednose_repo` / `teleoprtc_repo` / `tinygrad_repo` 以 editable 装入
- 设备端运行时是 AGNOS rootfs 自带的 `/usr/local/venv`（与本机 uv venv 版本不同，设备 venv 是 openpilot 实际运行环境）

## 架构

### 进程模型
`openpilot/system/manager/manager.py` 按 `process_config.py` 启动/监控所有服务，三类进程：`PythonProcess`（`-m` 模块）、`NativeProcess`（scons 编译的二进制）、`DaemonProcess`。每个进程带一个 gate 函数 `(started, params, CP) -> bool` 决定启停。关键行为：

- **manager 不会自动重启死掉的常驻进程**——某进程 crash 后整条链路静默断掉，排障时要逐个查进程存活。
- onroad 进程组受 `deviceState.started` 门控（不是 ignition）；hardwared 的 `hardware_thread` 崩溃会导致永久 offroad（见「已知坑」）。
- BYD 特有 gate：`chassis_yaw`（brand=='byd' 时镜像 `ChassisYawAvailable` 供 locationd 启用 chassis yaw KF 观测）；`virtual_sensord`/`real_sensord` 严格互补（无物理 IMU 设备合成数据，默认关）。
- 本 fork 已禁用：`manage_athenad`、`uploader`（C3L 无 comma 云，省流量）、DM 进程组受 `DISABLE_DRIVER` 门控。

### 消息与数据流
- 全部进程间通信用 cereal（capnp）+ msgq pub/sub（`openpilot/cereal/messaging`，`SubMaster`/`PubMaster`）。**Python 里必须 `from openpilot.cereal import ...` 导入**，顶层 `cereal` 包是残缺副本。
- 主链路：`pandad`(CAN 收发) → `card`(车型接口/指纹/CarParams) → `carState` → `controlsd`/`selfdrived`/`plannerd`/`radard` → `carController` → panda safety → 执行器；`modeld`（NN）→ `modelV2` → planner；`locationd` 融合 IMU/GPS/轮速。
- sunnypilot 扩展包 `openpilot/sunnypilot/`：models（模型选择/下载，stock 与 tinygrad 双 runner）、mapd（Go 二进制，OSM 瓦片 + `OsmProxyUrl` 代理注入）、mads、sunnylink、navd、livedelay。
- carrot 移植 `openpilot/selfdrive/carrot/`：`carrot_navi` 永久占 TCP 7714 并经 cereal 发布导航数据；`carrot_man` 是 20Hz 聚合中枢（carrotNavi/carState → min() 决策 + 7705 发现广播），两者 `restart_if_crash=True`。
- mate `openpilot/mate/server.py`：局域网 WebSocket/SSE 事件推送服务（:8083），API 文档在 `openpilot/mate/API.md`。两级设备端开关（默认双关）：`MateEnabled` 进程总闸（manager should_run 每秒求值，0=不拉起、:8083 不可达；不进 /param_set 白名单）+ `MatePushEnabled` 发包闸（poller ≤100ms 刷 Hub cached flag，关=广播/mirror 停但 /state /health /param_set 保留，pushState 恒通）。UI 在设置 → 定制 → 导航。地图链路不经 mate（carrot_navi :7714 独立），两闸均不影响导航数据接收。

### 车型接口（BYD）
- 逻辑在 `opendbc_repo/opendbc/car/byd/`（interface / carstate / carcontroller / values / fingerprints / radar_*）。注意 opendbc_repo 是独立子模块。
- 本 fork 是 SP 元组 API：CarState 返回 `(ret, ret_sp)`、`apply(c, c_sp, now)`、`fwd_hook` 返回 block-bool、`get_fwd_bus` 硬编码 0↔2——与 carrot 源库（单 CarState API）不同，移植时按本仓库模式改。
- 扭矩控制增益不在 `CP.lateralTuning.torque`（已 deprecated），真实 kp/ki/kf 在 `openpilot/selfdrive/controls/lib/latcontrol_torque.py`（`KP_INTERP`/`KI`，byd 品牌强制 ki=0 门）。
- panda safety 在 `panda` 子仓库，BYD safety 特性：`disable_pedal_disengage`（刹车不脱 openpilot）、RxCheck 全部 `ignore_quality_flag`。

### 参数系统
- `openpilot/common/params.py` 的 `Params`，key 需先在 cereal 注册（libparams_c 会做类型校验，INT 写 int、写 str 抛 TypeError）。
- 设备端参数落盘在 `/data/params/d_tmp`；跨进程 `Params.put` 不会刷新运行中进程的 `mem_params`——要么直写 d_tmp 后重启，要么走 UI。

## BYD / TICI 分支特定

### launch_env.sh 环境变量（勿轻易改）
- `AGNOS_VERSION=20.6.106`：与设备当前镜像一致，让 updater 版本检查通过、永不触发 OTA。
- `DISABLE_DRIVER=1`：C3L 无 cabin camera；camerad 跳过该 sensor，process_config 据此 gate DM 进程。
- `SKIP_FW_QUERY=1`：BYD 的 DiPilot 相机（MPC）看到启动期 UDS/isotp 固件查询帧会报「check multifunction video controller」；车型已由 CAN 自动匹配，跳过查询。
- weston/wayland：`XDG_RUNTIME_DIR=/var/tmp/weston`、`WAYLAND_DISPLAY=wayland-0`。

### 设备接入与硬件约束
- 设备：`ssh comma@<ip> -i ~/Documents/op/menmen.key`（历史 IP 192.168.3.146 / 172.20.10.2，按热点变）。
- panda 是焊死的 USB-only STM32F4 DOS 克隆（`3801:ddcc`）；**绝不能往 F4 刷 H7 固件**（会变砖，SUPPORTED_DEVICES 不含 DOS/UNO）。DFU 入口走 USB 请求 0xd1，GPIO 强制复位到不了这块板。
- 显示栈是 weston wayland：用 venv 自带 raylib 5.5/pyray，**不要引入 comma-deps-raylib 6.0**（DRM backend 在此不可用）。
- 本 fork 的 LFS 远端只读：新增二进制资产不能走 LFS，要在 `.gitattributes` 加 per-path 例外（`-filter -diff -merge -text`）提交为普通 blob。
- 时区根修在 rootfs（`/etc/localtime → /usr/share/zoneinfo/Asia/Shanghai`），可存活 OTA。

### 设备改动回灌仓库（原则）
- 除一次性调试/验证外，**设备上做的任何改动都必须同步回本仓库**——否则重新刷机、换机或下次 OTA 的 `checkout --force` + `reset --hard` 会让改动丢失，设备与仓库漂移。
- 落点对照：源码热修 → 对应模块（见「发布流程」）；环境变量 → `launch_env.sh`；参数默认值 → `common/params.py` + cereal 注册；panda / safety / AGNOS 侧 → `panda` 等子模块；rootfs 级（如时区）无法进 git 的，至少在 `docs/` 留可复现脚本或步骤。
- 判断标准：改动是否需要在新设备/重刷后仍生效——是 → 必须回灌；仅服务当前排障 → 可不入仓。

### 发布流程
push `byd-tici` → GitHub（beldon-sp/sunnypilot）→ CI 组装 stripped tree（`tools/release/build_stripped.sh`，仅 GNU cp；macOS 用 tar-pipe 等价）→ CNB 镜像 → 设备开机 fetch + scons 编译（除非有 prebuilt）→ OTA 安装。**手动 scp 到 `/data/openpilot` 的热修会在下次重启被 `checkout --force` + `reset --hard` 抹掉**——持久修复必须走 push → CI → OTA。

- **设备/CNB → 源码 commit 的反查**：release 提交树是 CI 生成的 orphan commit，其 SHA 在源码仓库不存在，不能用来定位版本；权威映射是 stripped tree 根目录的两个文件（`build_stripped.sh` 写入后随 release 推到 CNB、被设备 fetch 到 `/data/openpilot/`）：
  - `git_src_commit`：release 构建时源码仓库（GitHub `byd-tici`）HEAD 的 40 位 hex SHA（`echo -n` 写入，无换行）。反查：在源码仓库 `git log -1 $(cat /data/openpilot/git_src_commit)`。
  - `git_src_commit_date`：该源码 commit 的 `%ct %ci`（epoch 秒 + 带时区的提交时间），用于与 push 时间快速对照、判断设备落后多少。
  - 消费方：loggerd 编译时读这两个文件嵌入 bootlog（`openpilot/system/loggerd/logger.cc` 的 `setGitSrcCommit`/`setGitSrcCommitDate`）；Jenkinsfile chestnut-stresstest 也靠 `git show FETCH_HEAD:git_src_commit` 把 nightly release 解回源码 commit。

### 调试要点（详见 `debug_docs/2026-12-05-byd-lateral-longitudinal-debug.md`）
- swaglog 在设备 `/data/log/swaglog.NNNN`，每 60s 轮转且文件号不按 boot 单调；GPS 校时会让绝对时间失真——跨 boot 不用时间戳对齐，用文件 mtime + 文件内 created 连续性。
- Python 线程 traceback 进 manager 的 tmux pane 而非 swaglog：`tmux capture-pane -p -t comma:0 -S -200000 | grep -A30 'Exception in thread'`。
- 设备上 `pkill -f`/`pgrep -f` 会自匹配 ssh 命令行——按 PID 杀；进程用 `ps -eo pid,args` 精确匹配模块名。
- capnp 枚举越界：数值读得出，`to_dict()`/`__str__` 抛 `Member was null`。
- 手动补跑进程要带 launcher 环境：`cd /data/openpilot && PYTHONPATH=/data/openpilot nohup /usr/local/venv/bin/python3 -m <模块> > /tmp/x.log 2>&1 &`。
- 行车日志/采集：`logs/` 与 `debug_docs/`（`v2_capture.py` 已挂 launch_openpilot.sh 自启，输出 `/data/v2_log.csv`）。

### 已知坑（曾真实咬过人）
- `car_harness_status_pkt` 脏字节 → `pandaStates.harnessStatus` 越界 → hardwared `to_dict()` 崩 → 永久 offroad。修复模式：读侧 `safe_reader_to_dict` 降级 + C++ 侧把枚举值 clamp 进合法范围。
- legacy 健康包字段错位：`legacy_health_t` 多一个 `wake_on_can_pkt` 字段导致 @34 起错位、byd 读成 silent(0)（控制量不匹配永久告警）。解析 legacy 包按「回复长度 > sizeof(health_t)」映射字段。
- `card` 停发 0x316 会让 EPS 锁 ADAS 故障——不要热杀 card，走重启/点火 off→on。

## 文档索引

- `docs/`：BYD 移植专题——`byd-panda-fw-build.md`、`byd-panda-ota-flash.md`（panda 固件构建/OTA 刷写）、`agnos-tici-pipeline-notes-*.md`、`cjk-font-pipeline-notes-*.md`（中文字形子集烘焙）、`locationd-robustness-notes-*.md`、`mouxancnb-feature-map-2026-11-29.md`（对方 carrot 超集功能地图）、`mate-webui-absorb-plan-*.md`、`virtual-sensord-porting-plan-*.md`
- 上游文档：`docs/CONTRIBUTING.md`、`docs/SAFETY.md`、`docs/CARS.md`、`docs/AI_POLICY.md`
- 社区/发布：`CHANGELOG.md`、`RELEASES.md`
