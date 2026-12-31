"""配置与动作派发测试：默认映射、序列化往返、dry-run 执行、重复触发语义。"""

import json

import pytest

from remotemic_mac import actions, daemon, mapping


@pytest.fixture()
def tmp_config(tmp_path):
    return tmp_path / "config.json"


def test_default_config_is_for_chromecast_remote(tmp_config):
    from remotemic_mac import devices

    config = mapping.MappingConfig.load(tmp_config)
    assert config.device == devices.CHROMECAST_REMOTE
    for button in devices.CHROMECAST_BUTTONS:
        if button == "mic":
            continue  # 语音键只走 ATVV，不产生 HID 报告
        assert button in config.bindings, button
    # Chromecast 的语音键只走 ATVV（遥控器发起），不产生 HID 报告，因此没有 mic 绑定
    assert "mic" not in config.bindings
    assert config.bindings["ok"].single.kind == "space"
    assert config.bindings["ok"].long is not None
    assert config.bindings["ok"].long.kind == "media"
    assert config.bindings["ok"].long.value == "play_pause"
    assert config.bindings["home"].single.kind == "key_combo"


def devices_rc003():
    from remotemic_mac import devices

    return devices.XIAOMI_RC003


def test_xiaomi_config_still_has_all_buttons_and_hold_to_talk(tmp_config):
    from remotemic_mac import devices

    config = mapping.MappingConfig.create_default(devices.XIAOMI_RC003, tmp_config)
    assert config.device == devices.XIAOMI_RC003
    for button in devices.RC003_BUTTONS:
        assert button in config.bindings, button
    assert config.bindings["mic"].single.kind == "voice_hold"


def test_save_load_roundtrip(tmp_config):
    config = mapping.MappingConfig.load(tmp_config)
    assert config.bt_log_recovery is False
    config.bt_log_recovery = True
    config.voice.transcribe = True
    config.voice.gain_db = 6.0
    config.bindings["tv"].single.kind = "open_url"
    config.bindings["tv"].single.target = "https://example.com"
    path = config.save()
    assert path.exists()

    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["voice"]["transcribe"] is True
    assert raw["options"]["bt_log_recovery"] is True

    reloaded = mapping.MappingConfig.load(path)
    assert reloaded.bt_log_recovery is True
    assert reloaded.voice.transcribe is True
    assert reloaded.voice.gain_db == 6.0
    assert reloaded.bindings["tv"].single.kind == "open_url"
    assert reloaded.bindings["tv"].single.target == "https://example.com"


def test_bad_config_falls_back_to_defaults(tmp_config):
    tmp_config.write_text("{ this is not json", encoding="utf-8")
    config = mapping.MappingConfig.load(tmp_config)
    assert config.bindings["ok"].single.kind == "space"


def test_plans_skip_mic_and_disable_repeat_for_secondary_actions(tmp_config):
    config = mapping.MappingConfig.load(tmp_config)
    plans = config.plans()
    assert "mic" not in plans
    assert plans["up"].repeat is True
    config.bindings["up"].double = mapping.Action("media", value="volume_up")
    plans = config.plans()
    assert plans["up"].has_double is True
    assert plans["up"].repeat is False


def test_repeat_trigger_uses_single_action(tmp_config):
    config = mapping.MappingConfig.load(tmp_config)
    action = config.action_for("up", "repeat")
    assert action is not None and action.kind == "arrow_up"


def test_gesture_options_come_from_config(tmp_config):
    config = mapping.MappingConfig.load(tmp_config)
    config.double_click_seconds = 0.25
    config.long_press_seconds = 0.7
    options = config.gesture_options()
    assert options.double_click_seconds == 0.25
    assert options.long_press_seconds == 0.7


def test_executor_dry_run_covers_every_action_kind(capsys):
    executor = actions.Executor(dry_run=True, verbose=True)
    cases = [
        mapping.Action("arrow_up"),
        mapping.Action("return"),
        mapping.Action("escape"),
        mapping.Action("delete"),
        mapping.Action("tab"),
        mapping.Action("space"),
        mapping.Action("key_combo", keys=["cmd", "tab"]),
        mapping.Action("media", value="volume_up"),
        mapping.Action("mouse", value="left", text="2"),
        mapping.Action("text", text="你好 mac"),
        mapping.Action("open_app", target="Safari"),
        mapping.Action("open_url", target="https://example.com"),
        mapping.Action("shell", value="echo hi"),
    ]
    for action in cases:
        executor.execute(action)
    output = capsys.readouterr().out
    assert "key" in output
    assert "media nx_key=0" in output
    assert "mouse left x2" in output
    assert "Safari" in output
    assert "https://example.com" in output
    assert "echo hi" in output


def test_executor_ignores_voice_and_none():
    executor = actions.Executor(dry_run=True)
    executor.execute(mapping.Action("none"))
    executor.execute(mapping.Action("voice_hold"))


def test_executor_rejects_unknown_kind():
    executor = actions.Executor(dry_run=True)
    with pytest.raises(actions.ActionError):
        executor.execute(mapping.Action("teleport"))


def test_keycode_table_has_expected_entries():
    assert actions.keycode_for("up") == 126
    assert actions.keycode_for("escape") == 53
    assert actions.keycode_for("return") == 36
    assert actions.keycode_for("a") == 0
    with pytest.raises(actions.ActionError):
        actions.keycode_for("no-such-key")


def test_daemon_inject_dry_run_dispatch(tmp_config):
    d = daemon.Daemon(config_path=tmp_config, dry_run=True, verbose=False)
    d.inject("ok", "down", at=1.0)
    d.inject("ok", "up", at=1.05)
    assert d.action_count == 1


def test_daemon_inject_long_press(tmp_config):
    d = daemon.Daemon(config_path=tmp_config, dry_run=True, verbose=False)
    d.config.bindings["ok"].long = mapping.Action("media", value="play_pause")
    d.router.update_plans(d.config.plans())
    d.inject("ok", "down", at=1.0)
    fired = d.router.tick(1.6)
    assert [item.trigger.value for item in fired] == ["long"]
    d.inject("ok", "up", at=1.7)
