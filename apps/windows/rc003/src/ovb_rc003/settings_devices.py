"""Scan and select remotes, check the microphone and manage device drivers."""

from __future__ import annotations

from typing import List

from . import (
    bridge_control_windows,
    bridge_runtime_status,
    config,
    device_catalog,
    key_mapping,
    logging_setup,
    remote_selection,
    shell_targets,
)
from .settings_operations import _driver_action_active_event, _vb_cable_test_active_event


def initialize(ui) -> None:
    ui._remote_devices = []
    ui._remote_scan_busy = False
    ui._remote_scan_valid = False
    ui._device_button_retry = False
    ui._device_button_received = False
    ui._device_retry_old_pid = None
    ui._device_status_pid = None
    ui._device_mic_request = None
    ui._device_mic_passed = False
    ui._device_status_key = ""
    ui._device_bluetooth_snapshot = ("", "")
    ui._device_bluetooth_busy = False
    ui._remote_selection_busy = False
    ui._xiaomi_driver_binding = None
    ui._chromecast_backup_package_installed = False
    ui._driver_binding_key = ""
    ui._xiaomi_driver_busy = False
    ui._xiaomiButtonDriverFinished.connect(ui._on_xiaomi_button_driver_finished)
    ui._remote_selection_message = ""
    ui._remote_switch_pending = None
    ui._remote_save_uncertain = False
    ui._chromecast_setup_client = None
    ui._chromecast_setup_error = ""
    ui._remoteDevicesReady.connect(ui._on_remote_devices_ready)
    ui._deviceBluetoothReady.connect(ui._on_device_bluetooth_ready)
    ui._remoteSwitchReady.connect(ui._on_remote_switch_ready)
    ui._chromecastSetupReady.connect(ui._on_chromecast_setup_ready)
    ui.remoteSelectionChanged.connect(ui.trayStateChanged.emit)


def initialize_selection(ui) -> None:
    selected_device_id = device_catalog.normalize_device_id(
        ui._config.get("selected_device_profile")
    )
    if selected_device_id not in ui._DEVICE_ORDER:
        selected_device_id = device_catalog.RC003_ID
    ui._selected_device_fallback_id = selected_device_id
    ui._selected_device_index = ui._DEVICE_ORDER.index(selected_device_id)


def selected_device_id(ui) -> str:
    from . import remote_selection
    active = remote_selection.active_profile(ui._config)
    if active:
        return active
    if 0 <= ui._selected_device_index < len(ui._DEVICE_ORDER):
        return ui._DEVICE_ORDER[ui._selected_device_index]
    return ui._selected_device_fallback_id


def active_remote_label(ui) -> str:
    from . import remote_selection
    selection = ui._remote_selection()
    return remote_selection.label(ui.activeRemoteKey,
        remote_selection.profile_for_key(selection, ui.activeRemoteKey),
        [row["key"] for row in selection["devices"]])


def xiaomi_button_driver_available(ui) -> bool:
    binding = ui._xiaomi_driver_binding
    return bool(ui._driver_binding_key == ui.activeRemoteKey and binding
                and binding.present and (binding.system_driver or binding.enhanced))


def chromecast_driver_selected(ui) -> bool:
    return ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE


def refresh_xiaomi_button_driver(ui) -> None:
    from . import remote_selection, xiaomi_button_driver
    if ui._xiaomi_driver_busy:
        return
    binding = None
    package_installed = False
    if ui.activeRemoteProfile == remote_selection.RC003_PROFILE:
        try:
            binding = xiaomi_button_driver.current_binding(ui.activeRemoteKey)
        except OSError:
            pass  # Unknown binding is not actionable. Retry on the next refresh.
    elif ui._chromecast_driver_selected():
        try:
            binding = xiaomi_button_driver.current_binding(ui.activeRemoteKey, chromecast=True)
        except (OSError, ValueError):
            pass
        try:
            package_installed = bool(xiaomi_button_driver.installed_backup_packages())
        except OSError:
            pass
    if (ui._xiaomi_driver_binding != binding or ui._driver_binding_key != ui.activeRemoteKey
            or ui._chromecast_backup_package_installed != package_installed):
        ui._xiaomi_driver_binding = binding
        ui._chromecast_backup_package_installed = package_installed
        ui._driver_binding_key = ui.activeRemoteKey
        ui.xiaomiButtonDriverChanged.emit()


