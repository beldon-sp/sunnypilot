import math
import pyray as rl
from collections import deque
from enum import IntEnum
from openpilot.system.ui.lib.application import gui_app, MouseEvent
from openpilot.common.filter_simple import FirstOrderFilter
from openpilot.common.hardware import COMMA_HARDWARE

# Scroll constants for smooth scrolling behavior
MOUSE_WHEEL_SCROLL_SPEED = 50
BOUNCE_RETURN_RATE = 5              # ~0.92 at 60fps
MIN_VELOCITY = 2                    # px/s, changes from auto scroll to steady state
MIN_VELOCITY_FOR_CLICKING = 2 * 60  # px/s, accepts clicks while auto scrolling below this velocity
DRAG_THRESHOLD = 12                 # pixels of movement to consider it a drag, not a click
MAX_SPEED = 3000.0                  # px/s, cap release velocity to tame noisy flicks
MAX_FRAME_DT = 0.12                 # s, cap the dt used to integrate inertia so a render stall
                                    # (e.g. a font-atlas rebake) cannot leap the content

# Weight older (steadier) samples more heavily on release; finger-lift samples are noisy.
# Same heuristic as GuiScrollPanel2 / iOS UIScrollView.
def weighted_velocity(buffer: deque) -> float:
  if len(buffer) >= 3:
    return buffer[-3] * 0.6 + buffer[-2] * 0.35 + buffer[-1] * 0.05
  elif len(buffer) == 2:
    return buffer[-2] * 0.7 + buffer[-1] * 0.3
  elif len(buffer) == 1:
    return buffer[-1]
  return 0.0

DEBUG = False


class ScrollState(IntEnum):
  IDLE = 0              # Not dragging, content may be bouncing or scrolling with inertia
  DRAGGING_CONTENT = 1  # User is actively dragging the content


