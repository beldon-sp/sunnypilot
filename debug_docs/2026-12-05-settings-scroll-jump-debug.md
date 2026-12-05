# BYD TICI 设置页「滚动跳变」排查记录 (2026-12-05)

状态：**已定位，修复超出 sunnypilot 范围**。最终见 **§10**。一句话：症状是**撕裂(tearing)**，根因 = **AGNOS 图形栈 present 不做 vblank/TE 同步翻页**；sunnypilot 代码侧（引擎/触摸/帧率/GL预热/vsync hint）已逐项在设备上证否，本仓库无可改点。下文 §1–§8 是排查过程（含被推翻的阶段性猜测），以 §10 为准。

---

## 1. 现象
- 在设置的所有页面上下滑动时，画面出现「跳/顿」（内容瞬间位移一下再回正 / 轻微卡顿感）。
- **偶发**：发作时多个页面一起跳；不发作时一切正常。
- **只在滑动时**出现，静态页面无异常。
- 同硬件**刷其它版本 sunnypilot 正常** → 锁定为本分支回归，非硬件/面板固有。

## 2. 设备与环境
- 设备：`comma-fe295d43`，`ssh comma@192.168.3.146`（仅此一台；车机不在此环境）。
- 分支：`byd-tici`，会话内已提交 `9a21bd919`（字体延迟重烘 + panel2 速度钳制）。
- 运行 UI：`openpilot.selfdrive.ui.ui`，实测帧率 **~58fps**（非 20fps，排除 `{'tizi':20}` 低帧率假设）。
- 显示：`/sys/class/drm/card0-DSI-1/modes = 1080x2160`，**command-mode DSI**（Samsung EA8074 `qcom,mdss_dsi_ss_fhd_ea8074_cmd`），高通 **smart-panel**（DT 有 `qcom,sde-smart-panel-align-mode`/`panel-jitter`）。DT `panel-framerate` 大端 = **60Hz**。
- 触摸：`/dev/input/by-path/platform-894000.i2c-event`（MT-B），本分支自定义 evdev 读取器（`_run_evdev_thread`）。
- 参考正常仓库（本地，可直接 diff）：
  `/Users/wujiafu/Documents/work/op/carrotpilot/byd_2027/byd`（branch `main`）。

## 3. 排查方法与工具
### 3.1 设备侧逐帧遥测（真值）
文件开关 `/data/scroll_diag_on` → 日志 `/data/scroll_diag.log`；逐帧记录：
- `P1`/`P2 id=<id(self)> t=<monotonic> off state vel min max content view`
- `SLOWFRAME`（wall/cpu/atlas/ticks 分段 + 逐 widget 慢项）、`STATS`（每秒 fps/slow/maxgap）
- `RESET`（`set_offset(0)` 调用栈）、`TOUCHJUMP`（单事件位移/速度）、`BAKE`（字体烘焙耗时）
**关键坑**：日志里多个 scroller 实例**逐帧交错**，必须按 `id(self)` 分组；否则会出现「offset→0」等**假跳变**（不同实例互相污染统计）。曾三次被此坑误导。

### 3.2 视频分析（不可靠，慎用）
原图 `IMG_0030/0101/0102.MOV` 是手机**斜拍旋转小屏**。固定裁剪框没对准屏幕内容区，垂直位移/撕裂/瞬移检测均**失真**。`montage`/strip 肉眼也定不了。**结论以设备侧遥测为准**，视频仅用于「肉眼是否真在跳」的时间锚点。

### 3.3 时钟对齐
单点锚定：`epoch = time.monotonic() + (wall_epoch - uptime)`。例：18:26:29.72↔uptime 5828.69。用于把跳变墙钟时间映射到日志 monotonic 窗口。

