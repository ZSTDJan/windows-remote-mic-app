"""``python -m ovb_rc003`` (or the packaged versioned Windows executable,
built from the standalone ``src/launcher.py`` entry point - see XRBM-021):

- (no args)     open the settings window - the DEFAULT double-click
                behavior. One per-session application guard owns the window,
                notification icon, bridge worker and embedded navigator; a
                repeat launch of the same copy restores that process. A
                different version/location asks to switch, waits for the old
                copy to exit normally, then continues the original launch.
- ``--settings``  open the settings window (explicit form of the default)
- ``--background``  start the desktop shell hidden in the notification area
- ``--bridge``  compatibility form for old shortcuts. It starts the same
                desktop application hidden and asks that single process to
                run its bridge worker; it never creates a second long-lived
                bridge process.
- ``--bridge-from-settings``  HIDDEN compatibility marker retained in old
                launch commands. Current product startup already routes
                ``--bridge`` to the one desktop process, so the marker has no
                separate runtime role.
- ``--request-exit``  HIDDEN maintenance entry point. It writes one bounded,
                 atomic full-exit request for the resident desktop process and
                 waits for the application mutex to disappear. It never opens
                 a window or starts BLE, HID, navigation, or audio resources.
- ``--install-hid-helper`` / ``--uninstall-hid-helper``  HIDDEN maintenance
                 entry points used by the per-user installer. The ordinary
                 desktop executable records the calling distribution and only
                 then asks the narrow bundled helper to elevate. These modes
                 never construct the desktop window or start device resources.
- ``--dry-run``   import every first-party module and exit 0, touching no
                   GUI, BLE, Raw Input, or audio device - the safe smoke
                  check build-candidate.ps1 and
                  .github/workflows/windows-rc003-ci.yml run against a
                  freshly built artifact (XRBM-014 review RETRY P2 #3: a
                   build that produces an executable which cannot even be
                   launched is not caught by the PyInstaller build step
                   alone).
- ``--qt-runtime-check``  HIDDEN build-only smoke check that imports the Qt
                   modules used by the settings window and verifies the
                   frozen main QML file exists. It constructs no window and
                   touches no BLE/HID/audio resource.
- ``--probe-rc003-candidate``  HIDDEN disposable ATVV query worker. One
                  device ID arrives through an inherited anonymous pipe;
                  it never opens the desktop or acquires bridge ownership.
                  Cancellation/timeout is handled by its owning parent.
- ``--diagnose-ble-candidates <result-path>``  HIDDEN, undocumented in
                  ``--help`` on purpose (XRBM-035 RETRY 1): the settings
                  window's "检查与修复" page's BLE candidate check
                  re-invokes this same entry point (source:
                  ``sys.executable -m ovb_rc003 --diagnose-ble-candidates
                  <result-path>``; frozen build: the packaged .exe
                  re-invoked with just the flag + path - see
                  ``windows_diagnostics.build_ble_diagnostics_subprocess_
                  command()``) as a disposable CHILD PROCESS purely so the
                  parent can forcibly terminate/kill it with a real,
                  OS-confirmed hard bound if the native WinRT call it makes
                  never returns - something no in-process asyncio
                  cancellation can guarantee (see
                  ``windows_diagnostics.py``'s "-- BLE candidate --"
                  section for the full story). ``<result-path>`` is where
                  this process writes its ONE, strictly-shaped result JSON
                  file - NEVER stdout, which a real PyInstaller
                  ``console=False`` build sets to ``None`` (see that same
                  module section for the citation) - and a missing/empty
                  path here fails this branch CLOSED (a nonzero exit,
                  before ever attempting discovery, never a fallback
                  location and never falling through to running the
                bridge). Never launched by a real end user directly; not
                part of this program's public CLI surface.
- ``--diagnose-vb-cable-loopback <request-path> <result-path>``  HIDDEN
                child-process entry point for the explicit active audio
                test. The parent can terminate this disposable process if
                PortAudio blocks while opening, running, or closing a
                stream, so settings shutdown never depends on that native
                call returning in-process.
- ``--preflight-output-endpoint <request-path> <result-path>``  HIDDEN
                child-process entry point for opening one selected audio
                endpoint. It uses the same bounded disposable-process
                boundary, so a blocked PortAudio open/close cannot freeze
                the settings window.
- ``--rc003-hid-injector --pid <pid>``  HIDDEN child-process entry point for
                the verified HID tap injector. It validates the current
                RC003 WUDFHost target and returns a stable exit code; it never
                 falls through to settings or bridge startup.
- ``--element-navigation``  HIDDEN compatibility entry point for older
                   standalone navigator launches. Normal product navigation
                   is hosted by the desktop Qt process; this branch never
                   falls through to desktop or bridge startup.
- ``--version``  print the exact application version and exit without opening
                 the desktop application.
- ``--help``/``-h``  print this usage and exit 0

``--settings``, ``--bridge``, ``--request-exit``, ``--dry-run``, ``--qt-runtime-check``,
``--diagnose-ble-candidates``, ``--diagnose-vb-cable-loopback``,
``--preflight-output-endpoint`` and
``--version``/``--help``/``-h`` are all checked and dispatched before desktop startup.
Dry-run, diagnostics and help touch neither application nor bridge ownership.
"""

from __future__ import annotations

import os
import sys
import time
import uuid

from . import __version__
from . import dev_session
from . import product_identity

