"""手势状态机测试：立即单击、双击延迟、长按抑制、连发、边沿检测。"""

from remotemic_mac import events


OPTIONS = events.GestureOptions(
    double_click_seconds=0.300,
    long_press_seconds=0.550,
    repeat_delay_seconds=0.350,
    repeat_interval_seconds=0.100,
    max_hold_seconds=10.0,
)


def _router(**plans):
    return events.GestureRouter(dict(plans), OPTIONS)


def test_single_click_fires_immediately_without_secondary_actions():
    router = _router(ok=events.ButtonPlan())
    fired = router.feed(events.Edge("ok", "down", 1.0)) + router.feed(events.Edge("ok", "up", 1.05))
    assert [item.trigger for item in fired] == [events.Trigger.SINGLE]


def test_double_click_delays_single_until_window_expires():
    router = _router(ok=events.ButtonPlan(has_double=True))
    assert router.feed(events.Edge("ok", "down", 1.0)) == []
    fired = router.feed(events.Edge("ok", "up", 1.05))
    assert fired == []
    # 窗口内第二次按下 → 双击立即触发（在按下沿，不等抬起）
    fired = router.feed(events.Edge("ok", "down", 1.2))
    assert [item.trigger for item in fired] == [events.Trigger.DOUBLE]
    assert router.feed(events.Edge("ok", "up", 1.25)) == []
    assert router.tick(1.6) == []


def test_double_click_window_expiry_emits_single():
    router = _router(ok=events.ButtonPlan(has_double=True))
    router.feed(events.Edge("ok", "down", 1.0))
    router.feed(events.Edge("ok", "up", 1.05))
    assert router.tick(1.2) == []
    fired = router.tick(1.5)
    assert [item.trigger for item in fired] == [events.Trigger.SINGLE]


def test_long_press_fires_at_threshold_and_suppresses_single():
    router = _router(ok=events.ButtonPlan(has_long=True))
    router.feed(events.Edge("ok", "down", 1.0))
    assert router.tick(1.3) == []
    fired = router.tick(1.56)
    assert [item.trigger for item in fired] == [events.Trigger.LONG]
    assert router.feed(events.Edge("ok", "up", 1.7)) == []


def test_repeat_only_when_configured_and_no_secondary_actions():
    router = _router(up=events.ButtonPlan(repeat=True))
    router.feed(events.Edge("up", "down", 1.0))
    assert router.tick(1.2) == []
    fired = router.tick(1.36)
    assert [item.trigger for item in fired] == [events.Trigger.REPEAT]
    fired = router.tick(1.47)
    assert [item.trigger for item in fired] == [events.Trigger.REPEAT]
    router.feed(events.Edge("up", "up", 1.5))
    assert router.tick(1.9) == []


def test_repeat_is_disabled_when_button_also_has_double_or_long():
    router = _router(up=events.ButtonPlan(repeat=True, has_long=True))
    router.feed(events.Edge("up", "down", 1.0))
    fired = router.tick(1.56)
    assert [item.trigger for item in fired] == [events.Trigger.LONG]
    assert router.tick(1.8) == []  # 长按已触发，之后不再连发
    assert router.tick(1.97) == []


def test_edge_detector_reports_down_up_and_ignores_repeats():
    detector = events.EdgeDetector()
    edges = detector.update({"ok", "up"}, 1.0)
    assert {(edge.button, edge.action) for edge in edges} == {("ok", "down"), ("up", "down")}
    assert detector.update({"ok", "up"}, 1.1) == []
    edges = detector.update({"ok"}, 1.2)
    assert [(edge.button, edge.action) for edge in edges] == [("up", "up")]
    edges = detector.update(set(), 1.3)
    assert [(edge.button, edge.action) for edge in edges] == [("ok", "up")]


def test_edge_detector_release_all_on_disconnect():
    detector = events.EdgeDetector()
    detector.update({"ok"}, 1.0)
    edges = detector.release_all(1.1)
    assert [(edge.button, edge.action) for edge in edges] == [("ok", "up")]


def test_router_handles_two_buttons_independently():
    router = _router(ok=events.ButtonPlan(has_double=True), back=events.ButtonPlan())
    router.feed(events.Edge("ok", "down", 1.0))
    router.feed(events.Edge("ok", "up", 1.02))
    fired = router.feed(events.Edge("back", "down", 1.05))
    fired += router.feed(events.Edge("back", "up", 1.06))
    assert [item.button for item in fired] == ["back"]
    assert [item.trigger for item in router.tick(1.6)] == [events.Trigger.SINGLE]