## 4. 假设 → 证据 → 结论
| # | 假设 | 验证手段 | 证据 | 结论 |
|---|------|----------|------|------|
| 1 | 字体 atlas 重烘(108–233ms)卡顿 | application defer 重烘(拖拽/抬手0.3s内) | BAKE 多为进页一次~105ms；defer 后「频率降低」（用户主观） | 次要放大器，**非主因** |
| 2 | 老 `GuiScrollPanel` 单样本速度9000+边缘瞬弹 | `scroller_tici`→panel2 适配层；速度钳3000/加权/边界硬停 | 速度封顶(≤2933)、过冲消失 | 修了真实缺陷，但**仍跳** |
| 3 | 触摸鬼点(70–115px) >300px 阈值漏过 | 源头按**速度>7000px/s**判鬼点 | 实测鬼点 8000–13500px/s；过滤后 `TOUCHJUMP=0` | 修了真实缺陷，但**仍跳** |
| 4 | 滚动中 `set_offset(0)` 回顶 | 导航切换需「按下也在按钮内」门控 | RESET 从每次释放 → 3次(多为正常进设置) | 修了误切页，但**仍偶跳** |
| 5 | 列表重排(content 抖) | 逐实例 content/view 稳定性 | content 稳定(仅个位数 flips) | 排除 |
| 6 | 撕裂(上下半屏错位) | 上下半屏分别求位移 | top/bottom 位移一致；但视频不可靠 | 不可信，未采信 |
| 7 | BYD 直接 evdev 读取器抖动 | 文件开关回退到 raylib 轮询 | 关闭直读**仍跳** | **排除触摸源** |
| 8 | 设备被判 `tizi` → 20fps | 查 device_type/fps | 实测~58fps | 排除 |
| 9 | 缺 vsync 致 present 不齐 | `FLAG_VSYNC_HINT` 开启 | 无变化（命令模式面板不吃该 hint） | 排除 |
| 10 | `vblank_control` 放开限速(`set_target_fps(0)`) | `force_fps60` 强制 60 节拍 | **仍跳** | 排除（至少在 force 后仍跳，存疑：见 §6） |
| 11 | 新版引擎(`scroller_tici`/panel2)是回归点 | 移植**正常版同款经典引擎**(`handle_scroll`/bounce) 到 `scroller_tici` | **仍跳** | **引擎非因**（决定性） |

## 5. 当前确定的结论
1. **与滚动引擎无关**：正常版经典引擎在本 build 上也跳（假设11）。
2. **与触摸源无关**：直读/raylib 轮询都跳（假设7）。
3. **与字体重烘、列表重排、切页回顶、低帧率、vsync 均无关**（假设1/5/8/9）。
4. 是**本 build 特有、偶发、仅滑动可见**的回归 → 嫌疑集中在 `application.py` 比正常版多出的 ~483 行里**渲染/事件/呈现相关**的处理，或设置**布局层**（每帧对 widget 做了什么）。
5. 设备侧逐帧 offset 遥测在跳变时刻显示「平滑+满帧」——说明问题**不体现在 scroller 的 offset 数值上**，而是渲染呈现/事件投递的某种非 offset 表达（这正是难定位之处）。

## 6. 对假设10的保留意见
`vblank_control = device_type=='mici'`。本设备 device_type 解析在脚本里因 capnp 缺失误显空，无法确认是否真为 `mici`。即便 `force_fps60` 后仍跳，也应再核实：force 是否真正生效、以及 `set_target_fps(0)` 时 raylib 的 present 行为。**别过早排除帧率节拍**。

## 7. 当前代码 / 设备状态
### 工作树未提交改动（`git status`）
- `openpilot/system/ui/lib/application.py`：触摸速度鬼点过滤 + 字体延迟重烘(已提交) + 临时 `force_fps60`/`/data/enable_vsync`/`disable_direct_touch` 测试开关（**待清理**）。
- `openpilot/system/ui/widgets/scroller_tici.py`：临时改为正常版经典引擎（**试验，待回退或定夺**）。
- `openpilot/system/ui/lib/scroll_panel_classic.py`：新增=正常版经典 `GuiScrollPanel` 拷贝（供试验）。
- `openpilot/system/ui/lib/scroll_panel.py`：panel2 适配层（保留，覆盖 network/html_render 等）。
- `openpilot/selfdrive/ui/sunnypilot/layouts/settings/settings.py`：导航点按门控（保留）。
### 设备 `/data` 临时产物
- 仍存在：`/data/scroll_diag_on`、`/data/scroll_diag.log`、`/data/force_fps60`。
- 已删：`/data/disable_direct_touch`、`/data/enable_vsync`、`/data/cpu_sample.log`、`*.orig.bak`。
### 设备运行代码 = 上述工作树同步后的版本。