SETTINGS_STARTUP_FAILED_EXIT_CODE = 15
ELEMENT_NAVIGATION_RUNTIME_FAILED_EXIT_CODE = 18
APPLICATION_EXIT_REQUEST_FAILED_EXIT_CODE = 19
APPLICATION_EXIT_REQUEST_TIMEOUT_EXIT_CODE = 20
APPLICATION_EXIT_REQUEST_REJECTED_EXIT_CODE = 21
HID_HELPER_MAINTENANCE_FAILED_EXIT_CODE = 24
HID_HELPER_ACCOUNT_UNSUPPORTED_EXIT_CODE = 25
DESKTOP_PERMISSION_UNAVAILABLE_EXIT_CODE = 26
INSTALLER_MAINTENANCE_ACTIVE_EXIT_CODE = 27
LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE = 28
HID_CONSUMER_REGISTRATION_TIMEOUT_SECONDS = 2.0
INVALID_ARGUMENTS_EXIT_CODE = 2
APPLICATION_EXIT_REQUEST_TIMEOUT_SECONDS = 45.0
APPLICATION_EXIT_REQUEST_POLL_SECONDS = 0.1
APPLICATION_HANDOFF_TIMEOUT_SECONDS = 180.0
APPLICATION_HANDOFF_POLL_SECONDS = 0.1
APPLICATION_HANDOFF_CAPABILITY_WAIT_SECONDS = 10.0
APPLICATION_HANDOFF_REQUEST_GRACE_SECONDS = 5.0
APPLICATION_HANDOFF_LEGACY_EXIT_NOTICE = (
    "这个旧版不能由新版本自动退出。\n\n"
    "请在旧版通知区域选择“完全退出”，退出后当前版本会自动打开。"
)
APPLICATION_HANDOFF_UNKNOWN_EXIT_NOTICE = (
    "无法确认旧版能否自动退出。\n\n"
    "请在旧版通知区域选择“完全退出”，退出后当前版本会自动打开。"
)
APPLICATION_HANDOFF_MANUAL_EXIT_NOTICE = (
    "请在旧版通知区域选择“完全退出”。\n\n"
    "退出后当前版本会自动打开。"
)
APPLICATION_HANDOFF_REJECTED_EXIT_NOTICE = (
    "旧版没有退出，当前版本未打开。\n\n"
    "请完全退出旧版后重试。"
)


def _print_help() -> None:
    print(
        f"{product_identity.DISPLAY_NAME} - 小米遥控器2 Pro Windows 客户端 "
        f"{__version__}"
    )
    print("Partially real-device verified - see this package's README.md and TESTING.md.")
    print()
    print("Usage:")
    print("  python -m ovb_rc003               open the settings window (default)")
    print("  python -m ovb_rc003 --settings    open the settings window")
    print("  python -m ovb_rc003 --background  start hidden in the notification area")
    print("  python -m ovb_rc003 --bridge      start hidden and run the bridge")
    print("  python -m ovb_rc003 --dry-run     import every module and exit 0 (CI smoke check)")
    print("  python -m ovb_rc003 --version     print the application version and exit")
    print("  python -m ovb_rc003 --help        show this message and exit 0")


def _print_version() -> None:
    """Write the version when a console exists; windowed builds still exit cleanly."""

    stream = getattr(sys, "stdout", None)
    if stream is not None:
        print(__version__, file=stream)


def _validate_desktop_arguments(args: list[str]) -> None:
    """Reject unhandled arguments instead of silently opening the application."""

    from . import bridge_launcher

    allowed = {
        "--settings",
        "--background",
        "--bridge",
        bridge_launcher.SETTINGS_LAUNCH_FLAG,
    }
    unknown = [argument for argument in args if argument not in allowed]
    if not unknown:
        return
    stream = getattr(sys, "stderr", None)
    if stream is not None:
        print(f"unsupported argument: {unknown[0]}", file=stream)
    raise SystemExit(INVALID_ARGUMENTS_EXIT_CODE)


def _dry_run() -> int:
    """Imports every first-party module this package ships, without
    constructing a Qt window, opening a BLE connection, starting Raw Input,
    or touching an audio device. Importing ``settings_ui``/``qt_settings_app``
    never requires PySide6-Essentials to be installed (XRBM-030): both defer
    any Qt import to inside a function body, only reached when the settings
    window is actually opened - see qt_settings_app.py's module docstring.
    """

    from . import (  # noqa: F401
        app,
        application_update,
        atvv_protocol,
        atvv_session,
        audio_output,
        audio_playback,
        ble_transport_winrt,
        bridge_launcher,
        bridge_tray_windows,
        config,
        connection_supervisor,
        device_catalog,
        device_profile,
        dev_session,
        element_navigation_control_windows,
        element_navigation_runtime,
        hid_elevation_windows,
        hid_helper_consumers,
        hid_identity,
        hotkey,
        identity,
        key_testing,
        key_mapping,
        logging_setup,
        product_identity,
        qt_settings_app,
        raw_input_windows,
        remote_layout,
        resources,
        settings_ui,
        shell_targets,
        single_instance,
        startup_windows,
        voice_controller,
        voice_key_physicalizer_windows,
        win32_input,
        win32_keys,
    )

    # Keep the explicit imports above visible to the frozen dependency scanner,
    # and exercise newly shipped modules even before another entry imports them.
    import importlib
    import pkgutil
    import ovb_rc003

    for module in pkgutil.iter_modules(ovb_rc003.__path__):
        if not module.name.startswith("__"):
            importlib.import_module(f"ovb_rc003.{module.name}")
    print("dry-run: all ovb_rc003 modules imported successfully")
    return 0


def _qt_runtime_check() -> int:
    """Load the frozen Qt dependency chain without constructing a window."""

    import importlib

    from . import qt_settings_app

    qt_modules = (
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickControls2",
        "PySide6.QtSvg",
        "PySide6.QtWidgets",
    )
    for module_name in qt_modules:
        importlib.import_module(module_name)

    main_qml = qt_settings_app._qml_directory() / "main.qml"
    if not main_qml.is_file():
        raise RuntimeError(f"frozen QML entry point is missing: {main_qml}")

    print("qt-runtime-check: Qt modules and main.qml are available")
    return 0


def _register_current_hid_helper_consumer() -> None:
    """Best-effort registration for a frozen installed or portable copy."""

    if getattr(sys, "frozen", False):
        return  # Published Windows-API inputs do not own the old helper task.
    from . import config, hid_helper_consumers

    try:
        hid_helper_consumers.register_current_consumer(
            config.config_root(),
            timeout_seconds=HID_CONSUMER_REGISTRATION_TIMEOUT_SECONDS,
        )
    except Exception as exc:  # noqa: BLE001 - startup must remain available
        print(
            "HID helper consumer registration failed: "
            f"error_type={type(exc).__name__}",
            file=sys.stderr,
        )


