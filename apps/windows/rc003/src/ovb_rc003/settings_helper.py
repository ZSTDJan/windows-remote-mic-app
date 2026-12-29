"""Check elevation helper availability and handle setup, repair and removal."""

from __future__ import annotations

import sys

from . import (
    __version__,
    config,
    device_catalog,
    hid_elevation_windows,
    hid_helper_consumers,
    logging_setup,
    product_identity,
)


def initialize(ui) -> None:
    ui._hid_helper_frozen_distribution = bool(
        getattr(sys, "frozen", False)
    )
    ui._hid_helper_offer_id = (
        hid_elevation_windows.bundled_helper_offer_id()
    )
    ui._hid_helper_state = (
        hid_elevation_windows.inspect_installed_helper()
    )
    if (
        ui._hid_helper_frozen_distribution
        and ui._hid_helper_state.available
        and not hid_helper_consumers.current_consumer_is_registered(
            ui._config_root
        )
    ):
        ui._hid_helper_state = hid_elevation_windows.HidHelperState(
            False, "helper_consumer_unregistered"
        )
    ui._hid_helper_process_elevated = (
        hid_elevation_windows.is_process_elevated()
    )
    ui._hid_helper_can_self_elevate = (
        not ui._hid_helper_frozen_distribution
        or hid_elevation_windows.can_current_user_self_elevate()
    )
    ui._hid_helper_installed_distribution = (
        hid_elevation_windows.is_installed_distribution()
    )
    ui._hid_helper_portable_distribution = (
        ui._hid_helper_frozen_distribution
        and not ui._hid_helper_installed_distribution
    )
    ui._hidHelperRepairReady.connect(
        ui._on_hid_helper_repair_ready
    )
    ui._hidHelperRemovalReady.connect(
        ui._on_hid_helper_removal_ready
    )


def initialize_prompt(ui) -> None:
    ui._hid_helper_setup_prompted_offer_id = str(
        ui._config.get("hid_helper_setup_prompted_offer_id", "")
    )
    ui._hid_helper_setup_attempted_this_session = False


def hid_helper_needs_repair(ui) -> bool:
    return (
        not getattr(sys, "frozen", False)
        and ui._hid_helper_frozen_distribution
        and (
            ui._hid_helper_cleanup_pending()
            or (
                not ui._hid_helper_state.available
                and not ui._hid_helper_process_elevated
            )
        )
    )


def hid_helper_account_unsupported(ui) -> bool:
    return (
        ui._hid_helper_needs_repair()
        and not ui._hid_helper_can_self_elevate
    )


def hid_helper_cleanup_pending(ui) -> bool:
    return (
        ui._hid_helper_state.available
        and ui._hid_helper_state.detail == "helper_cleanup_pending"
    )


def hid_helper_repair_available(ui) -> bool:
    return (
        ui._selected_device_id() == device_catalog.RC003_ID
        and ui._hid_helper_frozen_distribution
        and ui._hid_helper_can_self_elevate
        and not hid_elevation_windows.is_newer_helper_state(
            ui._hid_helper_state
        )
        and ui._hid_helper_needs_repair()
    )


def hid_helper_setup_required(ui) -> bool:
    return (
        not getattr(sys, "frozen", False)
        and ui._selected_device_id() == device_catalog.RC003_ID
        and ui._hid_helper_portable_distribution
        and not ui._hid_helper_process_elevated
        and ui._hid_helper_can_self_elevate
        and not ui._hid_helper_state.available
        and not hid_elevation_windows.is_newer_helper_state(
            ui._hid_helper_state
        )
    )


def set_hid_helper_repair_busy(ui, value: bool) -> None:
    value = bool(value)
    if value == ui._hid_helper_repair_busy:
        return
    ui._hid_helper_repair_busy = value
    ui.hidHelperRepairBusyChanged.emit()


def set_hid_helper_state(
    ui, state: hid_elevation_windows.HidHelperState
) -> None:
    if state == ui._hid_helper_state:
        return
    ui._hid_helper_state = state
    ui.hidHelperStateChanged.emit()


def claim_portable_hid_setup_prompt(ui) -> bool:
    if ui._hid_helper_setup_attempted_this_session:
        return False
    ui._hid_helper_setup_attempted_this_session = True
    if (
        not ui._hid_helper_setup_required()
        or not ui._hid_helper_offer_id
        or ui._hid_helper_setup_prompted_offer_id
        == ui._hid_helper_offer_id
        or ui._hid_helper_repair_busy
        or ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
        or ui._background_shutdown_event.is_set()
    ):
        return False
    return ui._record_hid_helper_setup_prompted()