> 注：本轮为定位**临时加了埋点，仓库里 application.py/scroll_panel2.py 已 git checkout 回 HEAD 再只重加实修复**；但仍有试验代码散在工作树，收尾时需统一清理。

## 7.1 追加决定性结论（同日续查）
- **UI mirror 排除**：正常版**无** `mirror.py`；本 build 的 mirror 受 `UiMirrorEnabled`(实测=0，开=1 后 grab 异常自禁) 且本就 10fps 惰性，非每帧卡顿源。
- **经典引擎仍跳（假设11再确认）**：把正常版逐字相同的 `handle_scroll` 经典引擎接进本 build 的 `scroller_tici`，**照样跳** → **回归不在滚动代码本身**，而在本 build 滚动代码之外的「周边」。
- **两版 `render()` 主体等价**：每帧都靠 raylib `end_drawing` 限速 + 一次 yield，无本分支独有的每帧停顿逻辑。
- **剩下唯一「每次绘制都会执行、且正常版没有」的本分支专属路径** = `_patch_text_functions`：每个 `draw_text_ex` 都包 `font_fallback(font,text)`（`_NON_LATIN_RE.search` + 逐字符扫描 `_fallback_pending`）+ `draw_text_with_emojis`（`EMOJI_REGEX.finditer`）。滚动时每帧绘制大量行 → 这条按绘制次数量级放大，是唯一尚未单独证伪、且符合「仅滑动可见/引擎无关」的嫌疑（但没把任一整帧顶到 >25ms，故 SLOWFRAME 未报，开销可能是累积/分配/GC 级别而非单帧超时）。

## 7.2 决定性发现（当前在跳路径的原生 offset 真值）
此前"offset 平滑"的结论只在 panel2 上测过，**误导**了我；移植经典引擎后从未测其 offset。现补测，在你标注的两个跳变时刻（19:12:39、19:13:08）：

- 活跃列表 `DRAGGING_CONTENT` 下**单帧 offset 步进达 ±90~122px**，且**方向来回反转**（同 0.4s 内 -117 紧接 +122）。
- 静止面板 velmax≈0、无大步。

**结论（定位到输入层）**：跳 = **拖拽时触摸上报逐帧 delta 又大又抖（方向反复）**，引擎忠实跟随。一次性解释全部矛盾：引擎无关（两引擎都跟同一抖输入）、仅滑动可见（静态无 delta）、其它版本正常（其触摸链路去抖不同）。并纠正：关直读 evdev→raylib 轮询仍跳 = **raylib 轮询在该克隆触摸面板上同样抖**，根因是**触摸信号逐帧抖动**，不在滚动代码。

### 修复方向（不再动滚动逻辑）
在**输入层**对拖拽位移去抖/限速：
1. reader 处：对相邻 report 做时间加权平滑/中值滤波，丢弃方向突变且幅度超阈值（按 px/s）的样本（比现有"单样本>7000px/s 即弃"更强：抖动是多帧 ±小超界累加成大跳）。
2. 或引擎处 `_handle_mouse_event`：限制每帧 `offset += delta` 的最大步长 / 对 delta 做低通；但更应在输入层治本，避免影响其它交互。
3. 对比正常版仓库 `carrotpilot/byd_2027/byd` 的触摸读取路径，看它如何拿到干净 delta（大概率有去抖/滤波或不同的 MT-B 解码），**照搬其做法**。