def _install_hid_helper() -> int:
    """Install or reuse the current user's pre-authorized HID helper."""

    from . import config, hid_elevation_windows, hid_helper_consumers, logging_setup

    root = config.config_root()
    state = hid_helper_consumers.install_for_current_consumer(
        root,
        hid_elevation_windows.request_install_elevation,
    )
    if state.available:
        return 0
    logging_setup.write_parent_hid_helper_event(
        "install_failed",
        available=False,
        detail=state.detail or "unknown",
        root=root,
    )
    if state.detail == "current_account_cannot_self_elevate":
        return HID_HELPER_ACCOUNT_UNSUPPORTED_EXIT_CODE
    print(
        "HID helper installation failed: "
        f"detail={state.detail or 'unknown'}",
        file=sys.stderr,
    )
    return HID_HELPER_MAINTENANCE_FAILED_EXIT_CODE


def _uninstall_hid_helper() -> int:
    """Remove the installed copy's ownership and preserve live portable users."""

    from . import config, hid_elevation_windows, hid_helper_consumers, logging_setup

    root = config.config_root()
    state = hid_helper_consumers.uninstall_current_distribution(
        root,
        hid_elevation_windows.request_uninstall_elevation,
    )
    if state.available:
        return 0
    logging_setup.write_parent_hid_helper_event(
        "uninstall_failed",
        available=False,
        detail=state.detail or "unknown",
        root=root,
    )
    if state.detail == "current_account_cannot_self_elevate":
        return HID_HELPER_ACCOUNT_UNSUPPORTED_EXIT_CODE
    print(
        "HID helper removal failed: "
        f"detail={state.detail or 'unknown'}",
        file=sys.stderr,
    )
    return HID_HELPER_MAINTENANCE_FAILED_EXIT_CODE


def _request_application_exit(
    *,
    timeout: float = APPLICATION_EXIT_REQUEST_TIMEOUT_SECONDS,
    poll_interval: float = APPLICATION_EXIT_REQUEST_POLL_SECONDS,
    monotonic=time.monotonic,
    sleep=time.sleep,
) -> int:
    """Request full cleanup from the resident process and wait for exit."""

    from . import config, single_instance

    root = config.config_root()
    request_guard = single_instance.ApplicationExitRequestGuard()
    request_guard_entered = False
    request_id: str | None = None
    session_scoped = False
    result = APPLICATION_EXIT_REQUEST_FAILED_EXIT_CODE
    coordination_ready = True
    try:
        try:
            request_guard.__enter__()
            request_guard_entered = True
        except single_instance.DuplicateInstanceError:
            # Another current-session sender already owns the one exit slot.
            # Do not overwrite its request; just observe the same shutdown.
            pass
        except Exception as exc:
            print(
                "application exit coordination failed: "
                f"error_type={type(exc).__name__}",
                file=sys.stderr,
            )
            coordination_ready = False

        running = False
        if coordination_ready:
            try:
                running = single_instance.application_instance_running()
            except Exception as exc:
                print(
                    "application exit status unavailable: "
                    f"error_type={type(exc).__name__}",
                    file=sys.stderr,
                )
                coordination_ready = False

        if coordination_ready and not running:
            result = 0
        elif coordination_ready:
            request_ready = True
            if request_guard_entered:
                try:
                    capability = (
                        single_instance.application_exit_request_capability()
                    )
                except Exception as exc:  # noqa: BLE001 - stable CLI result
                    print(
                        "application exit capability unavailable: "
                        f"error_type={type(exc).__name__}",
                        file=sys.stderr,
                    )
                    capability = (
                        single_instance.ApplicationExitRequestCapability.UNKNOWN
                    )
                session_scoped = (
                    capability
                    is single_instance.ApplicationExitRequestCapability.SESSION_SUPPORTED
                )
                if not session_scoped:
                    print(
                        "application exit request is unavailable for this running version",
                        file=sys.stderr,
                    )
                    request_ready = False
                else:
                    candidate_request_id = uuid.uuid4().hex
                    try:
                        single_instance.write_application_exit_request(
                            root,
                            request_id=candidate_request_id,
                            session_scoped=True,
                        )
                        request_id = candidate_request_id
                    except Exception as exc:  # noqa: BLE001 - stable CLI result
                        print(
                            "application exit request failed: "
                            f"error_type={type(exc).__name__}",
                            file=sys.stderr,
                        )
                        request_ready = False

            if request_ready:
                deadline = monotonic() + max(0.1, float(timeout))
                while True:
                    try:
                        running = single_instance.application_instance_running()
                    except Exception as exc:
                        print(
                            "application exit confirmation failed: "
                            f"error_type={type(exc).__name__}",
                            file=sys.stderr,
                        )
                        result = APPLICATION_EXIT_REQUEST_FAILED_EXIT_CODE
                        break
                    if not running:
                        result = 0
                        break
                    if request_id is not None:
                        try:
                            rejected = (
                                single_instance.application_exit_request_rejected(
                                    root,
                                    request_id,
                                    session_scoped=session_scoped,
                                )
                            )
                        except Exception as exc:  # noqa: BLE001 - stable CLI result
                            print(
                                "application exit response unavailable: "
                                f"error_type={type(exc).__name__}",
                                file=sys.stderr,
                            )
                            result = APPLICATION_EXIT_REQUEST_FAILED_EXIT_CODE
                            break
                        if rejected:
                            result = APPLICATION_EXIT_REQUEST_REJECTED_EXIT_CODE
                            break
                    if monotonic() >= deadline:
                        result = APPLICATION_EXIT_REQUEST_TIMEOUT_EXIT_CODE
                        break
                    sleep(max(0.01, float(poll_interval)))
    finally:
        cleanup_failed = False
        if request_id is not None:
            try:
                request_cleared = single_instance.clear_owned_application_exit_request(
                    root,
                    request_id,
                    session_scoped=session_scoped,
                )
            except Exception:  # noqa: BLE001 - preserve the stable CLI result
                request_cleared = False
            if not request_cleared:
                cleanup_failed = True
            try:
                response_cleared = single_instance.clear_owned_application_exit_response(
                    root,
                    request_id,
                    session_scoped=session_scoped,
                )
            except Exception:  # noqa: BLE001 - preserve the stable CLI result
                response_cleared = False
            if not response_cleared:
                cleanup_failed = True
        if request_guard_entered:
            try:
                request_guard.__exit__(None, None, None)
            except Exception as exc:
                cleanup_failed = True
                print(
                    "application exit coordination cleanup failed: "
                    f"error_type={type(exc).__name__}",
                    file=sys.stderr,
                )
        if cleanup_failed and result == 0:
            result = APPLICATION_EXIT_REQUEST_FAILED_EXIT_CODE
    return result


