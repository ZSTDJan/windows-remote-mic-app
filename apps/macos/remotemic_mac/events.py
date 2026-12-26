"""按键边沿与单击/双击/长按/连发识别（纯状态机，可注入时钟）。

与上游 Windows 版语义保持一致：

* 没配双击、也没配长按时，按键立即触发单击；
* 配了双击时，单击动作延后 300 ms 等待第二次按下；
* 配了长按时，按住 550 ms 触发长按，并抑制单击；
* 配了任意次级动作（双击/长按）时不做按住连发；
* 方向键/音量键默认连发：按住 350 ms 后每 100 ms 触发一次。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Dict, Iterable, List, MutableMapping, Optional


class Trigger(str, Enum):
    SINGLE = "single"
    DOUBLE = "double"
    LONG = "long"
    REPEAT = "repeat"


@dataclass(frozen=True)
class Edge:
    button: str
    action: str  # down / up / cancel
    time: float


@dataclass(frozen=True)
class Fired:
    button: str
    trigger: Trigger
    time: float


@dataclass
class GestureOptions:
    double_click_seconds: float = 0.300
    long_press_seconds: float = 0.550
    repeat_delay_seconds: float = 0.350
    repeat_interval_seconds: float = 0.100
    max_hold_seconds: float = 30.0


@dataclass
class ButtonPlan:
    """一个按键被配置了哪些动作（决定识别器行为）。"""

    has_single: bool = True
    has_double: bool = False
    has_long: bool = False
    repeat: bool = False


class ButtonGesture:
    """单键状态机。所有时间都来自调用方，便于测试。"""

    def __init__(self, button: str, plan: ButtonPlan, options: GestureOptions) -> None:
        self.button = button
        self.plan = plan
        self.options = options
        self.pressed = False
        self.press_time = 0.0
        self.long_fired = False
        self.long_deadline: Optional[float] = None
        self.awaiting_second = False
        self.second_deadline: Optional[float] = None
        self.repeat_next: Optional[float] = None
        self.double_consumed = False

    # ---------------------------------------------------------------- 输入

    def press(self, now: float) -> List[Fired]:
        fired: List[Fired] = []
        if self.awaiting_second and self.plan.has_double:
            self.awaiting_second = False
            self.second_deadline = None
            self.double_consumed = True
            fired.append(Fired(self.button, Trigger.DOUBLE, now))
        self.pressed = True
        self.press_time = now
        self.long_fired = False
        self.long_deadline = (
            now + self.options.long_press_seconds if self.plan.has_long else None
        )
        self.repeat_next = (
            now + self.options.repeat_delay_seconds if self._repeats() else None
        )
        return fired

    def release(self, now: float) -> List[Fired]:
        if not self.pressed:
            return []
        self.pressed = False
        self.repeat_next = None
        self.long_deadline = None
        if self.long_fired:
            self.long_fired = False
            self.double_consumed = False
            return []
        if self.double_consumed:
            self.double_consumed = False
            return []
        if self.plan.has_double:
            self.awaiting_second = True
            self.second_deadline = now + self.options.double_click_seconds
            return []
        return [Fired(self.button, Trigger.SINGLE, now)]

    def cancel(self, now: float) -> None:
        self.pressed = False
        self.long_fired = False
        self.long_deadline = None
        self.repeat_next = None
        self.awaiting_second = False
        self.second_deadline = None
        self.double_consumed = False

    # ---------------------------------------------------------------- 定时

    def tick(self, now: float) -> List[Fired]:
        fired: List[Fired] = []

        if self.pressed and self.long_deadline is not None and now >= self.long_deadline:
            self.long_deadline = None
            self.long_fired = True
            self.repeat_next = None
            fired.append(Fired(self.button, Trigger.LONG, now))
            if now - self.press_time >= self.options.max_hold_seconds:
                self.pressed = False
            return fired

        if self.pressed and self.repeat_next is not None and now >= self.repeat_next:
            fired.append(Fired(self.button, Trigger.REPEAT, now))
            self.repeat_next = now + self.options.repeat_interval_seconds

        if self.awaiting_second and self.second_deadline is not None and now >= self.second_deadline:
            self.awaiting_second = False
            self.second_deadline = None
            fired.append(Fired(self.button, Trigger.SINGLE, now))

        return fired

    def _repeats(self) -> bool:
        return self.plan.repeat and not self.plan.has_long and not self.plan.has_double


class GestureRouter:
    """把按键边沿分发给单键状态机。"""

    def __init__(self, plans: MutableMapping[str, ButtonPlan], options: Optional[GestureOptions] = None) -> None:
        self.options = options or GestureOptions()
        self._gestures: Dict[str, ButtonGesture] = {
            button: ButtonGesture(button, plan, self.options) for button, plan in plans.items()
        }

    def update_plans(self, plans: MutableMapping[str, ButtonPlan]) -> None:
        self._gestures = {
            button: ButtonGesture(button, plan, self.options) for button, plan in plans.items()
        }

    def feed(self, edge: Edge) -> List[Fired]:
        gesture = self._gestures.get(edge.button)
        if gesture is None:
            return []
        if edge.action == "down":
            return gesture.press(edge.time)
        if edge.action == "up":
            return gesture.release(edge.time)
        gesture.cancel(edge.time)
        return []

    def tick(self, now: float) -> List[Fired]:
        fired: List[Fired] = []
        for gesture in self._gestures.values():
            fired.extend(gesture.tick(now))
        return fired


# ------------------------------------------------------------------ 边沿生成


class EdgeDetector:
    """把“当前按下的按键集合”变成按下/松开边沿。

    用于 RC003 的绝对快照报告和 Chromecast 的单键报告——两者最终都表现为
    一组当前按住的按键。
    """

    def __init__(self) -> None:
        self.active: frozenset = frozenset()

    def reset(self) -> None:
        self.active = frozenset()

    def update(self, current: Iterable[str], now: float) -> List[Edge]:
        current_set = frozenset(current)
        edges: List[Edge] = []
        for button in sorted(self.active - current_set):
            edges.append(Edge(button, "up", now))
        for button in sorted(current_set - self.active):
            edges.append(Edge(button, "down", now))
        self.active = current_set
        return edges

    def release_all(self, now: float) -> List[Edge]:
        edges = [Edge(button, "up", now) for button in sorted(self.active)]
        self.active = frozenset()
        return edges