def set_xiaomi_enhanced_keys(ui, enabled: bool) -> None:
    from . import remote_selection, xiaomi_button_driver
    page = ui._button_driver_page_index()
    chromecast = ui._chromecast_driver_selected()
    remove_package = chromecast and not enabled
    if (ui._xiaomi_driver_busy or ui.configurationReadOnly
            or (not chromecast and ui.activeRemoteProfile != remote_selection.RC003_PROFILE)):
        return
    if (ui._remote_selection_busy or ui._remote_scan_busy or ui._remote_save_uncertain
            or ui._get_bridge_launch_busy() or ui._bridge_recovery_running
            or ui._bridge_reconnect_busy
            or ui.inputCaptureInUse or ui._settings_save_busy or ui._hid_helper_repair_busy
            or ui._voice_hotkey_busy or ui._endpoint_preflight_busy
            or _vb_cable_test_active_event.is_set() or _driver_action_active_event.is_set()
            or ui._application_exit_intent.is_set()):
        ui._set_error_message("请先结束录音、按键检测或当前设备操作。", page)
        return
    ui.refreshXiaomiButtonDriver()
    if remove_package:
        if not (ui.chromecastBackupPackageInstalled or ui.xiaomiEnhancedKeys):
            ui._set_page_feedback(page, status="本机未检测到无线麦附带的备用驱动。", error="")
            return
    elif not ui.xiaomiButtonDriverAvailable:
        ui._set_error_message("请先连接所选遥控器，并确认系统按键设备已就绪。", page)
        return
    elif enabled == ui.xiaomiEnhancedKeys:
        return
    running = ui._refresh_bridge_status()
    if running is None:
        ui._set_error_message("无法确认服务状态，请稍后再试。", page)
        return
    if ui.voiceRuntimeBusy:
        ui._set_error_message("请先结束录音，再切换按键驱动。", page)
        return
    key = ui.activeRemoteKey
    ui._xiaomi_driver_busy = True
    _remote_feedback(ui, "正在切换所选遥控器的按键驱动…", busy=True)
    ui.xiaomiButtonDriverChanged.emit()
    status = "请在 Windows 提示时确认驱动操作。"
    if remove_package:
        status = "正在卸载备用按键驱动。请在 Windows 提示时确认。"
    ui._set_page_feedback(page, status=status, error="")

    def change_driver():
        resume = False
        refresh_devices = False
        message, error = "", ""
        logger = logging_setup.get_logger(ui._config_root)
        stage = "stop_service" if running else "driver_change"
        try:
            if running:
                if not bridge_control_windows.request_bridge_exit(reason="device_change").stopped:
                    raise ValueError("未能停止遥控器服务，驱动未切换。")
                resume = True
            stage = "driver_change"
            if remove_package:
                result = xiaomi_button_driver.uninstall_chromecast_backup(key)
            elif chromecast:
                result = xiaomi_button_driver.change(key, enabled, chromecast=True)
            else:
                result = xiaomi_button_driver.change(key, enabled)
            logging_setup.log_diagnostic(
                logger, "xiaomi_button_driver", stage=stage, outcome=result.code,
                enabled_requested=enabled, installer_exit_code=result.installer_exit_code,
            )
            message = result.message
            refresh_devices = remove_package and (result.code == "changed" or result.binding_changed)
            if remove_package and result.code == "unconfirmed":
                error = "未确认谷歌已切回原驱动，驱动包仍保留。"
        except (OSError, ValueError, RuntimeError) as exc:
            refresh_devices = remove_package and getattr(exc, "binding_changed", False)
            logging_setup.log_diagnostic(
                logger, "xiaomi_button_driver", failure=True, error=exc, outcome="failed",
                stage=getattr(exc, "stage", stage), enabled_requested=enabled,
                installer_exit_code=getattr(exc, "installer_exit_code", None),
            )
            error = (str(exc) if remove_package and isinstance(exc, xiaomi_button_driver.DriverChangeError)
                     else "未能切换按键驱动，请连接遥控器后重试。")
        except Exception:
            logger.exception("Xiaomi button driver operation failed")
            error = "驱动操作未完成，请重新检查所选遥控器。"
        finally:
            ui._emit_background_result(
                ui._xiaomiButtonDriverFinished, (key, resume, message, error, refresh_devices))

    try:
        ui._start_background_task(change_driver, "xiaomi-button-driver")
    except RuntimeError:
        ui._on_xiaomi_button_driver_finished((key, False, "", "驱动操作未能启动。", False))