def _handoff_previous_application(
    *,
    timeout: float = APPLICATION_HANDOFF_TIMEOUT_SECONDS,
    poll_interval: float = APPLICATION_HANDOFF_POLL_SECONDS,
    monotonic=time.monotonic,
    sleep=time.sleep,
) -> bool:
    """Wait for a different executable copy to exit, without force-stopping it."""

    from . import config, single_instance

    try:
        handoff_guard = single_instance.ApplicationHandoffInstanceGuard()
        handoff_guard.__enter__()
    except single_instance.DuplicateInstanceError:
        single_instance.show_bridge_startup_blocked_notice(
            "正在切换无线麦版本，请稍候。\n\n"
            "如果一直没有完成，请从旧版通知区域选择“完全退出”。"
        )
        return False
    except Exception:
        single_instance.show_bridge_startup_blocked_notice(
            "无法安全建立版本切换。当前版本没有启动；请完全退出旧版后重试。"
        )
        return False

    try:
        try:
            running = single_instance.application_instance_running()
        except Exception:
            single_instance.show_bridge_startup_blocked_notice(
                "无法确认旧版是否仍在运行。当前版本没有启动；"
                "请完全退出旧版后重试。"
            )
            return False
        if not running:
            return True

        try:
            capability = single_instance.application_exit_request_capability()
        except Exception:
            capability = single_instance.ApplicationExitRequestCapability.UNKNOWN
        if capability is single_instance.ApplicationExitRequestCapability.UNKNOWN:
            capability_started_at = monotonic()
            capability_deadline = capability_started_at + min(
                APPLICATION_HANDOFF_CAPABILITY_WAIT_SECONDS,
                max(0.1, float(timeout)),
            )
            while capability is single_instance.ApplicationExitRequestCapability.UNKNOWN:
                try:
                    running = single_instance.application_instance_running()
                except Exception:
                    single_instance.show_bridge_startup_blocked_notice(
                        "无法确认旧版是否仍在运行。当前版本没有启动；"
                        "请完全退出旧版后重试。"
                    )
                    return False
                if not running:
                    return True
                if monotonic() >= capability_deadline:
                    break
                sleep(max(0.01, float(poll_interval)))
                try:
                    capability = (
                        single_instance.application_exit_request_capability()
                    )
                except Exception:
                    capability = (
                        single_instance.ApplicationExitRequestCapability.UNKNOWN
                    )

        request_capable = (
            capability
            is single_instance.ApplicationExitRequestCapability.SESSION_SUPPORTED
        )
        session_request_capable = request_capable
        if request_capable and not single_instance.confirm_application_handoff(
            __version__
        ):
            return False

        root = config.config_root()
        exit_request_guard = single_instance.ApplicationExitRequestGuard()
        exit_request_guard_entered = False
        if request_capable:
            try:
                exit_request_guard.__enter__()
                exit_request_guard_entered = True
            except single_instance.DuplicateInstanceError:
                single_instance.show_bridge_startup_blocked_notice(
                    "旧版正在退出，请稍后再打开当前版本。"
                )
                return False
            except Exception:
                single_instance.show_bridge_startup_blocked_notice(
                    "无法安全发送退出请求。当前版本没有启动；"
                    "请完全退出旧版后重试。"
                )
                return False
        request_id: str | None = None
        success = False
        failure_message = ""
        try:
            manual_exit_notice_pending = False
            if request_capable:
                candidate_request_id = uuid.uuid4().hex
                try:
                    single_instance.write_application_exit_request(
                        root,
                        request_id=candidate_request_id,
                        session_scoped=session_request_capable,
                    )
                    request_id = candidate_request_id
                    manual_exit_notice_pending = True
                except Exception:  # noqa: BLE001 - fall back to explicit manual exit
                    single_instance.show_bridge_startup_blocked_notice(
                        APPLICATION_HANDOFF_MANUAL_EXIT_NOTICE
                    )
            elif capability in {
                single_instance.ApplicationExitRequestCapability.SUPPORTED,
                single_instance.ApplicationExitRequestCapability.LEGACY_SUPPORTED,
                single_instance.ApplicationExitRequestCapability.UNSUPPORTED,
            }:
                single_instance.show_bridge_startup_blocked_notice(
                    APPLICATION_HANDOFF_LEGACY_EXIT_NOTICE
                )
            else:
                single_instance.show_bridge_startup_blocked_notice(
                    APPLICATION_HANDOFF_UNKNOWN_EXIT_NOTICE
                )

            started_at = monotonic()
            bounded_timeout = max(0.1, float(timeout))
            deadline = started_at + bounded_timeout
            manual_notice_deadline = started_at + min(
                APPLICATION_HANDOFF_REQUEST_GRACE_SECONDS,
                bounded_timeout,
            )
            while True:
                try:
                    running = single_instance.application_instance_running()
                except Exception:
                    failure_message = (
                        "无法确认旧版是否已经完全退出。当前版本没有启动；"
                        "请从旧版通知区域选择“完全退出”后，再双击当前版本。"
                    )
                    break
                if not running:
                    success = True
                    break
                now = monotonic()
                if request_id is not None:
                    try:
                        rejected = (
                            single_instance.application_exit_request_rejected(
                                root,
                                request_id,
                                session_scoped=session_request_capable,
                            )
                        )
                    except Exception:
                        failure_message = (
                            "无法确认旧版退出请求状态。当前版本没有启动；"
                            "请完全退出旧版后重试。"
                        )
                        break
                    if rejected:
                        failure_message = APPLICATION_HANDOFF_REJECTED_EXIT_NOTICE
                        break
                if now >= deadline:
                    failure_message = (
                        "旧版仍在运行，当前版本未启动。请完全退出旧版后，再打开当前版本。"
                    )
                    break
                if manual_exit_notice_pending and request_id is not None:
                    try:
                        acknowledged = (
                            single_instance.application_exit_request_acknowledged(
                                root,
                                request_id,
                                session_scoped=session_request_capable,
                            )
                        )
                        request_pending = True
                        if not acknowledged and session_request_capable:
                            request_pending = (
                                single_instance.owned_application_exit_request_pending(
                                    root,
                                    request_id,
                                    session_scoped=session_request_capable,
                                )
                            )
                    except Exception:
                        failure_message = (
                            "无法确认旧版是否收到退出请求。当前版本没有启动；"
                            "请完全退出旧版后重试。"
                        )
                        break
                    if acknowledged:
                        manual_exit_notice_pending = False
                    elif (
                        session_request_capable
                        and not request_pending
                    ):
                        manual_exit_notice_pending = False
                    elif now < manual_notice_deadline:
                        pass
                    else:
                        single_instance.show_bridge_startup_blocked_notice(
                            APPLICATION_HANDOFF_MANUAL_EXIT_NOTICE
                        )
                        manual_exit_notice_pending = False
                elif manual_exit_notice_pending:
                    single_instance.show_bridge_startup_blocked_notice(
                        APPLICATION_HANDOFF_MANUAL_EXIT_NOTICE
                    )
                    manual_exit_notice_pending = False
                sleep(max(0.01, float(poll_interval)))
        finally:
            if request_id is not None:
                try:
                    request_cleared = (
                        single_instance.clear_owned_application_exit_request(
                            root,
                            request_id,
                            session_scoped=session_request_capable,
                        )
                    )
                except Exception:  # noqa: BLE001 - keep the handoff bounded
                    request_cleared = False
                if not request_cleared:
                    if success:
                        failure_message = (
                            "旧版已经退出，但版本切换请求未能安全清理。当前版本没有启动；"
                            "请稍后重新双击当前版本。"
                        )
                    elif failure_message:
                        failure_message += " 同时，版本切换请求也未能安全清理。"
                    else:
                        failure_message = (
                            "版本切换请求未能安全清理。当前版本没有启动；"
                            "请稍后重新双击当前版本。"
                        )
                    success = False
                try:
                    response_cleared = (
                        single_instance.clear_owned_application_exit_response(
                            root,
                            request_id,
                            session_scoped=session_request_capable,
                        )
                    )
                except Exception:  # noqa: BLE001 - keep the handoff bounded
                    response_cleared = False
                if not response_cleared:
                    if success:
                        failure_message = (
                            "旧版已经退出，但版本切换回执未能安全清理。"
                            "当前版本没有启动，请重新双击。"
                        )
                    elif not failure_message:
                        failure_message = (
                            "版本切换回执未能安全清理。当前版本没有启动，请重试。"
                        )
                    success = False
            if exit_request_guard_entered:
                try:
                    exit_request_guard.__exit__(None, None, None)
                except Exception:
                    if success:
                        failure_message = (
                            "旧版已经退出，但退出协调没有完整清理。"
                            "当前版本没有启动，请重新双击。"
                        )
                    elif not failure_message:
                        failure_message = (
                            "退出协调没有完整清理。当前版本没有启动，请重试。"
                        )
                    success = False
        if failure_message:
            single_instance.show_bridge_startup_blocked_notice(failure_message)
        return success
    finally:
        handoff_guard.__exit__(None, None, None)