class GuiScrollPanel:
  def __init__(self):
    self._scroll_state: ScrollState = ScrollState.IDLE
    self._last_mouse_y: float = 0.0
    self._start_mouse_y: float = 0.0  # Track the initial mouse position for drag detection
    self._offset_filter_y = FirstOrderFilter(0.0, 0.1, 1 / gui_app.target_fps)
    self._velocity_filter_y = FirstOrderFilter(0.0, 0.05, 1 / gui_app.target_fps)
    self._last_drag_time: float = 0.0
    self._velocity_buffer: deque[float] = deque(maxlen=8 if COMMA_HARDWARE else 6)

  def update(self, bounds: rl.Rectangle, content: rl.Rectangle) -> float:
    for mouse_event in gui_app.mouse_events:
      if mouse_event.slot == 0:
        self._handle_mouse_event(mouse_event, bounds, content)

    self._update_state(bounds, content)

    return float(self._offset_filter_y.x)

  def _update_state(self, bounds: rl.Rectangle, content: rl.Rectangle):
    if DEBUG:
      rl.draw_rectangle_lines(0, 0, abs(int(self._velocity_filter_y.x)), 10, rl.RED)

    # Handle mouse wheel only when the mouse cursor is over this panel
    mouse_wheel = rl.get_mouse_wheel_move()
    if mouse_wheel != 0:
      mouse_pos = rl.get_mouse_position()
      if rl.check_collision_point_rec(mouse_pos, bounds):
        self._offset_filter_y.x += mouse_wheel * MOUSE_WHEEL_SCROLL_SPEED

    max_scroll_distance = max(0, content.height - bounds.height)
    if self._scroll_state == ScrollState.IDLE:
      # Decay velocity, then integrate the fling with a frame-time-bounded step.
      if abs(self._velocity_filter_y.x) > MIN_VELOCITY:
        self._velocity_filter_y.x *= math.exp(-BOUNCE_RETURN_RATE * 1 / gui_app.target_fps)
      else:
        self._velocity_filter_y.x = 0.0

      dt = min(rl.get_frame_time(), MAX_FRAME_DT) or 1e-6
      self._offset_filter_y.x += self._velocity_filter_y.x * dt

      # Hard-clamp to the content bounds and kill the fling the instant an edge is hit.
      # The previous code overshot past the bound (velocity kept pushing) and then sprang
      # back over several frames, which is the "jump then settle" seen on every settings page.
      if self._offset_filter_y.x > 0:
        self._offset_filter_y.x = 0.0
        self._velocity_filter_y.x = 0.0
      elif self._offset_filter_y.x < -max_scroll_distance:
        self._offset_filter_y.x = -max_scroll_distance
        self._velocity_filter_y.x = 0.0

    elif self._scroll_state == ScrollState.DRAGGING_CONTENT:
      # Mouse not moving, decay velocity
      if not len(gui_app.mouse_events):
        self._velocity_filter_y.update(0.0)

    # Settle to exact bounds
    if abs(self._offset_filter_y.x) < 1e-2:
      self._offset_filter_y.x = 0.0
    elif abs(self._offset_filter_y.x + max_scroll_distance) < 1e-2:
      self._offset_filter_y.x = -max_scroll_distance

  def _handle_mouse_event(self, mouse_event: MouseEvent, bounds: rl.Rectangle, content: rl.Rectangle):
    if self._scroll_state == ScrollState.IDLE:
      if rl.check_collision_point_rec(mouse_event.pos, bounds):
        if mouse_event.left_pressed:
          self._start_mouse_y = mouse_event.pos.y
          self._velocity_buffer.clear()
          # Interrupt scrolling with new drag
          # TODO: stop scrolling with any tap, need to fix is_touch_valid
          if abs(self._velocity_filter_y.x) > MIN_VELOCITY_FOR_CLICKING:
            self._scroll_state = ScrollState.DRAGGING_CONTENT
            # Start velocity at initial measurement for more immediate response
            self._velocity_filter_y.initialized = False

        if mouse_event.left_down:
          if abs(mouse_event.pos.y - self._start_mouse_y) > DRAG_THRESHOLD:
            self._scroll_state = ScrollState.DRAGGING_CONTENT
            # Start velocity at initial measurement for more immediate response
            self._velocity_filter_y.initialized = False

    elif self._scroll_state == ScrollState.DRAGGING_CONTENT:
      if mouse_event.left_released:
        self._scroll_state = ScrollState.IDLE
        # Set the fling from weighted, capped recent samples instead of the last noisy
        # single-sample estimate (observed up to ~9000 px/s), which caused wild over-scroll.
        self._velocity_filter_y.x = max(-MAX_SPEED, min(MAX_SPEED, weighted_velocity(self._velocity_buffer)))
        self._velocity_buffer.clear()
      else:
        delta_y = mouse_event.pos.y - self._last_mouse_y
        above_bounds, below_bounds = self._check_bounds(bounds, content)
        # Rubber banding effect when out of bands
        if above_bounds or below_bounds:
          delta_y /= 3

        self._offset_filter_y.x += delta_y

        # Track velocity for inertia
        dt = mouse_event.t - self._last_drag_time
        if dt > 0:
          drag_velocity = max(-MAX_SPEED, min(MAX_SPEED, delta_y / dt))
          self._velocity_filter_y.update(drag_velocity)
          self._velocity_buffer.append(drag_velocity)

        # TODO: just store last mouse event!
    self._last_drag_time = mouse_event.t
    self._last_mouse_y = mouse_event.pos.y

  def _check_bounds(self, bounds: rl.Rectangle, content: rl.Rectangle) -> tuple[bool, bool]:
    max_scroll_distance = max(0, content.height - bounds.height)
    above_bounds = self._offset_filter_y.x > 0
    below_bounds = self._offset_filter_y.x < -max_scroll_distance
    return above_bounds, below_bounds

  def is_touch_valid(self):
    return self._scroll_state == ScrollState.IDLE and abs(self._velocity_filter_y.x) < MIN_VELOCITY_FOR_CLICKING

  def set_offset(self, position: float) -> None:
    self._offset_filter_y.x = position
    self._velocity_filter_y.x = 0.0
    self._velocity_buffer.clear()
    self._scroll_state = ScrollState.IDLE

  @property
  def offset(self) -> float:
    return float(self._offset_filter_y.x)