def on_xiaomi_button_driver_finished(ui, payload):
    key, resume, message, error, refresh_devices = payload
    ui._xiaomi_driver_busy = False
    _remote_feedback(ui, "")
    ui.refreshXiaomiButtonDriver()
    ui.xiaomiButtonDriverChanged.emit()
    if ui.activeRemoteKey == key:
        if resume and not ui.xiaomiButtonDriverAvailable and not message:
            error = "请唤醒遥控器，再启动服务。"
        ui._set_page_feedback(ui._button_driver_page_index(), status=message, error=error)
        if resume:
            ui._set_bridge_running(False)
            if ui.xiaomiButtonDriverAvailable and not ui._application_exit_intent.is_set():
                ui.startBridge()
        if refresh_devices:
            ui.refreshRemoteDevices()
    ui._schedule_application_exit_poll()


def active_remote_pairing_state(ui) -> str:
    if ui._remote_scan_busy:
        return "checking"
    if not ui._remote_scan_valid:
        return "unchecked"
    return "paired" if any(
        row["key"] == ui.activeRemoteKey and row["profile"] == ui.activeRemoteProfile
        for row in ui._remote_devices
    ) else "selected_missing"


def active_remote_bluetooth_state(ui) -> str:
    key, state = ui._device_bluetooth_snapshot
    return state if key and key == ui.activeRemoteKey else ""


def refresh_device_bluetooth_state(ui) -> None:
    key = ui.activeRemoteKey
    if (not key or ui._device_bluetooth_busy or ui._remote_scan_busy
            or ui._remote_selection_busy or ui._background_shutdown_event.is_set()):
        return
    ui._device_bluetooth_busy = True
    profile = ui.activeRemoteProfile

    def scan():
        from . import remote_selection
        try:
            rows = remote_selection.scan_paired(cancel_event=ui._background_shutdown_event)
            matches = [row for row in rows if row["key"] == key]
            state = ""
            if len(matches) == 1:
                row = matches[0]
                connected = row.get("connected")
                if row["profile"] != profile:
                    state = "conflict"
                elif connected is True:
                    state = "connected"
                elif connected is False:
                    state = "paired_offline"
        except Exception:
            state = ""
        ui._emit_background_result(ui._deviceBluetoothReady, (key, state))

    try:
        ui._start_background_task(scan, "device-page-bluetooth")
    except RuntimeError:
        ui._device_bluetooth_busy = False
        ui._on_device_bluetooth_ready((key, ""))


def on_device_bluetooth_ready(ui, payload: object) -> None:
    ui._device_bluetooth_busy = False
    if not ui._background_shutdown_event.is_set() and payload[0] == ui.activeRemoteKey:
        ui._device_bluetooth_snapshot = payload
        ui.remoteSelectionChanged.emit()


def device_button_receipt_state(ui) -> str:
    if ui._device_button_received:
        return "received"
    if ui._device_retry_old_pid is not None and ui._device_retry_old_pid == ui._device_status_pid:
        return "retry_pending"
    return ""


def device_button_retry_available(ui) -> bool:
    return ui._device_button_retry or (
        ui._bridge_connected
        and ui._raw_input_state == "chromecast_input_payload_unavailable"
        and not ui._device_button_received
    )


def retry_device_button_reception(ui) -> None:
    if (not ui.deviceButtonRetryAvailable or ui._get_bridge_launch_busy()
            or ui._device_mic_request is not None):
        return
    previous_pid = ui._device_status_pid
    ui._begin_bridge_restart(automatic=False)
    if ui._get_bridge_launch_busy():
        ui._device_button_retry = True
        ui._device_button_received = False
        ui._device_retry_old_pid = previous_pid
        ui.deviceButtonStateChanged.emit()