def main() -> None:
    args = dev_session.consume_marker(sys.argv[1:])
    if getattr(sys, "frozen", False) and any(flag in args for flag in (
        "--rc003-source-injector", "--rc003-hid-injector",
        "--install-hid-helper", "--doubao-handsfree-finish",
    )):
        raise SystemExit(INVALID_ARGUMENTS_EXIT_CODE)
    if args[:1] == ["--recover-xiaomi-input-device"]:
        from . import xiaomi_input_recovery_windows
        if len(args) != 2:
            raise SystemExit(2)
        raise SystemExit(xiaomi_input_recovery_windows.run_worker(args[1]))
    if any(flag in args for flag in ('--receiver-startup-report', '--receiver-report-worker')):
        from . import receiver_startup_report
        if not args or args[0] not in (receiver_startup_report.FLAG, receiver_startup_report.CHILD_FLAG):
            raise SystemExit(2)
        if args[0] == receiver_startup_report.CHILD_FLAG:
            if len(args) != 2:
                raise SystemExit(2)
            raise SystemExit(receiver_startup_report.worker(args[1]))
        raise SystemExit(receiver_startup_report.main(args[1:]))
    if "--probe-rc003-candidate" in args:
        import os
        from . import ble_candidate_probe_process
        if args[0] != ble_candidate_probe_process.FLAG:
            raise SystemExit(2)
        # The query has already closed its GATT handles. Avoid interpreter
        # teardown waiting on the daemon watcher reading the parent pipe.
        os._exit(ble_candidate_probe_process.child_main(args[1:]))
    if "--capture-hotkey-worker" in args:
        from . import hotkey_capture_process
        if args[0] != hotkey_capture_process.FLAG:
            raise SystemExit(2)
        raise SystemExit(hotkey_capture_process.child_main(args[1:]))
    if "--doubao-handsfree-finish" in args:
        from . import chromecast_doubao_handsfree
        if args[0] != chromecast_doubao_handsfree.FLAG:
            raise SystemExit(2)
        raise SystemExit(chromecast_doubao_handsfree.child_main(args[1:]))
    if "--sogou-normal-submit" in args:
        from . import sogou_submit_windows
        if args[0] != sogou_submit_windows.FLAG:
            raise SystemExit(2)
        raise SystemExit(sogou_submit_windows.child_main(args[1:]))
    if "--app-voice-control" in args:
        from . import app_voice_controls
        if args[0] != app_voice_controls.FLAG:
            raise SystemExit(2)
        raise SystemExit(app_voice_controls.child_main(args[1:]))
    if "--rc003-source-injector" in args:
        from . import hid_source_injector
        if args[0] != hid_source_injector.FLAG:
            raise SystemExit(2)
        raise SystemExit(hid_source_injector.main(args[1:]))
    if "--chromecast-worker" in args:
        if args[0] != "--chromecast-worker":
            raise SystemExit(2)
        from . import chromecast_worker
        raise SystemExit(chromecast_worker.main(args[1:]))
    if dev_session.is_isolated() and any(flag in args for flag in (
        "--request-exit", "--install-hid-helper", "--uninstall-hid-helper",
        "--element-navigation", "--background", "--bridge",
    )):
        print("隔离测试不使用旧版控制、后台启动或组件安装入口。", file=sys.stderr)
        raise SystemExit(INVALID_ARGUMENTS_EXIT_CODE)
    if "--observe-shortcut" in args:
        from . import shortcut_observation_windows
        if not args or args[0] != shortcut_observation_windows.FLAG:
            raise SystemExit(2)
        raise SystemExit(shortcut_observation_windows.main(args[1:]))
    if "--list-remote-devices" in args:
        import remote_scan_bootstrap
        remote_scan_bootstrap.mark("scan_import")
        from . import remote_selection
        if not args or args[0] != remote_selection.SCAN_FLAG:
            raise SystemExit(2)
        raise SystemExit(remote_selection.scan_main(args[1:]))
    if "--help" in args or "-h" in args:
        _print_help()
        return
    if "--version" in args:
        _print_version()
        return
    if "--dry-run" in args:
        raise SystemExit(_dry_run())
    if "--qt-runtime-check" in args:
        raise SystemExit(_qt_runtime_check())
    if "--request-exit" in args:
        raise SystemExit(_request_application_exit())
    if "--install-hid-helper" in args:
        raise SystemExit(_install_hid_helper())
    if "--uninstall-hid-helper" in args:
        raise SystemExit(_uninstall_hid_helper())
    if "--diagnose-ble-candidates" in args:
        # XRBM-035 RETRY 1: hidden, undocumented child-process entry point -
        # see this module's own docstring. Always raises SystemExit from
        # this branch (never `return`s, never falls through below), which
        # is itself part of the fail-closed contract: whatever
        # run_ble_diagnostics_subprocess_entrypoint() decides, this process
        # can never end up starting the desktop application by accident. A missing
        # result-path argument (index out of range) is passed through as
        # None - that function's own contract is to fail closed on that,
        # not this dispatch site's job to second-guess.
        from . import windows_diagnostics

        flag_index = args.index("--diagnose-ble-candidates")
        result_path = args[flag_index + 1] if flag_index + 1 < len(args) else None
        raise SystemExit(
            windows_diagnostics.run_ble_diagnostics_subprocess_entrypoint(result_path)
        )
    if "--diagnose-vb-cable-loopback" in args:
        from . import windows_diagnostics

        flag_index = args.index("--diagnose-vb-cable-loopback")
        request_path = args[flag_index + 1] if flag_index + 1 < len(args) else None
        result_path = args[flag_index + 2] if flag_index + 2 < len(args) else None
        raise SystemExit(
            windows_diagnostics.run_vb_cable_loopback_subprocess_entrypoint(
                request_path, result_path
            )
        )
    if "--preflight-output-endpoint" in args:
        from . import windows_diagnostics

        flag_index = args.index("--preflight-output-endpoint")
        request_path = args[flag_index + 1] if flag_index + 1 < len(args) else None
        result_path = args[flag_index + 2] if flag_index + 2 < len(args) else None
        raise SystemExit(
            windows_diagnostics.run_output_endpoint_preflight_subprocess_entrypoint(
                request_path, result_path
            )
        )
    if "--rc003-hid-injector" in args:
        # Hidden entry point used only by the verified Frida Gadget tap. It
        # must never fall through to bridge startup.
        from . import frida_compat

        flag_index = args.index("--rc003-hid-injector")
        raise SystemExit(frida_compat.injector_main(args[flag_index + 1 :]))
    if "--element-navigation" in args:
        from . import element_navigation_runtime

        flag_index = args.index("--element-navigation")
        try:
            exit_code = element_navigation_runtime.run_element_navigation(
                args[flag_index + 1 :]
            )
        except Exception as exc:
            print(
                "element navigation runtime failed: "
                f"error_type={type(exc).__name__}",
                file=sys.stderr,
            )
            exit_code = ELEMENT_NAVIGATION_RUNTIME_FAILED_EXIT_CODE
        raise SystemExit(exit_code)

    _validate_desktop_arguments(args)
    if "--settings" in args:
        _run_settings()
        return
    if "--background" in args:
        _run_settings(start_hidden=True, activate_duplicate=False)
        return
    if "--bridge" in args:
        # Compatibility for old shortcuts: bridge mode is now the same
        # desktop application, started hidden with its in-process bridge on.
        _run_settings(
            start_hidden=True,
            start_bridge=True,
            activate_duplicate=False,
        )
        return

    # Default (no arguments) and explicit --settings both open the settings
    # window. A user who double-clicks the packaged exe must see a window,
    # never a headless bridge process with no UI.
    _run_settings()