def record_hid_helper_setup_prompted(ui) -> bool:
    if ui.configurationReadOnly:
        return False
    offer_id = ui._hid_helper_offer_id
    if not offer_id:
        if ui._hid_helper_portable_distribution:
            message = (
                "当前程序文件不完整。请完整解压 ZIP，"
                f"再运行根目录里的 {product_identity.windows_executable_name(__version__)}。"
            )
        else:
            message = "安装文件不完整，请重新安装当前版本。"
        ui._set_error_message(message, ui._DEVICE_PAGE_INDEX)
        return False
    if ui._hid_helper_setup_prompted_offer_id == offer_id:
        return True
    updated = dict(ui._config)
    updated["hid_helper_setup_prompted_offer_id"] = offer_id
    try:
        loaded = config.save_config_and_load(
            config.config_path(ui._config_root),
            updated,
        )
    except (OSError, ValueError, config.ConfigTransactionError):
        action_text = (
            "启用改键"
            if ui._hid_helper_portable_distribution
            else "修复权限"
        )
        ui._set_error_message(
            f"无法记录首次提示状态，请在“按键接收”中点击“{action_text}”重试。",
            ui._DEVICE_PAGE_INDEX,
        )
        return False
    ui._config = loaded
    ui._hid_helper_setup_prompted_offer_id = offer_id
    return True


def begin_hid_helper_repair(ui) -> None:
    if (
        ui._hid_helper_repair_busy
        or not ui._hid_helper_repair_available()
        or ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
        or ui._background_shutdown_event.is_set()
    ):
        return
    if not ui._record_hid_helper_setup_prompted():
        return
    ui._set_hid_helper_repair_busy(True)
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_status_message(
        "请在 Windows 提示中确认管理员权限…",
        ui._DEVICE_PAGE_INDEX,
    )

    def run() -> None:
        state = hid_helper_consumers.install_for_current_consumer(
            ui._config_root,
            hid_elevation_windows.request_install_elevation,
        )
        ui._emit_background_result(
            ui._hidHelperRepairReady,
            state,
        )

    try:
        ui._start_background_task(run, "remote-mic-hid-helper-repair")
    except RuntimeError as exc:
        ui._set_hid_helper_repair_busy(False)
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(str(exc), ui._DEVICE_PAGE_INDEX)


def on_hid_helper_repair_ready(ui, payload: object) -> None:
    ui._set_hid_helper_repair_busy(False)
    state = (
        payload
        if isinstance(payload, hid_elevation_windows.HidHelperState)
        else hid_elevation_windows.HidHelperState(
            False, "hid_helper_setup_result_unavailable"
        )
    )
    ui._set_hid_helper_state(state)
    logging_setup.write_parent_hid_helper_event(
        "setup_result",
        available=state.available,
        detail=state.detail,
        root=ui._config_root,
    )
    if state.available:
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
        if state.detail == "helper_cleanup_pending":
            ui._set_status_message(
                "自定义按键映射可用，旧权限组件尚未清理，请重试。",
                ui._DEVICE_PAGE_INDEX,
            )
        else:
            ui._set_status_message(
                "管理员按键组件已启用。",
                ui._DEVICE_PAGE_INDEX,
            )
        if (
            ui._bridge_running
            and not ui._maintenance_exit_pending
            and not ui._application_exit_requested
            and not ui._application_exit_confirmed
            and not ui._application_exit_intent.is_set()
            and not ui._background_shutdown_event.is_set()
        ):
            ui.restartBridge()
        return

    ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
    if state.detail == "uac_cancelled":
        message = (
            "未确认管理员权限。全部自定义按键映射已停用，"
            "只保留 Windows 原始按键操作。"
        )
    elif state.detail == "current_account_cannot_self_elevate":
        message = (
            "当前账号无法直接完成管理员授权。"
            "请确认正在使用管理员账号后重试。"
        )
    elif hid_elevation_windows.is_newer_helper_state(state):
        message = (
            "检测到较新版本的管理员按键组件。"
            "当前版本不能覆盖，请使用或重新安装较新版本。"
        )
    elif state.detail == "bundled_helper_missing":
        if ui._hid_helper_portable_distribution:
            message = (
                "当前程序文件不完整。请完整解压 ZIP，"
                f"再运行根目录里的 {product_identity.windows_executable_name(__version__)}。"
            )
        else:
            message = "安装文件不完整，请重新安装当前版本。"
    elif state.detail in {
        "hid_helper_operation_busy",
        f"hid_helper_setup_exit_{hid_elevation_windows.HELPER_EXIT_OPERATION_BUSY}",
    }:
        message = "另一个管理员按键操作正在进行，请稍后重试。"
    elif state.detail in {
        "hid_helper_setup_timeout",
        "hid_helper_setup_terminate_failed",
        "hid_helper_setup_terminate_wait_failed",
        "hid_helper_setup_wait_failed",
    }:
        action_text = (
            "启用改键"
            if ui._hid_helper_portable_distribution
            else "修复权限"
        )
        message = f"请再次尝试点击“{action_text}”；仍失败时打开运行日志。"
    elif state.detail in {
        f"hid_helper_setup_exit_{hid_elevation_windows.HELPER_EXIT_REQUIRES_ADMIN}",
        f"hid_helper_setup_exit_{hid_elevation_windows.HELPER_EXIT_VALIDATION_FAILED}",
        f"hid_helper_setup_exit_{hid_elevation_windows.HELPER_EXIT_UNEXPECTED_FAILURE}",
    } or hid_elevation_windows.is_helper_setup_failure_detail(state.detail):
        action_text = (
            "启用改键"
            if ui._hid_helper_portable_distribution
            else "修复权限"
        )
        message = f"请再次尝试点击“{action_text}”；仍失败时打开运行日志。"
    else:
        message = (
            "管理员按键组件启用失败。全部自定义按键映射已停用，"
            "只保留 Windows 原始按键操作。"
        )
    ui._set_error_message(message, ui._DEVICE_PAGE_INDEX)