def start_device_mic_test(ui) -> None:
    from . import device_mic_test
    if (not ui._bridge_connected or not ui.activeRemoteKey
            or ui._device_mic_request is not None or ui._get_bridge_launch_busy()
            or ui._get_input_capture_in_use() or ui._remote_selection_busy
            or _vb_cable_test_active_event.is_set()):
        return
    status = bridge_runtime_status.read_status(ui._config_root)
    if status is None or status.voice_active:
        return
    ui._device_mic_passed = False
    try:
        ui._device_mic_request = device_mic_test.begin(ui._config_root, ui.activeRemoteKey)
    except OSError:
        ui._device_mic_request = None
    ui.deviceMicTestChanged.emit()


def stop_device_mic_test(ui) -> None:
    from . import device_mic_test
    if ui._device_mic_request is not None:
        device_mic_test.cancel(ui._config_root, ui._device_mic_request)
        ui._device_mic_request = None
        ui.deviceMicTestChanged.emit()


def reset_device_mic_test(ui) -> None:
    had_result = ui._device_mic_passed
    ui._device_mic_passed = False
    if ui._device_mic_request is not None:
        ui.stopDeviceMicTest()
    elif had_result:
        ui.deviceMicTestChanged.emit()


def poll_device_mic_test(ui) -> None:
    from . import device_mic_test
    request = ui._device_mic_request
    if request is None:
        return
    if not ui._bridge_connected or request.device != ui.activeRemoteKey:
        ui.stopDeviceMicTest()
        return
    result = device_mic_test.poll(ui._config_root, request)
    if result is not None or request.result_due():
        ui._device_mic_passed = result is True
        ui.stopDeviceMicTest()


def remote_device_choices(ui) -> list:
    from . import remote_selection
    selection = ui._remote_selection()
    saved = {row["key"]: row["profile"] for row in selection["devices"]}
    rows = [row for row in ui._remote_devices
            if row["profile"] in remote_selection.KNOWN_PROFILES]
    active = selection["active"]
    present = {row["key"] for row in rows}
    if active and active not in present:
        rows = rows + [{"key": active, "profile": saved[active]}]
    peers = {row["key"] for row in rows} | set(saved)
    xiaomi_choices = {row["key"] for row in rows + selection["devices"]
                      if row["profile"] == remote_selection.RC003_PROFILE}
    can_restore = False
    if not ui.configurationReadOnly and xiaomi_choices and (active or len(xiaomi_choices) > 1):
        try:
            can_restore = config.has_unassigned_remote_settings(
                config.config_path(ui._config_root), config.key_bindings_path(ui._config_root))
        except (OSError, ValueError):
            pass
    choices = []
    for row in rows:
        key, profile = row["key"], row["profile"]
        conflict = key in saved and saved[key] != profile
        ready = ui._remote_scan_valid and key in present and not conflict
        note = ("（设备信息不一致）" if conflict else
                "（待重新读取）" if not ui._remote_scan_valid else
                "（本次未找到）" if key not in present else "")
        choices.append(dict(key=key, profile=profile,
            label=remote_selection.label(key, saved.get(key, profile), peers) + note,
            canUse=ready, isActive=key == active,
            canRestoreLegacy=ready and can_restore and profile == remote_selection.RC003_PROFILE))
    return choices


def _remote_feedback(ui, message: str, *, busy: bool = False) -> None:
    ui._remote_selection_message = message
    ui._remote_selection_busy = busy
    ui.remoteSelectionChanged.emit()


def refresh_remote_devices(ui) -> None:
    if ui._remote_selection_busy or ui._remote_scan_busy or ui._application_exit_intent.is_set():
        return
    ui._remote_scan_busy = True
    ui._remote_scan_valid = False
    _remote_feedback(ui, "正在读取 Windows 已配对的设备…")
    def scan():
        from . import remote_selection
        try:
            try:
                scan_logger = logging_setup.get_logger(ui._config_root)
            except Exception:
                scan_logger = None
            rows = remote_selection.scan_paired(
                cancel_event=ui._background_shutdown_event,
                logger=scan_logger)
            payload = (rows, "")
        except Exception:
            payload = (None, "读取设备失败；请稍后重试，或检查 Windows 蓝牙设置。")
        ui._emit_background_result(ui._remoteDevicesReady, payload)
    try:
        ui._start_background_task(scan, "remote-device-list")
    except RuntimeError:
        ui._remote_scan_busy = False
        _remote_feedback(ui, "设备读取未能启动，请重试。")


