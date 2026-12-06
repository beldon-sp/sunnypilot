"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.common.params import Params
from openpilot.common.raw_params import get_int_param
from openpilot.system.ui.lib.multilang import tr, tr_noop
from openpilot.system.ui.sunnypilot.widgets.list_view import multiple_button_item_sp, toggle_item_sp, LineSeparatorSP
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.scroller_tici import Scroller

# BYD 0x109 b7 distance scale u [m/count]: PINNED 0.25 (no UI). 2026-11-22
# road test closed the feet-vs-meters open item: 53k radar-vs-vision lead
# pairs fit ratio = d/(d+1.9) (constant reference offset, zero proportional
# error; 0.3048 would be +22% proportional). The gap monitor is u-free
# (r=b7/vEgo counts space) and the b7 counts path reads the factor-1
# MSG_109_B7 placeholder, so this only affects meters-side consumers.

# BYD T8 forward-gap gate + slot-table layer, int params (card injects the slot
# level into the RadarInterface; desire_helper_byd clamps the gap gate).
BYD_GAP_GATE_PARAM = "BydRadarGapGate"
BYD_GAP_GATE_DEFAULT = 0
BYD_GAP_GATE_CHOICES = [0, 1, 2, 3]
BYD_SLOT_TABLE_PARAM = "BydRadarSlotTable"
BYD_SLOT_TABLE_DEFAULT = 1
BYD_SLOT_TABLE_CHOICES = [0, 1, 2]

BYD_DESCRIPTIONS = {
  'blinker_stalk_swap': tr_noop(
    "Swap the left/right turn-signal stalk detents (1 = exchange). Only for a " +
    "stalk that reads the opposite way; the Song Plus DM-i is confirmed correct " +
    "with the default. Takes effect at the next ignition."),
  'byd_gap_gate': tr_noop(
    "BYD forward-gap lane-change gate. 0 = off (factory behavior). " +
    "1 = a closing forward gap blocks a lane-change start. " +
    "2 = also abort a started change when a NEW target closes in. " +
    "3 = lane-aware: adjacent-lane closings are telemetry only (own-lane " +
    "closings keep the level-2 behavior; without lateral data everything " +
    "stays at level 2). Applies on next card restart."),
  'byd_slot_table': tr_noop(
    "BYD 67ms multi-target slot table. 0 = off (b7-only). " +
    "1 = display: multi-target points feed the UI/telemetry only. " +
    "2 = control: quality-gated slot points may become lead candidates. " +
    "Applies at the next card restart."),
}


class CustomizeLayout(Widget):
  # 侧栏「定制」菜单：顶部域 tab 条 + 内联内容区。导航域先住 mate 两开关，
  # BYD 域住宋 PLUS DM-i 行为调参项（非 byd 车型时该 tab 置灰）。后续域
  # （显示/车辆定制…）在 _initialize_items 追加 buttons 与分组即可。
  def __init__(self):
    super().__init__()
    self._current_tab = 0
    self._params = Params()
    items = self._initialize_items()
    self._scroller = Scroller(items, line_separator=False, spacing=0)

  def _is_nav_tab(self) -> bool:
    return self._current_tab == 0

  def _is_byd_tab(self) -> bool:
    return self._current_tab == 1

  def _initialize_items(self):
    self._domain_tabs = multiple_button_item_sp(
      title="",
      description="",
      buttons=[lambda: tr("Navigation"), lambda: tr("BYD")],
      button_width=300,
      selected_index=0,
      callback=self._on_tab_click,
      inline=True,
    )

    self._mate_service_toggle = toggle_item_sp(
      title=lambda: tr("Companion Service"),
      description=tr("When on, phones can connect to this service; turning it off does not affect navigation data."),
      param="MateEnabled",
    )
    self._mate_push_sep = LineSeparatorSP(40)
    self._mate_push_toggle = toggle_item_sp(
      title=lambda: tr("Push to Phone"),
      description=tr("When on, sends status and data to connected phones; when off the service keeps running."),
      param="MatePushEnabled",
      # 服务关闭时进程不存在，推送开关无从生效——置灰联动（add-mate-toggle D5）
      enabled=lambda: bool(ui_state.params.get_bool("MateEnabled")),
    )

    self.byd_blinker_stalk_swap_toggle = toggle_item_sp(
      tr("BYD Blinker Stalk Swap"),
      tr(BYD_DESCRIPTIONS['blinker_stalk_swap']),
      param="BydBlinkerStalkSwap",
    )

    self.byd_gap_gate_item = multiple_button_item_sp(
      tr("BYD Forward Gap Gate"),
      tr(BYD_DESCRIPTIONS['byd_gap_gate']),
      buttons=[lambda: tr("Off"), lambda: tr("Level 1"), lambda: tr("Level 2"), lambda: tr("Level 3 (lane)")],
      selected_index=self._byd_int_param_index(BYD_GAP_GATE_PARAM, BYD_GAP_GATE_DEFAULT, BYD_GAP_GATE_CHOICES),
      param=BYD_GAP_GATE_PARAM,
    )

    self.byd_slot_table_item = multiple_button_item_sp(
      tr("BYD Radar Slot Table"),
      tr(BYD_DESCRIPTIONS['byd_slot_table']),
      buttons=[lambda: tr("Off"), lambda: tr("Display"), lambda: tr("Control")],
      selected_index=self._byd_int_param_index(BYD_SLOT_TABLE_PARAM, BYD_SLOT_TABLE_DEFAULT, BYD_SLOT_TABLE_CHOICES),
      param=BYD_SLOT_TABLE_PARAM,
    )

    nav_items = (self._mate_service_toggle, self._mate_push_sep, self._mate_push_toggle)
    byd_items = (self.byd_blinker_stalk_swap_toggle, self.byd_gap_gate_item, self.byd_slot_table_item)
    for item in nav_items:
      item.set_visible(self._is_nav_tab())
    for item in byd_items:
      item.set_visible(self._is_byd_tab())

    items = [
      self._domain_tabs,
      *nav_items,
      *byd_items,
    ]
    return items

  def _byd_int_param_index(self, key: str, default: int, choices: list[int]) -> int:
    v = get_int_param(self._params, key, default)
    return min(range(len(choices)), key=lambda i: abs(choices[i] - v))

  def _on_tab_click(self, index: int):
    self._current_tab = index

  def _update_state(self):
    byd = ui_state.CP is not None and ui_state.CP.brand == "byd"
    if not byd and self._current_tab == 1:
      self._current_tab = 0

    self._domain_tabs.action_item.set_enabled_buttons({0, 1} if byd else {0})

    self._mate_service_toggle.set_visible(self._is_nav_tab())
    self._mate_push_sep.set_visible(self._is_nav_tab())
    self._mate_push_toggle.set_visible(self._is_nav_tab())

    show_byd = self._is_byd_tab() and byd
    self.byd_blinker_stalk_swap_toggle.set_visible(show_byd)
    self.byd_gap_gate_item.set_visible(show_byd)
    self.byd_slot_table_item.set_visible(show_byd)

  def _render(self, rect):
    self._scroller.render(rect)

  def show_event(self):
    self._scroller.show_event()

  def hide_event(self):
    self._scroller.hide_event()