## 7.3 纠正两处我之前的错误假设（运行时实证）
- **设备类型是 `tici`，不是 `mici`**（启动日志 `ui render fps target=60 device_type=tici`）。故：
  - `vblank_control`（仅 mici 触发）在本机**从来没生效** → UI 一直是 `set_target_fps(60)`。"放开限速/vblank"假设**证伪**。
  - `{'tizi':20}` 不含 tici → 默认也是 **60fps**，非 20fps。"低帧率"假设**证伪**。`force_fps60` 实际什么都没改（这也解释了当时"仍跳"）。
- **把叶子子系统对齐到正常版仍跳**：`raylib 轮询触摸 + 60fps + 正常版同款经典引擎(handle_scroll)` 三要素全对齐 `carrotpilot` 后，**仍跳**。
  → 回归**不在** 滚动引擎 / 触摸源 / 帧率节拍 这一层；在**本 build 其它代码**（最可能设置页布局/控件，或某个每帧逻辑），或仅靠"对齐"没覆盖到的差异。
- **相机视频定不准**：斜拍旋转小屏、屏幕/桌面亮度接近，bbox 自动检测失效、逐帧位移无清晰跳变 → 不可信，弃用；以设备侧遥测为准。

## 8. 下一步（建议顺序）— 现在只剩二分
单变量试错已穷尽（见 §7.3）。要定位"对齐了所有叶子子系统仍跳"的回归，只能二分 commit。
- **基线对照**：已知正常 `carrotpilot/byd_2027/byd`（同机、同触摸、正常滚动）。
- **bisect 范围**：`git log --oneline master..byd-tici -- openpilot/selfdrive/ui/sunnypilot/layouts/settings/ openpilot/selfdrive/ui/layouts/settings/ openpilot/system/ui/widgets/`，重点候选（按嫌疑）：
  `6d0392b70 fonts`、`9680f6850 i18n 提取/翻译`、`6f59bc1df OpFont`、`c22ba4647/d291f29d9/4cacfb02a` 触摸、`7cba148c7 mirror`、`d86940435/63c9b24d7` 隐藏面板、及 SP 设置布局引入的 SP commit。
- **做法**：在设备上一档档回退/套用这些 commit（或 `git bisect` + 每次 rebuild/重启 ui），由用户肉眼判"跳不跳"，log2(N)≈5-6 步锁定。
- **次优（若不想 flash 多轮）**：拿 `carrotpilot` 的**设置页相关文件**与本 build 逐一 diff，重点看 SP 是否给每个 item/行加了"每帧重算/重排/动画/measure"逻辑（offset 平滑但视觉跳，往往来自行内部重排而非滚动 offset）。
0. **【首选】git bisect**：本回归对 offset/帧周期/cpu 全不可见，单变量试错已穷尽。用已知正常参考仓库
   `/Users/wujiafu/Documents/work/op/carrotpilot/byd_2027/byd`，对 `byd-tici` 相对 `master` 的 UI 相关 commit
   （`c22ba4647` 直读触摸、`d291f29d9` clamp MT、`4cacfb02a` kernel ts、`6f59bc1df`/`6d0392b70` 字体端口、`9680f6850` 翻译提取、`7cba148c7` mirror、`4f5a91b7d` 等）做二分：每次回退一半范围到设备实测「跳不跳」，约 log2(N)≈4-5 次即可锁定单个 commit。这是唯一能定位"遥测不可见回归"的方法。