def on_remote_devices_ready(ui, payload: object) -> None:
    if ui._background_shutdown_event.is_set():
        return
    rows, error = payload
    ui._remote_scan_busy = False
    ui._remote_scan_valid = rows is not None and not error
    if ui._remote_scan_valid:
        ui._remote_devices = rows
    # A failed refresh is not proof that paired devices were removed.
    _remote_feedback(ui, error or (""
        if any(row["profile"] for row in (rows or [])) else
        "没有找到已配对且支持的遥控器，请先在 Windows 蓝牙设置中配对。"))


def save_remote_selection(ui, selection: dict, *, allow_legacy_binding=True,
                           restore_unassigned=False) -> bool:
    if ui.configurationReadOnly:
        return False
    from . import remote_selection, remote_settings
    try:
        # Read the latest saved settings so device management cannot
        # save unrelated page drafts or overwrite another saved field.
        path = config.config_path(ui._config_root)
        updated = config.load_config(path)
        expected_selection = ui._remote_selection()
        if remote_selection.normalize(updated.get(remote_selection.KEY)) != expected_selection:
            raise remote_settings.RemoteSettingsError("设备列表已更改，请重新打开无线麦后再保存。")
        changed = restore_unassigned or remote_selection.active_key(updated) != selection["active"]
        if changed:
            saved, saved_bindings = config.switch_remote_settings(
                path, config.key_bindings_path(ui._config_root), selection,
                allow_legacy_binding=allow_legacy_binding, restore_unassigned=restore_unassigned,
                expected_selection=expected_selection)
        else:
            updated[remote_selection.KEY] = remote_selection.normalize(selection)
            saved = config.save_config_and_load(path, updated)
    except config.ConfigTransactionError:
        ui._remote_save_uncertain = True
        _remote_feedback(ui, "设备设置保存异常且未能恢复；请重新选择设备并保存成功后再启动服务。")
        return False
    except remote_settings.RemoteSettingsError as error:
        _remote_feedback(ui, str(error))
        return False
    except Exception:
        _remote_feedback(ui, "设备选择保存失败，原选择已保留，请重试。")
        return False
    ui._config = saved
    if changed:
        ui._bindings = saved_bindings
        ui._removed_voice_bindings = config.normalize_voice_product_boundary(saved, saved_bindings)
        ui._load_bindings_into_model()
        ui._voice_hotkeys = {mode: saved["voice_hotkeys"].get(mode.value, "")
                              for mode in ui._TRIGGER_MODE_ORDER}
        if config.voice_hotkey_trigger_for_settings(saved) == "toggle":
            ui._voice_hotkeys[key_mapping.VoiceTriggerMode.HOLD] = config.voice_hotkey_for_provider(
                saved, saved.get("voice_program", {}).get("provider"), trigger="toggle")
        ui._replace_voice_program_settings(saved.get("voice_program"))
        ui._set_voice_program_settings_dirty(False)
        ui._set_mapping_dirty(False)
        ui._selected_endpoint_index = next((index for index, item in enumerate(ui._endpoint_values)
            if (item.name, item.host_api) == (saved.get("output_endpoint_name", ""), saved.get("output_endpoint_host_api", ""))), -1)
        ui.selectedEndpointIndexChanged.emit()
        ui._request_endpoint_options_refresh()
        ui.hotkeyTextChanged.emit()
        ui.holdVoiceHotkeyTextChanged.emit()
        ui.voiceHotkeySourceChanged.emit()
        ui.voiceMappingReadyChanged.emit()
        ui.selectedDeviceIndexChanged.emit()
        ui.selectedDeviceChanged.emit()
        ui.hidHelperStateChanged.emit()
    ui._remote_save_uncertain = False
    ui._bump_settings_revision()
    ui.remoteSelectionChanged.emit()
    if changed:
        ui.loadVoiceHotkeyFromProvider()
    return True


def restore_legacy_remote_settings(ui, key: str) -> None:
    if not any(row["key"] == key and row["canRestoreLegacy"] for row in ui.remoteDeviceChoices):
        _remote_feedback(ui, "没有可恢复给该设备的旧设置。")
        return
    ui._use_remote_device(key, restore_unassigned=True)