def _migrate_legacy_bridge_before_desktop_start() -> bool:
    """Stop a residual standalone bridge before the desktop window exists."""

    from . import (
        bridge_control_windows,
        bridge_launcher,
        bridge_runtime_status,
        config,
        single_instance,
    )

    def clear_stale_status_or_block() -> None:
        try:
            # The bridge mutex proves there is no live writer while the stale
            # status is claimed and removed. A bridge that restarts during the
            # handoff wins the mutex and blocks this copy instead.
            with single_instance.BridgeInstanceGuard():
                config_root = config.config_root()
                bridge_runtime_status.clear_status(config_root)
                if bridge_runtime_status.read_status(config_root) is not None:
                    raise OSError("bridge runtime status remained after cleanup")
        except single_instance.DuplicateInstanceError:
            single_instance.show_bridge_startup_blocked_notice(
                "旧版遥控器服务又启动了，当前版本没有打开。\n\n"
                "请完全退出旧版后重试。"
            )
            raise SystemExit(LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE)
        except (
            OSError,
            single_instance.SingleInstanceUnavailableError,
            single_instance.MutexCleanupError,
        ):
            single_instance.show_bridge_startup_blocked_notice(
                "无法清理上次的遥控器服务状态，当前版本没有打开。\n\n"
                "请完全退出旧版后重试。"
            )
            raise SystemExit(LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE)

    try:
        if bridge_launcher.in_process_bridge_running():
            return False
        legacy_running = single_instance.bridge_instance_running()
    except (
        single_instance.SingleInstanceUnavailableError,
        single_instance.MutexCleanupError,
    ):
        single_instance.show_bridge_startup_blocked_notice(
            "无法确认旧版遥控器服务是否仍在运行。\n\n"
            "请完全退出旧版后，再打开当前版本。"
        )
        raise SystemExit(LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE)

    if not legacy_running:
        clear_stale_status_or_block()
        return False

    try:
        result = bridge_control_windows.request_bridge_exit(reason="legacy_replacement")
    except Exception:  # noqa: BLE001 - startup must fail closed
        result = bridge_control_windows.BridgeExitResult(False, False)
    if result.stopped:
        clear_stale_status_or_block()
        return True

    if result.cleanup_failed:
        single_instance.show_bridge_startup_blocked_notice(
            "旧版退出后的状态没有清理完成，当前版本没有打开。\n\n"
            "请完全退出旧版后重试。"
        )
        raise SystemExit(LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE)

    single_instance.show_bridge_startup_blocked_notice(
        "旧版遥控器服务仍在运行，当前版本没有打开。\n\n"
        "请从旧版通知区域选择“完全退出”；看不到图标时，"
        "请在任务管理器结束旧版无线麦后重试。"
    )
    raise SystemExit(LEGACY_BRIDGE_STARTUP_BLOCKED_EXIT_CODE)


