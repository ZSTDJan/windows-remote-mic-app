import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

Item {
    id: root
    property var tokens
    required property bool settingsWindowVisible
    readonly property bool devicePageActive: visible && settingsWindowVisible
    property var backTabTarget: null
    property var tabTarget: null
    readonly property var firstFocusItem: openBluetoothSettingsButton
    readonly property var lastFocusItem: closeBehaviorSwitch
    readonly property int deviceStateColumnWidth: tokens.statePillWidth
    readonly property int deviceRowHeight: SettingsController.standaloneDistribution ? 40 : 43
    readonly property int deviceActionColumnWidth: tokens.buttonWidth4Chars
    readonly property bool showIncompleteButtonData: SettingsController.bridgeConnected
        && SettingsController.deviceButtonReceiptState === ""
        && buttonReceiverStateCode() === "input_incomplete"
    signal openButtonsRequested()
    signal openVoiceRequested()
    signal enableHidHelperRequested()
    signal removeHidHelperRequested()

    function checkResult(checkId, checks) {
        const rows = checks || DiagnosticsController.checkResults
        for (var i = 0; i < rows.length; i++) {
            if (String(rows[i].checkId) === checkId)
                return rows[i]
        }
        return null
    }

    function currentDeviceStateCode() {
        if (!SettingsController.activeRemoteKey)
            return "unselected"
        if (!SettingsController.activeRemoteReady)
            return "pending"
        if (!SettingsController.isRc003Device) {
            if (SettingsController.bridgeConnected)
                return "connected"
            if (SettingsController.activeRemotePairingState === "paired"
                    && SettingsController.rawInputState === "chromecast_waiting_wake")
                return "paired_offline"
            return SettingsController.activeRemotePairingState
        }
        if (DiagnosticsController.isRefreshing)
            return "checking"
        const row = checkResult("ble_candidate")
        if (!row)
            return "unchecked"
        const resultCode = String(row.resultCode || "")
        if (resultCode === "selected_missing")
            return "selected_missing"
        if (resultCode === "ambiguous")
            return "conflict"
        if (resultCode === "no_candidate")
            return "unpaired"
        if (row.status === "pass")
            return "paired"
        if (row.status === "manual")
            return "waiting"
        return "error"
    }

    function currentDeviceStateText() {
        if (!SettingsController.activeRemoteKey)
            return qsTr("请选择设备")
        const bluetooth = SettingsController.activeRemoteBluetoothState
        if (bluetooth === "connected")
            return qsTr("蓝牙已连接")
        if (bluetooth === "paired_offline")
            return qsTr("已配对未连接")
        if (bluetooth === "conflict")
            return qsTr("请重新选择")
        return ""
    }

    function currentDeviceStateColor() {
        return SettingsController.activeRemoteBluetoothState === "connected"
            ? tokens.successColor : tokens.textSecondary
    }

    function openRemoteSelection() {
        if (!SettingsController.configurationReadOnly && !SettingsController.remoteSelectionBusy
                && !remoteDeviceDialog.visible)
            remoteDeviceDialog.open()
    }

    function virtualAudioStateText() {
        const checks = DiagnosticsController.lastDeviceAudioChecks
        const endpoints = checkResult("vb_cable_endpoints", checks)
        const output = checkResult("output_endpoint", checks)
        const failed = !!DiagnosticsController.diagnosticsErrorMessage
        if (endpoints && endpoints.status === "pass" && output && output.status === "pass")
            return failed ? qsTr("上次已识别") : qsTr("虚拟声卡已识别")
        if (output && output.resultCode === "endpoint_timeout")
            return failed ? qsTr("上次检查超时") : qsTr("检查超时")
        if (endpoints && endpoints.resultCode === "not_installed")
            return failed ? qsTr("上次未安装") : qsTr("未安装虚拟声卡")
        if (endpoints && (endpoints.resultCode === "installed_endpoints_missing"
                || (endpoints.resultCode === "missing_endpoints" && output && output.status === "pass")
                || (endpoints.status === "pass" && output && output.resultCode === "known_endpoint_error")))
            return failed ? qsTr("上次需检查") : qsTr("请检查虚拟声卡设置")
        return failed ? qsTr("检查失败") : ""
    }

    function valueIn(value, choices) {
        return choices.indexOf(String(value)) >= 0
    }

    function rawInputReady() {
        return SettingsController.rawInputState === "ready"
    }

    function hidTapReady() {
        return valueIn(SettingsController.hidTapState, [
            "attached_waiting_for_hid_io", "ready"
        ])
    }

    function rawInputWaitsForRemote() {
        return valueIn(SettingsController.rawInputState, [
            "no_device", "device_removed"
        ])
    }

    function hidTapWaitsForRemote() {
        return valueIn(SettingsController.hidTapState, [
            "waiting_for_rc003_host", "waiting_for_gadget_connection"
        ])
    }

    function buttonReceiverWaitsForRemote() {
        return hidTapWaitsForRemote()
            && (rawInputWaitsForRemote() || rawInputReady())
    }

    function rawInputChecking() {
        return valueIn(SettingsController.rawInputState, [
            "unknown", "starting", "recovering"
        ])
    }

    function hidTapChecking() {
        return valueIn(SettingsController.hidTapState, [
            "unknown", "verified_not_started", "starting", "injecting", "recovering"
        ])
    }

    function voiceKeyChecking() {
        return valueIn(SettingsController.voiceKeyPhysicalizerState, [
            "unknown", "starting", "recovering"
        ])
    }

    function voiceKeyFailed() {
        return valueIn(SettingsController.voiceKeyPhysicalizerState, [
            "failed", "stopped"
        ])
    }

    function buttonReceiverStateCode() {
        if (!SettingsController.activeRemoteKey)
            return "unselected"
        if (!SettingsController.activeRemoteReady)
            return "pending"
        if (!SettingsController.isRc003Device) {
            if (SettingsController.remoteSelectionBusy)
                return "checking"
            if (SettingsController.chromecastSetupError)
                return "setup_failed"
            if (valueIn(SettingsController.rawInputState, [
                    "chromecast_sensitive_logging_disabled", "chromecast_sensitive_logging_enable_failed"]))
                return "setup_failed"
            if (SettingsController.rawInputState === "chromecast_input_payload_unavailable")
                return "input_incomplete"
            if (SettingsController.rawInputState === "chromecast_invalid_acl_length")
                return "input_invalid"
            if (SettingsController.rawInputState === "chromecast_permission_cancelled")
                return "authorization_cancelled"
            if (!SettingsController.bridgeRunning)
                return "service_stopped"
            if (SettingsController.rawInputState === "chromecast_waiting_wake")
                return "waiting_remote"
            if (SettingsController.rawInputState === "chromecast_input_interface_unavailable")
                return "input_device_missing"
            return SettingsController.buttonReceiverUsable
                ? "ready" : (valueIn(SettingsController.rawInputState, ["starting", "chromecast_recovering"])
                    ? "checking" : "error")
        }
        if (SettingsController.hidHelperRepairBusy)
            return "checking"
        if (SettingsController.hidHelperCleanupPending && SettingsController.hidHelperIssueVisible)
            return SettingsController.hidHelperAccountUnsupported ? "account" : "cleanup"
        if (SettingsController.bridgeRunning) {
            if (SettingsController.hidTapState === "authorization_cancelled")
                return "source_authorization_cancelled"
            if (SettingsController.hidTapState === "authorization_failed")
                return "source_authorization_failed"
            if (SettingsController.hidTapState === "unavailable_gadget_not_verified")
                return "component_unavailable"
            if (SettingsController.hidTapState === "selected_device_shared_host")
                return "shared_host"
            if (SettingsController.hidTapState === "restart_required")
                return "restart_computer"
            if (SettingsController.bridgeLaunchBusy
                    || SettingsController.bridgeReconnectBusy)
                return "checking"
            if (SettingsController.rawInputState === "ambiguous")
                return "conflict"
            const rawReady = rawInputReady()
            const tapReady = hidTapReady()
            const deviceCode = currentDeviceStateCode()
            if (SettingsController.hidTapState === "system_keys" && rawInputWaitsForRemote())
                return "waiting_remote"
            if (SettingsController.hidTapState === "system_keys" && rawReady)
                return "system_keys"
            if (SettingsController.buttonReceiverUsable)
                return "ready"
            if (rawReady && tapReady) {
                if (voiceKeyFailed())
                    return "voice_error"
                if (voiceKeyChecking())
                    return "checking"
                return "checking"
            }
            if (buttonReceiverWaitsForRemote()) {
                if (deviceCode === "unpaired")
                    return "unpaired"
                if (deviceCode === "conflict")
                    return "conflict"
                return "waiting_remote"
            }
            if (rawReady)
                return hidTapChecking() || hidTapWaitsForRemote()
                    ? "checking" : "original_only"
            if (tapReady)
                return rawInputWaitsForRemote() ? "recovering"
                    : rawInputChecking() ? "checking" : "custom_only"
            if (rawInputChecking() || hidTapChecking())
                return "checking"
            return "error"
        }
        if (DiagnosticsController.isRefreshing)
            return "checking"
        const osRow = checkResult("os_version")
        if (osRow && (osRow.status === "fail" || osRow.status === "unsupported"))
            return "system_error"
        const rawRow = checkResult("raw_input")
        if (!rawRow)
            return "unchecked"
        const rawCode = String(rawRow.resultCode || "")
        if (rawCode === "ambiguous")
            return "conflict"
        if (rawCode === "no_device") {
            const deviceCode = currentDeviceStateCode()
            if (deviceCode === "unpaired")
                return "unpaired"
            if (deviceCode === "conflict")
                return "conflict"
            return "waiting_remote"
        }
        if (rawRow.status === "pass")
            return "service_stopped"
        return "error"
    }

    function buttonRecoveryAvailable() {
        return SettingsController.deviceButtonRetryAvailable
            || (SettingsController.bridgeConnected && valueIn(buttonReceiverStateCode(),
                ["input_invalid", "input_device_missing", "original_only", "custom_only"]))
    }

    function buttonReceiverStateText() {
        const code = buttonReceiverStateCode()
        switch (code) {
        case "source_authorization_cancelled": return qsTr("授权已取消")
        case "source_authorization_failed": return qsTr("授权未完成")
        case "component_unavailable": return qsTr("按键组件不完整")
        case "cleanup": return qsTr("请完成清理")
        case "disabled": return qsTr("点击“启用改键”")
        case "account": return qsTr("请更换账号")
        case "permission": return qsTr("点击“修复权限”")
        case "version": return qsTr("请安装兼容版")
        case "restart_computer": return qsTr("请重启电脑一次")
        case "shared_host": return qsTr("按键来源无法确认")
        case "system_keys": return qsTr("系统基础按键")
        case "input_invalid": return qsTr("蓝牙数据异常")
        }
        if (!SettingsController.bridgeConnected)
            return ""
        if (SettingsController.deviceButtonReceiptState === "received")
            return qsTr("已收到按键")
        if (showIncompleteButtonData)
            return qsTr("按键数据不完整")
        return ""
    }

    function remoteConnectionFailed() {
        return SettingsController.deviceRemoteConnectionFailed
            || SettingsController.bridgeConnectionState === "retry_wait"
            || (SettingsController.bridgeConnectionState === "waiting_for_device"
                && valueIn(SettingsController.rawInputState, ["chromecast_source_timeout",
                    "chromecast_peer_identity_failed", "chromecast_capture_lost",
                    "chromecast_input_interface_unavailable"]))
    }

    function chromecastLinkState() {
        return SettingsController.activeRemoteProfile === "chromecast-remote"
            && !SettingsController.bridgeLaunchBusy && !SettingsController.bridgeReconnectBusy
            && SettingsController.bridgeConnectionState === "waiting_for_device"
            ? SettingsController.rawInputState : ""
    }

    function bridgeStateText() {
        if (!SettingsController.activeRemoteKey)
            return ""
        if (SettingsController.bridgeLaunchBusy || SettingsController.bridgeReconnectBusy
                || SettingsController.bridgeConnectionState === "connecting")
            return qsTr("正在连接")
        if (SettingsController.bridgeConnected)
            return qsTr("遥控器已连接")
        switch (chromecastLinkState()) {
        case "chromecast_waiting_wake": return qsTr("等待唤醒")
        case "chromecast_classic_link_unconfirmed": return qsTr("连接未确认")
        case "chromecast_classic_device_info_unavailable": return qsTr("读不到设备信息")
        case "chromecast_classic_link_query_timeout": return qsTr("蓝牙查询超时")
        }
        if (remoteConnectionFailed())
            return qsTr("连接失败")
        if (!SettingsController.bridgeRunning
                || valueIn(SettingsController.bridgeConnectionState, ["waiting_for_device", "retry_wait"]))
            return qsTr("未连接")
        return ""
    }

    function bridgeReconnectActionAvailable() {
        if (!SettingsController.isRc003Device || SettingsController.xiaomiButtonDriverBusy
                || !SettingsController.bridgeReconnectAvailable)
            return false
        const code = currentDeviceStateCode()
        if (code === "unpaired" || code === "conflict" || code === "error")
            return false
        const connectionCode = String(SettingsController.bridgeConnectionState)
        if (connectionCode === "retry_wait")
            return true
        if (connectionCode !== "waiting_for_device")
            return false
        return SettingsController.buttonReceiverUsable
    }

    function connectedRecoveryRequired() {
        return SettingsController.outputEndpointRestartRequired
            || (!SettingsController.isRc003Device
                && SettingsController.voiceRuntimeState === "host_stop_failed")
    }

    function bridgeNeedsRestartAction() {
        if (sourceAuthorizationRetryAvailable())
            return false
        if (valueIn(buttonReceiverStateCode(), ["setup_failed", "authorization_cancelled"]))
            return false
        if (!SettingsController.bridgeRunning)
            return false
        if (connectedRecoveryRequired())
            return true
        if (SettingsController.activeRemoteProfile === "chromecast-remote"
                && SettingsController.bridgeConnectionState === "waiting_for_device"
                && SettingsController.activeRemoteBluetoothState === "connected")
            return true
        if (SettingsController.hidTapState === "restart_required")
            return false
        if (SettingsController.isRc003Device
                && SettingsController.hidTapState === "unavailable_gadget_not_verified")
            return false
        if (SettingsController.bridgeRestartRecommended)
            return true
        const code = buttonReceiverStateCode()
        return code === "custom_only" || code === "original_only"
            || code === "voice_error" || code === "error" || code === "input_invalid"
            || code === "input_device_missing"
    }

    function bridgeActionVisible() {
        if (sourceAuthorizationRetryAvailable())
            return true
        if (!SettingsController.bridgeRunning)
            return true
        if (valueIn(buttonReceiverStateCode(), ["setup_failed", "authorization_cancelled"]))
            return true
        if (SettingsController.bridgeLaunchBusy
                || SettingsController.bridgeReconnectBusy)
            return true
        if (SettingsController.bridgeConnected)
            return connectedRecoveryRequired()
        if (bridgeNeedsRestartAction() || remoteConnectionFailed())
            return true
        return bridgeReconnectActionAvailable()
    }

    function bridgeActionText() {
        if (sourceAuthorizationRetryAvailable() || buttonReceiverStateCode() === "authorization_cancelled")
            return qsTr("重新授权")
        if (SettingsController.bridgeLaunchBusy || SettingsController.bridgeReconnectBusy)
            return qsTr("连接中…")
        return SettingsController.bridgeRunning || remoteConnectionFailed()
            ? qsTr("重新连接") : qsTr("连接遥控")
    }

    function bridgeStateColor() {
        if (SettingsController.bridgeConnected)
            return tokens.successColor
        if (remoteConnectionFailed() || valueIn(chromecastLinkState(), [
            "chromecast_classic_link_unconfirmed", "chromecast_classic_device_info_unavailable",
            "chromecast_classic_link_query_timeout"]))
            return tokens.errorColor
        return tokens.textSecondary
    }

    function sourceAuthorizationRetryAvailable() {
        return SettingsController.isRc003Device && SettingsController.bridgeRunning
            && valueIn(SettingsController.hidTapState, ["authorization_cancelled", "authorization_failed"])
    }

    onDevicePageActiveChanged: {
        if (devicePageActive) {
            SettingsController.refreshDeviceBluetoothState()
            if (!SettingsController.voiceRuntimeBusy)
                DiagnosticsController.startInitialDiagnostics()
        } else {
            SettingsController.stopDeviceMicTest()
        }
    }

    Timer {
        interval: 200
        repeat: true
        running: root.devicePageActive && SettingsController.deviceMicTestRunning
        onTriggered: SettingsController.pollDeviceMicTest()
    }

    Connections {
        target: SettingsController
        function onSelectedDeviceChanged() {
            SettingsController.stopDeviceMicTest()
            if (root.devicePageActive)
                SettingsController.refreshDeviceBluetoothState()
        }
        function onBridgeConnectedChanged() {
            if (root.devicePageActive && !remoteDeviceDialog.opened)
                SettingsController.refreshDeviceBluetoothState()
        }
    }

    Timer {
        interval: 5000
        repeat: true
        running: root.devicePageActive && !!SettingsController.activeRemoteKey && !remoteDeviceDialog.opened
        onTriggered: SettingsController.refreshDeviceBluetoothState()
    }

    RemoteDeviceDialog {
        id: remoteDeviceDialog
        tokens: root.tokens
        anchors.centerIn: parent
    }

    ScrollView {
        id: deviceScroll
        objectName: "deviceScroll"
        anchors.fill: parent
        clip: true
        contentWidth: availableWidth
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

        ColumnLayout {
            id: devicePageContent
            objectName: "devicePageContent"
            width: Math.max(0, deviceScroll.availableWidth
                - tokens.pageHorizontalPadding * 2)
            x: tokens.pageHorizontalPadding
            y: tokens.pageVerticalPadding
            spacing: tokens.spacingMedium

            SectionFrame {
                objectName: "devicePrerequisiteSection"
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: tokens.spacingSmall

                    SettingsSectionTitle {
                        objectName: "devicePrerequisiteSectionTitle"
                        tokens: root.tokens
                        Layout.fillWidth: false
                        text: qsTr("设备状态")
                    }

                    SettingsBadge {
                        id: currentDeviceName
                        objectName: "currentDeviceNameLabel"
                        tokens: root.tokens
                        text: SettingsController.activeRemoteKey && SettingsController.activeRemoteLabel
                            ? SettingsController.activeRemoteLabel : qsTr("未选择设备")
                    }
                    Item { Layout.fillWidth: true; Layout.preferredWidth: 0 }
                    CompactButton {
                        objectName: "refreshDeviceChecksButton"
                        id: refreshDeviceChecksButton
                        tokens: root.tokens
                        Layout.rightMargin: tokens.rowHorizontalPadding
                        flat: true
                        leadingGlyph: "\uE72C"
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: DiagnosticsController.isRefreshing
                            ? qsTr("检查中…") : qsTr("重新检查")
                        enabled: !DiagnosticsController.isRefreshing
                            && !DiagnosticsController.vbCableTestRunning
                            && !SettingsController.configurationReadOnly
                        onClicked: {
                            DiagnosticsController.refreshDiagnostics()
                            if (!SettingsController.isRc003Device && SettingsController.chromecastEnhancedKeysOption)
                                SettingsController.refreshXiaomiButtonDriver()
                            SettingsController.refreshDeviceBluetoothState()
                        }
                        KeyNavigation.backtab: selectRemoteButton
                        KeyNavigation.tab: bridgeActionButton
                    }
                }

                UiLabel {
                    objectName: "limitedHoldNotice"
                    tokens: root.tokens
                    kind: warningNoticeKind
                    Layout.fillWidth: true
                    Layout.leftMargin: tokens.rowHorizontalPadding
                    Layout.rightMargin: tokens.rowHorizontalPadding
                    Layout.bottomMargin: tokens.spacingSmall
                    wrapMode: Text.Wrap
                    visible: SettingsController.bridgeConnected && !SettingsController.remoteSelectionBusy
                        && !SettingsController.isRc003Device && SettingsController.activeRemoteKey !== ""
                        && SettingsController.activeRemoteKey === SettingsController.limitedHoldRemoteKey
                    text: SettingsController.remoteRecordingModeIndex === 1
                        ? qsTr("此版本遥控器仅支持按住说话，单次约 15 秒。请在「语音」中切换到按住型。")
                        : qsTr("受遥控器版本限制，按住说话约 15 秒后会自动停止。")
                }

                TextMetrics {
                    id: deviceStatusTitleMetrics
                    font.family: tokens.fontFamily
                    font.pixelSize: tokens.fontSizeBody
                    font.weight: Font.Medium
                    text: microphoneTestRow.titleText
                }

                InlineSettingsRow {
                    objectName: "currentDeviceRow"
                    tokens: root.tokens
                    stateColumnWidth: root.deviceStateColumnWidth
                    actionColumnWidth: root.deviceActionColumnWidth
                    editorColumnWidth: root.deviceActionColumnWidth * 2 + tokens.spacingSmall
                    stepNumber: 1
                    minimumRowHeight: root.deviceRowHeight
                    titleText: qsTr("设备选择")
                    titleWidth: Math.ceil(deviceStatusTitleMetrics.advanceWidth) + tokens.stepSize + tokens.spacingSmall
                    stateText: root.currentDeviceStateText()
                    stateColor: root.currentDeviceStateColor()

                    editorData: [CompactButton {
                        id: openBluetoothSettingsButton
                        objectName: "openBluetoothSettingsButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: qsTr("蓝牙设置")
                        onClicked: SettingsController.openBluetoothSettings()
                        KeyNavigation.backtab: root.backTabTarget
                        KeyNavigation.tab: selectRemoteButton
                    }, CompactButton {
                        id: selectRemoteButton
                        objectName: "selectRemoteButton"
                        enabled: !SettingsController.configurationReadOnly
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: qsTr("选择设备")
                        onClicked: root.openRemoteSelection()
                        KeyNavigation.backtab: openBluetoothSettingsButton
                        KeyNavigation.tab: refreshDeviceChecksButton
                    }]
                }

                InlineSettingsRow {
                    objectName: "remoteServiceRow"
                    tokens: root.tokens
                    stateColumnWidth: root.deviceStateColumnWidth
                    actionColumnWidth: root.deviceActionColumnWidth
                    stepNumber: 2
                    minimumRowHeight: root.deviceRowHeight
                    titleText: qsTr("遥控器连接")
                    titleWidth: Math.ceil(deviceStatusTitleMetrics.advanceWidth) + tokens.stepSize + tokens.spacingSmall
                    descriptionText: SettingsController.bridgeConnected && SettingsController.voiceCloseHint
                        ? SettingsController.voiceCloseHint : qsTr("将遥控与无线麦软件连接。")
                    wrapDescription: true
                    stateText: root.bridgeStateText()
                    stateColor: root.bridgeStateColor()

                    CompactButton {
                        id: bridgeActionButton
                        objectName: "bridgeActionButton"
                        KeyNavigation.tab: repairHidHelperButton
                        visible: root.bridgeActionVisible()
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: root.bridgeActionText()
                        highlighted: true
                        enabled: !!SettingsController.activeRemoteKey
                            && !SettingsController.deviceMicTestRunning
                            && !SettingsController.bridgeLaunchBusy
                            && !SettingsController.configurationReadOnly
                            && (SettingsController.bridgeRunning || !SettingsController.activeRemoteKey
                                || SettingsController.activeRemoteReady)
                            && !SettingsController.bridgeReconnectBusy
                            && !SettingsController.hidHelperRepairBusy
                            && !DiagnosticsController.vbCableTestRunning
                            && !DiagnosticsController.driverActionRunning
                            && !SettingsController.voiceHotkeyBusy
                            && !SettingsController.endpointPreflightBusy
                        onClicked: {
                            if (!SettingsController.bridgeRunning)
                                SettingsController.startBridge()
                            else if (root.valueIn(root.buttonReceiverStateCode(), ["setup_failed", "authorization_cancelled"]))
                                root.openRemoteSelection()
                            else if (root.sourceAuthorizationRetryAvailable() || root.bridgeNeedsRestartAction()
                                    || (root.remoteConnectionFailed() && !root.bridgeReconnectActionAvailable()))
                                SettingsController.restartBridge()
                            else if (root.bridgeReconnectActionAvailable())
                                SettingsController.reconnectBridgeNow()
                        }
                    }
                }

                InlineSettingsRow {
                    objectName: "buttonReceiverRow"
                    tokens: root.tokens
                    stateColumnWidth: root.deviceStateColumnWidth
                    actionColumnWidth: root.deviceActionColumnWidth
                    stepNumber: 3
                    minimumRowHeight: root.deviceRowHeight
                    titleText: qsTr("按键接收")
                    titleWidth: Math.ceil(deviceStatusTitleMetrics.advanceWidth) + tokens.stepSize + tokens.spacingSmall
                    editorColumnVisible: SettingsController.isRc003Device
                        && ((SettingsController.hidHelperCleanupPending && SettingsController.hidHelperRepairVisible)
                            || SettingsController.hidHelperRemovalVisible)
                    editorColumnWidth: root.deviceActionColumnWidth
                    descriptionText: {
                        if (!root.showIncompleteButtonData)
                            return qsTr("检查收键是否完整。漏键可重启电脑或导出日志反馈。")
                        return SettingsController.xiaomiEnhancedKeys
                            ? qsTr("已启用备用按键驱动，可到「支持」页导出日志。")
                            : qsTr("可到「支持」页试用「备用按键驱动」。")
                    }
                    wrapDescription: true
                    stateText: root.buttonReceiverStateText()
                    stateColor: SettingsController.deviceButtonReceiptState === "received"
                        ? tokens.successColor : tokens.textSecondary

                    editorData: [CompactButton {
                        id: repairHidHelperButton
                        objectName: "repairHidHelperButton"
                        KeyNavigation.tab: removeHidHelperButton
                        visible: SettingsController.hidHelperCleanupPending && SettingsController.hidHelperRepairVisible
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: SettingsController.hidHelperRepairBusy
                            ? qsTr("处理中…")
                            : qsTr("完成清理")
                        highlighted: true
                        enabled: !SettingsController.hidHelperRepairBusy
                            && !SettingsController.bridgeLaunchBusy
                            && !SettingsController.configurationReadOnly
                        onClicked: root.enableHidHelperRequested()
                    }, CompactButton {
                        id: removeHidHelperButton
                        objectName: "removeHidHelperButton"
                        KeyNavigation.tab: openButtonSettingsButton
                        visible: SettingsController.hidHelperRemovalVisible
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: qsTr("移除权限")
                        enabled: !SettingsController.hidHelperRepairBusy
                            && !SettingsController.bridgeLaunchBusy
                            && !SettingsController.configurationReadOnly
                        onClicked: root.removeHidHelperRequested()
                    }]

                    CompactButton {
                        id: openButtonSettingsButton
                        objectName: "openButtonSettingsButton"
                        KeyNavigation.tab: openVoiceSettingsFromDeviceButton
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: root.buttonRecoveryAvailable() ? qsTr("重试收键") : qsTr("按键设置")
                        enabled: !root.buttonRecoveryAvailable()
                            || (!SettingsController.bridgeLaunchBusy && !SettingsController.deviceMicTestRunning)
                        onClicked: {
                            if (SettingsController.deviceButtonRetryAvailable)
                                SettingsController.retryDeviceButtonReception()
                            else if (root.buttonRecoveryAvailable())
                                SettingsController.restartBridge()
                            else
                                root.openButtonsRequested()
                        }
                    }
                }

                InlineSettingsRow {
                    objectName: "virtualAudioStatusRow"
                    tokens: root.tokens
                    stateColumnWidth: root.deviceStateColumnWidth
                    actionColumnWidth: root.deviceActionColumnWidth
                    stepNumber: 4
                    minimumRowHeight: root.deviceRowHeight
                    titleText: SettingsController.localVoiceSelected ? qsTr("模型转写") : qsTr("虚拟音频")
                    titleWidth: Math.ceil(deviceStatusTitleMetrics.advanceWidth) + tokens.stepSize + tokens.spacingSmall
                    descriptionText: SettingsController.localVoiceSelected
                        ? (SettingsController.localVoiceReady
                            ? SettingsController.modelPrivacy
                            : SettingsController.localVoiceStatus)
                        : qsTr("安装虚拟声卡后，请重启电脑，再点「重新检查」。")
                    wrapDescription: true
                    stateText: !SettingsController.localVoiceSelected ? root.virtualAudioStateText()
                        : SettingsController.localVoiceProgress >= 0 ? qsTr("下载中 %1%").arg(SettingsController.localVoiceProgress)
                        : SettingsController.modelOptions.missing ? qsTr("待配置")
                        : SettingsController.localVoiceReady ? qsTr("已就绪") : qsTr("未安装")
                    stateColor: stateText === qsTr("虚拟声卡已识别") || stateText === qsTr("已就绪")
                        ? tokens.successColor : tokens.textSecondary

                    CompactButton {
                        id: openVoiceSettingsFromDeviceButton
                        objectName: "openVoiceSettingsFromDeviceButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: qsTr("语音设置")
                        onClicked: root.openVoiceRequested()
                    }
                }

                InlineSettingsRow {
                    id: microphoneTestRow
                    objectName: "microphoneTestRow"
                    tokens: root.tokens
                    stateColumnWidth: root.deviceStateColumnWidth
                    actionColumnWidth: root.deviceActionColumnWidth
                    stepNumber: 5
                    minimumRowHeight: root.deviceRowHeight
                    titleText: qsTr("话筒测试（可选）")
                    titleWidth: Math.ceil(deviceStatusTitleMetrics.advanceWidth) + tokens.stepSize + tokens.spacingSmall
                    descriptionText: qsTr("点「开始测试」，再按住遥控器的话筒键说一句")
                    wrapDescription: true
                    stateText: SettingsController.deviceMicTestPassed ? qsTr("测试通过") : ""
                    stateColor: tokens.successColor
                    showDivider: false

                    CompactButton {
                        objectName: "startDeviceMicrophoneTestButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: SettingsController.deviceMicTestRunning ? qsTr("测试中…") : qsTr("开始测试")
                        enabled: SettingsController.bridgeConnected && !SettingsController.deviceMicTestRunning
                            && !SettingsController.voiceRuntimeBusy
                            && !SettingsController.bridgeLaunchBusy && !DiagnosticsController.vbCableTestRunning
                        onClicked: SettingsController.startDeviceMicTest()
                    }
                }
            }

            SectionFrame {
                objectName: "desktopBehaviorSection"
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                SettingsSectionTitle {
                    objectName: "desktopBehaviorSectionTitle"
                    tokens: root.tokens
                    text: qsTr("通用设置")
                }

                InlineSettingsRow {
                    objectName: "runtimeLogRow"
                    property bool ready: SettingsController.standaloneDistribution
                        && SettingsController.applicationUpdateState === "downloaded"
                    id: updatesRow
                    tokens: root.tokens
                    titleText: qsTr("检查更新")
                    minimumRowHeight: root.deviceRowHeight
                    descriptionText: ""
                    stateText: ready ? (SettingsController.updateScheduled ? qsTr("已安排") : qsTr("已下载"))
                        : SettingsController.applicationUpdateCanDownload
                        ? qsTr("有新版本") : ""
                    stateColor: root.tokens.accent
                    stateColumnWidth: ready || SettingsController.applicationUpdateCanDownload
                        ? root.deviceStateColumnWidth : 0

                    CompactLink {
                        id: deviceUsageLink
                        objectName: "deviceUsageLink"
                        tokens: root.tokens
                        text: qsTr("GitHub 主页")
                        KeyNavigation.tab: checkApplicationUpdateButton
                        onClicked: SettingsController.openUsageGuide()
                    }
                    CompactButton {
                        id: checkApplicationUpdateButton
                        objectName: "checkApplicationUpdateButton"
                        tokens: root.tokens
                        Layout.preferredWidth: root.deviceActionColumnWidth
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: SettingsController.applicationUpdateCheckBusy
                            ? qsTr("检查中…")
                            : (updatesRow.ready || SettingsController.applicationUpdateCanDownload
                               || (SettingsController.standaloneDistribution && SettingsController.applicationUpdateDownloadBusy)
                                ? qsTr("查看更新") : qsTr("检查更新"))
                        enabled: !SettingsController.applicationUpdateBusy
                            || (SettingsController.standaloneDistribution && SettingsController.applicationUpdateDownloadBusy)
                        KeyNavigation.backtab: deviceUsageLink
                        KeyNavigation.tab: autoDownloadSwitch.visible ? autoDownloadSwitch : launchAtLoginSwitch
                        onClicked: {
                            if (updatesRow.ready || SettingsController.applicationUpdateCanDownload
                                    || SettingsController.applicationUpdateDownloadBusy)
                                SettingsController.showApplicationUpdate()
                            else
                                SettingsController.checkForApplicationUpdate()
                        }
                    }
                }

                SettingsListRow {
                    compact: SettingsController.standaloneDistribution
                    objectName: "autoDownloadRow"
                    visible: SettingsController.standaloneDistribution
                    tokens: root.tokens
                    titleText: qsTr("空闲时自动下载")
                    descriptionText: qsTr("电脑空闲且网络不限流量时下载，更新前由你确认")
                    CompactSwitch {
                        id: autoDownloadSwitch
                        objectName: "autoDownloadSwitch"
                        tokens: root.tokens
                        checked: SettingsController.autoDownloadEnabled
                        Accessible.name: qsTr("空闲时自动下载")
                        KeyNavigation.tab: launchAtLoginSwitch
                        onToggled: SettingsController.setAutoDownload(checked)
                    }
                }

                SettingsListRow {
                    compact: SettingsController.standaloneDistribution
                    objectName: "launchAtLoginRow"
                    enabled: !SettingsController.configurationReadOnly
                    tokens: root.tokens
                    titleText: qsTr("随 Windows 启动")
                    descriptionText: qsTr("登录后后台运行，Windows 请求授权时请确认")

                    CompactSwitch {
                        id: launchAtLoginSwitch
                        objectName: "launchAtLoginSwitch"
                        tokens: root.tokens
                        checked: SettingsController.launchAtLogin
                        Accessible.name: qsTr("随 Windows 启动")
                        onToggled: {
                            if (checked !== SettingsController.launchAtLogin)
                                SettingsController.setLaunchAtLogin(checked)
                        }
                    }
                }

                SettingsListRow {
                    compact: SettingsController.standaloneDistribution
                    objectName: "launchBridgeOnAppStartRow"
                    enabled: !SettingsController.configurationReadOnly
                    tokens: root.tokens
                    titleText: qsTr("启动程序时自动运行服务")
                    descriptionText: qsTr("自动连接遥控器")

                    CompactSwitch {
                        id: launchBridgeOnAppStartSwitch
                        objectName: "launchBridgeOnAppStartSwitch"
                        tokens: root.tokens
                        checked: SettingsController.launchBridgeOnAppStart
                        Accessible.name: qsTr("启动程序时自动运行遥控器服务")
                        onToggled: {
                            if (checked !== SettingsController.launchBridgeOnAppStart)
                                SettingsController.setLaunchBridgeOnAppStart(checked)
                        }
                    }
                }

                SettingsListRow {
                    compact: SettingsController.standaloneDistribution
                    objectName: "closeBehaviorRow"
                    enabled: !SettingsController.configurationReadOnly
                    tokens: root.tokens
                    titleText: qsTr("关闭窗口时隐藏到任务栏")
                    descriptionText: qsTr("保留右下角图标；关闭此项则完全退出")
                    showDivider: false

                    CompactSwitch {
                        id: closeBehaviorSwitch
                        objectName: "closeBehaviorSwitch"
                        tokens: root.tokens
                        checked: SettingsController.closeBehavior !== "quit"
                        Accessible.name: qsTr("关闭窗口时隐藏到任务栏")
                        onToggled: SettingsController.setCloseBehaviorIndex(checked ? 0 : 1)
                        KeyNavigation.tab: root.tabTarget
                    }
                }
            }

            Item { Layout.preferredHeight: tokens.pageVerticalPadding }
        }
    }
}
