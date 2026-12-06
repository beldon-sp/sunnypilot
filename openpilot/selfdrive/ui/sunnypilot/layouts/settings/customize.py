"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from openpilot.selfdrive.ui.ui_state import ui_state
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets.list_view import multiple_button_item_sp, toggle_item_sp, LineSeparatorSP
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.scroller_tici import Scroller


class CustomizeLayout(Widget):
  # 侧栏「定制」菜单：顶部域 tab 条 + 内联内容区。导航域先住 mate 两开关，
  # 后续域（显示/车辆定制…）在 _initialize_items 追加 buttons 与分组即可。
  def __init__(self):
    super().__init__()
    self._current_tab = 0
    items = self._initialize_items()
    self._scroller = Scroller(items, line_separator=False, spacing=0)

  def _is_nav_tab(self) -> bool:
    return self._current_tab == 0

  def _initialize_items(self):
    self._domain_tabs = multiple_button_item_sp(
      title="",
      description="",
      buttons=[lambda: tr("Navigation")],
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

    nav_items = (self._mate_service_toggle, self._mate_push_sep, self._mate_push_toggle)
    for item in nav_items:
      item.set_visible(self._is_nav_tab)

    items = [
      self._domain_tabs,
      *nav_items,
    ]
    return items

  def _on_tab_click(self, index: int):
    self._current_tab = index

  def _render(self, rect):
    self._scroller.render(rect)

  def show_event(self):
    self._scroller.show_event()

  def hide_event(self):
    self._scroller.hide_event()