1. **单独证伪文本补丁**（次优先，若不想 bisect）：临时给 `_patch_text_functions` 加"无 emoji 且非多语言"快速直通 `_orig_draw_text_ex`（跳过 regex+扫描），部署实测。若跳变消失→文本补丁每绘制开销是诱因，改其实现（缓存/快速路径）。
2. 设备原生高帧率抓帧：本想用 mirror 抓 framebuffer 但 mirror grab 自禁，需先修 mirror 的 grab 失败（`load_image_from_screen` 在该 raylib 构建是否可用）。修好后 10-30fps dump `/dev/shm/mate_ui_mirror.png` 序列，做**设备原生逐帧**位移/闪烁分析（彻底摆脱斜拍失真）。
3. 核实 device_type 是否真为 `mici` 致 `vblank_control` 放开限速；若克隆机不该走该分支，正式禁用（非靠 force 开关）。
1. **对照 diff `application.py`**：`byd-tici` vs 正常版 `carrotpilot/byd_2027/byd`，聚焦 `_run_thread/_run_evdev_thread/emit/MouseState/render()/vblank/字体` 段，找出本 build 多/改的、影响每帧呈现或事件投递的逻辑。
2. **二分类**：`git log --oneline master..byd-tici -- <ui/touch 文件>`，对 BYD 专属 commit（`d291f29d9` clamp MT、`c22ba4647` 直读触摸、`6f59bc1df` OpFont、`4cacfb02a` kernel ts 等）逐个回退到设备实测，缩小到单个 commit。
3. **episode 级高频遥测**：把 `STATS` 改成**每帧**记录 `wall gap` 直方图（1 秒平均会掩盖亚秒 judder）；并在跳变时同步 dump 该进程 GPU/present 相关耗时，判断是否「offset 平滑但呈现 judder」。
4. 若确认是 `vblank_control`/present 路径：给 BYD 克隆设备**禁用该放开限速分支**（强制固定 fps 或用真正的 DRM vblank），而非依赖 raylib `FLAG_VSYNC_HINT`。
5. 旁证：在同一面板跑一个**非 openpilot** 的满帧动画对照（但用户不便上车/无 HUD，需另寻可静止复现的动画或桌面 app）。

## 9. 复用脚本（附录，可放 debug_docs/）
- 抽帧：`/tmp/extract2.swift <mov> <outdir> <fps> <width>`（AVFoundation，本机无 ffmpeg）。
- 逐实例跳变/过冲/回顶分析：按 `P1/P2 id=` 分组求 offset 步长与 `>max` 过冲（见本文件 §3.1 字段）。
- 触摸鬼点统计：`TOUCHJUMP` speed 分布（本会话实测 max≈13555px/s，过滤阈值 7000）。

---

## 10. 最终权威结论（覆盖上文所有阶段性猜测）

**症状定性**：滚动时的「跳」= 屏幕**撕裂 (tearing)** —— 横向断层（断层上下是两个不同滚动位置的半帧），停止拖动即对齐。由用户截图证实，肉眼可见，非相机假象。

**撕裂根因 = AGNOS 图形栈的 present 不做 vblank/TE 同步翻页**，**不在 sunnypilot 代码**。

### sunnypilot 侧已全面排除（每项均在设备上单独验证撕裂不变）
- 滚动引擎（panel2 适配器 / 正常版同款经典 handle_scroll）→ 都撕
- 触摸源（自研 evdev 直读 / raylib 轮询）→ 都撕
- 帧率节拍（device_type=tici→本就60fps；vblank_control 仅mici从不触发；force 60 无实际改变）
- byd-tici 独有的开机 `_prewarm_settings`（一次性离屏 render_texture，改动 GL/FBO 状态）→ 关闭后仍撕
- `FLAG_VSYNC_HINT`（init 前置位）→ 无效（该后端不认）
- 两版 application.py 的 present 代码（init_window flags / begin,end_drawing / set_target_fps）基本一致

### 修复点在 agnos 图形栈（本仓库只有预编译产物，无源码）
- `Dockerfile.agnos` 把 UI 的 raylib 死锁为外部 wheel **`comma-deps-raylib 6.0.0.1.post98`**（`userspace/check_starpilot_runtime.py:30/32`；注释：更新版 post111「CPU 光栅化器破坏 pyray EGL cameraview」）。
- 显示走 Adreno GBM：`userspace/graphics/libgbm.so` + **`libeglSubDriverWayland.so.patched`**（手工 patch 的 EGL 子驱动，cp 进镜像，无源码）。
- base 镜像 `SOURCE_COMMIT=270da7f…`，VERSION 20.6.106。