def use_remote_device(ui, key: str, *, restore_unassigned=False) -> None:
    from . import remote_selection
    if ui._remote_selection_busy:
        return
    if ui._remote_scan_busy or not ui._remote_scan_valid:
        _remote_feedback(ui, "请等待设备读取完成；读取失败时请刷新后重试。")
        return
    try:
        updated, legacy_binding = remote_selection.select_paired_device(
            ui._remote_selection(), key, ui._remote_devices)
    except remote_selection.SelectionError as exc:
        _remote_feedback(ui, str(exc))
        return
    if key == ui.activeRemoteKey and not ui._remote_save_uncertain and not restore_unassigned:
        if ui.activeRemoteProfile == remote_selection.CHROMECAST_PROFILE:
            ui._change_active_remote(updated, allow_legacy_binding=legacy_binding)
            return
        _remote_feedback(ui, "")
        return
    ui._change_active_remote(updated, allow_legacy_binding=legacy_binding,
                               restore_unassigned=restore_unassigned)


def change_active_remote(ui, updated: dict, *, allow_legacy_binding=True,
                          restore_unassigned=False) -> None:
    if ui.configurationReadOnly:
        return
    if ui._chromecast_setup_client is not None and updated["active"] != ui.activeRemoteKey:
        _remote_feedback(ui, "上次谷歌启用进程尚未退出，请先重新使用当前设备完成清理。")
        return
    if (ui._get_bridge_launch_busy() or ui._bridge_recovery_running
            or ui._xiaomi_driver_busy or ui._bridge_reconnect_busy
            or ui._settings_save_busy or ui._get_input_capture_in_use()
            or ui._hid_helper_repair_busy or ui._voice_hotkey_busy
            or ui._endpoint_preflight_busy or _vb_cable_test_active_event.is_set()
            or _driver_action_active_event.is_set()
            or ui._application_exit_intent.is_set()):
        _remote_feedback(ui, "请先结束正在进行的设置、按键检测或服务操作，再切换设备。")
        return
    if ui._has_unsaved_non_mapping_settings() or ui._mapping_dirty:
        _remote_feedback(ui, "请先保存当前设备的修改，再切换设备；未保存内容不会写给另一台。")
        return
    running = ui._refresh_bridge_status()
    if running is None:
        _remote_feedback(ui, "无法确认服务是否已停止，请重新检查后再切换。")
        return
    ui._remote_switch_pending = (updated, running, allow_legacy_binding, restore_unassigned)
    _remote_feedback(ui, "正在结束旧设备的按键和录音…", busy=True)
    if not running:
        ui._on_remote_switch_ready((True, ""))
        return
    def stop():
        try:
            result = bridge_control_windows.request_bridge_exit(reason="device_change")
            payload = (bool(result.stopped), "旧设备未能正常停止，原选择保留。")
        except Exception:
            payload = (False, "旧设备停止失败，原选择保留。")
        ui._emit_background_result(ui._remoteSwitchReady, payload)
    try:
        ui._start_background_task(stop, "remote-device-switch")
    except RuntimeError:
        ui._remote_switch_pending = None
        _remote_feedback(ui, "切换未能启动，原选择保留。")


def on_remote_switch_ready(ui, payload: object) -> None:
    from PySide6.QtCore import QTimer

    pending = ui._remote_switch_pending
    ui._remote_switch_pending = None
    if pending is None:
        return
    stopped, message = payload
    if not stopped:
        _remote_feedback(ui, message)
        return
    updated, was_running, allow_legacy_binding, restore_unassigned = pending
    ui._set_bridge_running(False)
    ui._set_bridge_connected(False)
    ui._set_bridge_input_states(None)
    if ui._application_exit_intent.is_set():
        _remote_feedback(ui, "设备切换已取消。")
        return
    saved = ui._save_remote_selection(updated, allow_legacy_binding=allow_legacy_binding,
                                        restore_unassigned=restore_unassigned)
    if saved and ui.activeRemoteProfile == "chromecast-remote":
        ui._prepare_chromecast_selection(was_running)
        return
    if saved:
        ui._chromecast_setup_error = ""
        if not updated["active"]:
            message = "当前设备已移除，请重新选择设备。"
        elif restore_unassigned:
            message = "已将旧设置恢复给所选遥控器。"
        elif not ui.activeRemoteReady:
            message = "已保存选择；当前型号尚未提供接收。"
        else:
            message = ""
        _remote_feedback(ui, message)
    else:
        ui._remote_selection_busy = False
        ui.remoteSelectionChanged.emit()
    if was_running and ui.activeRemoteKey and ui.activeRemoteReady and not ui._remote_save_uncertain:
        ui._set_bridge_launch_phase("starting")
        QTimer.singleShot(0, ui._start_bridge_process)