def _settings_failure_details(error):
    """Keep only known component names and fixed reasons, never exception text."""
    import errno

    fields = {}
    reason = "unexpected_error"
    for _ in range(3):
        if error is None:
            break
        if isinstance(error, OSError) and isinstance(error.filename, str):
            from . import config

            leaf = os.path.basename(error.filename)
            if leaf in (config.CONFIG_FILENAME, config.KEY_BINDINGS_FILENAME, "main.qml", "VERSION"):
                fields["component"] = leaf
        if isinstance(error, OSError) and (
            error.errno == errno.ENOSPC or getattr(error, "winerror", None) in (39, 112)
        ):
            reason = "disk_full"
        elif isinstance(error, OSError) and getattr(error, "winerror", None) in (32, 33):
            reason = "file_in_use"
        elif isinstance(error, PermissionError):
            reason = "access_denied"
        elif isinstance(error, TimeoutError):
            reason = "timeout"
        elif isinstance(error, ImportError):
            reason = "module_load"
            name = error.name
            if isinstance(name, str) and (
                name in ("PySide6", "shiboken6") or name.startswith(("PySide6.", "ovb_rc003."))
            ):
                fields["component"] = name
        elif isinstance(error, FileNotFoundError):
            reason = "file_missing"
        elif getattr(error, "qml_location", None):
            reason = "qml_load"
            fields["component"], fields["qml_line"], fields["qml_column"] = error.qml_location
        elif type(error).__name__ in ("CancelledError", "OperationCancelledError"):
            reason = "cancelled"
        error = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
    return reason, fields


def _settings_failure_notice(error, stage, *, single_file):
    reason = "unexpected_error"
    saved = False
    try:
        reason, details = _settings_failure_details(error)
        from . import diagnostic_trace, logging_setup

        directory = logging_setup.log_dir()
        logging_setup.log_diagnostic(
            logging_setup.get_logger(), "settings_startup_failed", failure=True,
            error=error, version=__version__, stage=stage, reason=reason,
            single_file=single_file, **details,
        )
        # This process exits after the dialog. Drain both independent writers
        # even when app.log is locked and only the incident report can be saved.
        try:
            logged = logging_setup.flush_application_logs(directory)
        finally:
            reported = diagnostic_trace.flush_fault_report(directory)
        saved = logged and reported
    except Exception:
        pass  # An unavailable log directory must not suppress the dialog.

    if not saved and sys.stderr is not None:
        try:
            print(f"settings startup failed: stage={stage} reason={reason} error_type={type(error).__name__}",
                  file=sys.stderr)
        except Exception:
            pass

    if reason == "disk_full":
        action = "磁盘空间不足，请腾出一些空间后重试。"
    elif reason == "access_denied":
        action = "Windows 拒绝了访问。请检查文件夹权限或安全软件的拦截记录。"
    elif reason == "file_in_use":
        action = "文件正被占用。请关闭占用文件的程序，再打开无线麦。"
    elif reason in ("timeout", "cancelled"):
        action = "请稍等片刻，再打开一次无线麦。"
    elif stage in ("runtime_guard", "application_guard", "handoff", "legacy_bridge", "shutdown"):
        action = "请先从右下角托盘完全退出无线麦，再重新打开。"
    elif single_file:
        action = "请重新下载无线麦的 EXE 文件，再双击打开。"
    else:
        action = "请把压缩包完整解压到新文件夹，再双击里面的无线麦。"
    message = f"{product_identity.DISPLAY_NAME}打不开设置窗口。\n\n{action}"
    if not saved:
        message += "\n\n日志可能没保存完整，请把这个提示截图发给作者。"
    return message