### 建议的 agnos 侧动作
1. 比对「正常版设备当时用的 agnos 图形栈」与「当前 20.6.106 / SOURCE_COMMIT 270da7f」：差异多半在 `comma-deps-raylib` 版本或那对 patched Adreno EGL/GBM —— 直接换/回退图形栈即可止撕。
2. 关键校验：**把正常版 sunnypilot 刷到当前 20.6.106 上是否也撕**。若也撕→纯 agnos 图形栈问题（正常版此前用的是更旧/不同的 agnos）；若不撕→才需回 sunnypilot 再找（但已穷尽，概率很低）。
3. 真要修撕裂本身：需 `comma-deps-raylib`/EGL 的源码，令其 swap 走 DRM page-flip on vblank（命令模式 DSI 还要等 TE）。本 agnos-builder 仅有 .so/wheel 二进制，无此源码。

### 状态
本会话为诊断加的临时埋点/开关已全部撤销；sunnypilot 仓库与设备回到干净 HEAD 基线。撕裂问题移交 agnos 图形栈方向。

---

## 11. 最终结局（同日，agnos 侧侦查 + 设备实验收案）

**修复：UI 固定 30fps，仅设备本地生效**（`/data/openpilot/launch_env.sh` 追加 `export FPS=30`，**未提交仓库**——用户要求仓库不动；该设备树为本地修改态，launch_chffrplus 的 .overlay_init 检查会跳过 OTA overlay 覆盖，改动可长期留存，但刷整包/QDL 后需重加）。设备实测：60fps 必撕，20/30fps 均不撕，30 滑动体验可接受 → 定 30。

### agnos 侧侦查结论（agnos-builder 仓库 + 上游）
1. **上游同款问题**：commaai/openpilot **issue #36515**（adeeb 开的 bounty issue，未关）——"60FPS has some occasional tearing when scrolling"。comma 员工 greatgitsby 定位到 SettingsLayout/FirehoseLayout 等大内容布局诱发，怀疑 **DSI 面板 device tree 需调参**（`dsi-panel-ss-fhd-ea8074-cmd.dtsi`）。→ **这不是本分支回归，是 comma 3X 全系已知未解问题**。
2. **comma 官方现行对策**：openpilot 官方 fps 映射 `{'tizi': 20}`——3X 系直接压到 20fps 回避；mici（comma 4）才是 60fps。本 fork `application.py` 的 `_DEFAULT_FPS` 映射继承此事实，但本机 device_type=tici 落到默认 60 → 必撕。
3. **图形栈已是最新上游**：agnos-builder 里 `libgbm.so`/`libeglSubDriverWayland.so.patched` 的 LFS oid 与 comma 官方 master **逐字节一致**，无"更新库"可换。
4. **机理**：comma 2026-10 `#635`（删 Qt/Weston）+ `#650`（删 `agnos-display_0.0.4.deb` 换 patched 直连库）后，AGNOS 无合成器，pyray 经 EGL/GBM 直连 `msm_drm` present（设备日志证实 `gbm_create_device: backend msm_drm`），**无 vblank/TE 同步翻页** → 60fps 异步翻页撞上扫描输出即撕裂。低帧率下翻页撞扫描输出的概率/可见度大幅下降 → 20/30fps 不撕。
5. **长期可选项**（未做）：① AGNOS 回退 Weston 时代图形栈（旧 `agnos-display_0.0.4.deb` 已从 comma LFS 挖回解包，`/tmp/agnos-display-old`）；② 移植 comma 的 CPU 光栅化路径（commaai/raylib PR#37，post111+，官方 openpilot 已全面转向，最新 wheel post115；需把 cameraview 从 pyray EGL 改 CPU 上传，本 fork 锁 post98 正是为此）；③ kernel DSI 面板 DTS 调参（上游方向，最重）。

### 设备操作记录
- 实验：manager 停止后 `FPS=20`/`FPS=30` 手动拉起 `python3 -m openpilot.selfdrive.ui.ui`（env 覆盖 `_DEFAULT_FPS`），肉眼判定。
- 注意：ssh 上 `pkill -f` 会自匹配 ssh 的 bash -c 命令行（内含 ui.ui/manager.py 字样），需用 `[u]i\.ui` 字符类规避。
- 收尾：`launch_env.sh` 同步至设备 `/data/openpilot/` 后重启恢复 manager 正常托管。