def prepare_chromecast_selection(ui, was_running: bool) -> None:
    key = ui.activeRemoteKey
    ui._chromecast_setup_error = ""
    _remote_feedback(ui, "正在准备谷歌遥控器…", busy=True)

    def prepare():
        success, detail = False, ""
        try:
            if ui._chromecast_setup_client is not None:
                ui._chromecast_setup_client.stop()
                ui._chromecast_setup_client = None
            if ui._application_exit_intent.is_set() or ui._background_shutdown_event.is_set():
                raise RuntimeError("设备准备已取消。")
            success = True
        except Exception as exc:
            detail = str(exc) if isinstance(exc, RuntimeError) else "设备准备失败，请重新使用此设备。"
        finally:
            client = ui._chromecast_setup_client
            if client is not None:
                try:
                    client.stop()
                    ui._chromecast_setup_client = None
                except RuntimeError:
                    success = False
                    detail = "谷歌启用进程尚未退出，请稍后重新使用此设备。"
            ui._emit_background_result(ui._chromecastSetupReady,
                                         (key, success, detail, was_running))
    try:
        ui._start_background_task(prepare, "chromecast-setup")
    except RuntimeError:
        ui._on_chromecast_setup_ready((key, False, "设备准备未能启动，请重试。", was_running))


def on_chromecast_setup_ready(ui, payload: object) -> None:
    from PySide6.QtCore import QTimer

    key, success, detail, was_running = payload
    if key != ui.activeRemoteKey or ui._background_shutdown_event.is_set():
        return
    if ui._application_exit_intent.is_set():
        _remote_feedback(ui, "设备准备已取消。")
        return
    ui._chromecast_setup_error = "" if success else detail
    _remote_feedback(ui, "" if success else detail)
    if not success:
        ui._set_error_message(detail, ui._DEVICE_PAGE_INDEX)
    else:
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    if success and was_running:
        ui._set_bridge_launch_phase("starting")
        QTimer.singleShot(0, ui._start_bridge_process)


def get_device_options(ui) -> List[str]:
    return [
        device_catalog.profile_for(device_id).display_name
        for device_id in ui._DEVICE_ORDER
    ]


def get_device_catalog_available() -> bool:
    return device_catalog.CATALOG_ERROR is None


def get_device_catalog_error_text() -> str:
    if device_catalog.CATALOG_ERROR is None:
        return ""
    return "设备目录不可用：" + device_catalog.CATALOG_ERROR


def get_selected_device_index(ui) -> int:
    if ui.activeRemoteKey:
        return ui._DEVICE_ORDER.index(ui._selected_device_id())
    return ui._selected_device_index


def set_selected_device_index(ui, value: int) -> None:
    if ui.activeRemoteKey:
        return  # Only the device page's explicit entity confirmation may switch.
    if value == ui._selected_device_index or not (0 <= value < len(ui._DEVICE_ORDER)):
        return
    ui._selected_device_index = value
    ui._selected_device_fallback_id = ui._DEVICE_ORDER[value]
    ui.selectedDeviceIndexChanged.emit()
    ui.selectedDeviceChanged.emit()
    ui._mark_settings_dirty(ui._DEVICE_PAGE_INDEX)


def get_is_rc003_device(ui) -> bool:
    return ui._selected_device_id() == device_catalog.RC003_ID


def get_selected_device_description(ui) -> str:
    if device_catalog.CATALOG_ERROR is not None:
        return ui._get_device_catalog_error_text()
    return device_catalog.profile_for(ui._selected_device_id()).description


def open_bluetooth_settings(ui) -> None:
    ui._report_external_target(
        shell_targets.open_external_target(shell_targets.BLUETOOTH_SETTINGS_URI),
        ui._DEVICE_PAGE_INDEX,
    )