def _run_settings(
    *,
    start_hidden: bool = False,
    start_bridge: bool = False,
    activate_duplicate: bool = True,
) -> None:
    from . import hid_elevation_windows, single_instance

    if dev_session.is_isolated():
        _run_isolated_settings()
        return
    if getattr(sys, "frozen", False) and sys.platform == "win32":
        try:
            elevated = hid_elevation_windows.query_process_elevated()
        except Exception:  # noqa: BLE001 - the desktop startup must fail closed
            single_instance.show_bridge_startup_blocked_notice(
                "无法确认无线麦当前的权限状态。\n\n"
                "请关闭程序后重新打开。"
            )
            raise SystemExit(DESKTOP_PERMISSION_UNAVAILABLE_EXIT_CODE)
        try:
            maintenance_active = single_instance.installer_maintenance_running()
        except (
            single_instance.SingleInstanceUnavailableError,
            single_instance.MutexCleanupError,
        ):
            single_instance.show_bridge_startup_blocked_notice(
                "无法确认安装状态。请等待安装或卸载结束后重试。"
            )
            raise SystemExit(INSTALLER_MAINTENANCE_ACTIVE_EXIT_CODE)
        if maintenance_active:
            if not start_hidden:
                single_instance.show_bridge_startup_blocked_notice(
                    "无线麦正在安装或卸载。完成后再打开。"
                )
            raise SystemExit(INSTALLER_MAINTENANCE_ACTIVE_EXIT_CODE)
        if not elevated:
            # Only the regular desktop modes are relaunched. Build diagnostics
            # and maintenance commands have already returned from main().
            arguments = (
                "--bridge" if start_bridge else ("--background" if start_hidden else "--settings")
            )
            try:
                os.startfile(sys.executable, "runas", arguments)
            except OSError:
                if not start_hidden:
                    single_instance.show_bridge_startup_blocked_notice(
                        "无线麦需要 Windows 管理员授权。请重新打开并在 Windows 提示中选择“是”。"
                    )
                raise SystemExit(DESKTOP_PERMISSION_UNAVAILABLE_EXIT_CODE) from None
            return

    # The single-file launcher consumes this variable during initialization.
    # Remember only its presence for the recovery hint.
    single_file = bool(getattr(sys, "frozen", False) and os.environ.get("RC003_SINGLE_SESSION"))
    stage = "runtime_guard"

    def run_owned_application() -> None:
        nonlocal stage
        stage = "application_guard"
        with single_instance.ApplicationInstanceGuard():
            stage = "settings_import"
            from . import settings_ui

            stage = "legacy_bridge"
            migrate_legacy_bridge = (
                _migrate_legacy_bridge_before_desktop_start()
            )
            _register_current_hid_helper_consumer()
            effective_start_bridge = start_bridge or migrate_legacy_bridge
            stage = "settings_window"
            if start_hidden:
                settings_ui.main(
                    start_hidden=True,
                    start_bridge=effective_start_bridge,
                )
            else:
                settings_ui.main(start_bridge=effective_start_bridge)
            stage = "shutdown"

    def handle_current_runtime_duplicate() -> None:
        if start_bridge:
            from . import config

            try:
                single_instance.write_bridge_start_request(
                    config.config_root(),
                    session_scoped=True,
                )
            except (
                OSError,
                single_instance.SingleInstanceUnavailableError,
            ):
                single_instance.show_bridge_startup_blocked_notice(
                    "现有程序正在运行，但无法向它发送启动遥控器服务的请求。"
                    "请打开现有窗口后手动启动服务。"
                )
            return
        if activate_duplicate:
            if single_instance.activate_current_runtime_settings_window():
                return
            activated = single_instance.activate_existing_settings_window()
            if not activated:
                single_instance.show_bridge_startup_blocked_notice(
                    f"{product_identity.DISPLAY_NAME}已经在启动或运行。\n\n"
                    "请从通知区域打开现有程序。"
                )
    try:
        with single_instance.ApplicationRuntimeInstanceGuard():
            try:
                run_owned_application()
            except single_instance.DuplicateInstanceError:
                stage = "handoff"
                if start_bridge or not activate_duplicate:
                    handle_current_runtime_duplicate()
                    return
                if not _handoff_previous_application():
                    return
                try:
                    run_owned_application()
                except single_instance.DuplicateInstanceError:
                    single_instance.activate_existing_settings_window()
                    single_instance.show_bridge_startup_blocked_notice(
                        "旧版退出后，另一个无线麦副本先取得了运行权。"
                        "当前副本没有继续启动，请使用已经打开的窗口。"
                    )
    except single_instance.DuplicateInstanceError:
        handle_current_runtime_duplicate()
        return
    except Exception as exc:
        single_instance.show_bridge_startup_blocked_notice(
            _settings_failure_notice(exc, stage, single_file=single_file)
        )
        raise SystemExit(SETTINGS_STARTUP_FAILED_EXIT_CODE)


def _run_isolated_settings() -> None:
    """Share the hardware ownership guard, but never hand off another copy."""
    from . import settings_ui, single_instance

    dev_session.isolated_root()
    try:
        with single_instance.ApplicationInstanceGuard():
            if single_instance.bridge_instance_running():
                raise single_instance.DuplicateInstanceError("legacy bridge")
            # No consumer registration, legacy bridge migration or exit request.
            settings_ui.main(start_bridge=False)
    except single_instance.DuplicateInstanceError:
        single_instance.show_bridge_startup_blocked_notice(
            "隔离测试没有启动。请先从通知区域完全退出正在运行的无线麦，再打开测试版。"
        )
        raise SystemExit(single_instance.DUPLICATE_INSTANCE_EXIT_CODE)
    except Exception as exc:
        print(f"isolated startup failed: error_type={type(exc).__name__}", file=sys.stderr)
        single_instance.show_bridge_startup_blocked_notice("无法确认独立测试的运行条件，本次没有启动。")
        raise SystemExit(SETTINGS_STARTUP_FAILED_EXIT_CODE)


if __name__ == "__main__":
    main()