def remove_hid_helper(ui) -> None:
    if (
        ui._hid_helper_repair_busy
        or ui._xiaomi_driver_busy
        or ui._remote_selection_busy
        or ui._get_bridge_launch_busy()
        or ui._bridge_recovery_running
        or ui._bridge_reconnect_busy
        or not ui._hid_helper_portable_distribution
        or not ui._hid_helper_can_self_elevate
        or not ui._hid_helper_state.available
        or ui._maintenance_exit_pending
        or ui._application_exit_requested
        or ui._application_exit_confirmed
        or ui._application_exit_intent.is_set()
        or ui._background_shutdown_event.is_set()
    ):
        return
    ui._set_hid_helper_repair_busy(True)
    ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
    ui._set_status_message(
        "正在处理管理员按键组件…",
        ui._DEVICE_PAGE_INDEX,
    )

    def run() -> None:
        state = hid_helper_consumers.remove_for_portable_consumer(
            ui._config_root,
            hid_elevation_windows.request_uninstall_elevation,
        )
        ui._emit_background_result(
            ui._hidHelperRemovalReady,
            state,
        )

    try:
        ui._start_background_task(run, "remote-mic-hid-helper-removal")
    except RuntimeError as exc:
        ui._set_hid_helper_repair_busy(False)
        ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_error_message(str(exc), ui._DEVICE_PAGE_INDEX)


def on_hid_helper_removal_ready(ui, payload: object) -> None:
    ui._set_hid_helper_repair_busy(False)
    state = (
        payload
        if isinstance(payload, hid_elevation_windows.HidHelperState)
        else hid_elevation_windows.HidHelperState(
            False, "hid_helper_removal_result_unavailable"
        )
    )
    logging_setup.write_parent_hid_helper_event(
        "removal_result",
        available=state.available,
        detail=state.detail,
        root=ui._config_root,
    )
    if state.available:
        ui._set_hid_helper_state(
            hid_elevation_windows.HidHelperState(
                False, "helper_manifest_missing"
            )
        )
        ui._set_error_message("", ui._DEVICE_PAGE_INDEX)
        ui._set_status_message(
            "管理员按键组件已移除。",
            ui._DEVICE_PAGE_INDEX,
        )
        if (
            ui._bridge_running
            and not ui._maintenance_exit_pending
            and not ui._application_exit_requested
            and not ui._application_exit_confirmed
            and not ui._application_exit_intent.is_set()
            and not ui._background_shutdown_event.is_set()
        ):
            ui.restartBridge()
        return

    ui._set_status_message("", ui._DEVICE_PAGE_INDEX)
    if state.detail == "uac_cancelled":
        message = "未确认管理员权限，管理员按键组件没有移除。"
    elif state.detail == "current_account_cannot_self_elevate":
        message = (
            "当前 Windows 账号不能移除管理员按键组件。"
            "请登录原管理员账号后重试。"
        )
    elif state.detail == "helper_preserved_newer_contract":
        message = "检测到较新版本正在使用，管理员按键组件未移除。"
    elif state.detail == "helper_consumer_marker_restore_failed":
        message = (
            "权限没有移除，但当前版本的使用记录未能恢复。"
            "请保留程序文件并重新打开后再试。"
        )
    else:
        message = "管理员按键组件移除失败，请稍后重试。"
    ui._set_error_message(message, ui._DEVICE_PAGE_INDEX)
