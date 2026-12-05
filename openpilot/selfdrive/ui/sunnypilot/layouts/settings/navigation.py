"""
Copyright (c) 2021-, Haibin Wen, sunnypilot, and a number of other contributors.

This file is part of sunnypilot and is licensed under the MIT License.
See the LICENSE.md file in the root directory for more details.
"""
from enum import IntEnum

from openpilot.selfdrive.ui.sunnypilot.layouts.settings.navigation_sub_layouts.customization import CustomizationLayout
from openpilot.system.ui.lib.multilang import tr
from openpilot.system.ui.sunnypilot.widgets.list_view import simple_button_item_sp
from openpilot.system.ui.widgets import Widget
from openpilot.system.ui.widgets.scroller_tici import Scroller


class PanelType(IntEnum):
  NAVIGATION = 0
  CUSTOMIZATION = 1


class NavigationLayout(Widget):
  def __init__(self):
    super().__init__()
    self._current_panel = PanelType.NAVIGATION
    self._customization_layout = CustomizationLayout(lambda: self._set_current_panel(PanelType.NAVIGATION))

    items = self._initialize_items()
    self._scroller = Scroller(items, line_separator=True, spacing=0)

  def _initialize_items(self):
    self._customization_button = simple_button_item_sp(
      button_text=lambda: tr("Customize"),
      button_width=800,
      callback=lambda: self._set_current_panel(PanelType.CUSTOMIZATION)
    )

    items = [
      self._customization_button,
    ]
    return items

  def _render(self, rect):
    if self._current_panel == PanelType.CUSTOMIZATION:
      self._customization_layout.render(rect)
      return

    self._scroller.render(rect)

  def show_event(self):
    self._set_current_panel(PanelType.NAVIGATION)
    self._scroller.show_event()

  def _set_current_panel(self, panel: PanelType):
    self._current_panel = panel
    if panel == PanelType.CUSTOMIZATION:
      self._customization_layout.show_event()
