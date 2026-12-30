import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import OvbRc003Settings 1.0

Item {
    id: root
    signal openDeviceRequested()
    signal openButtonsRequested()
    property var tokens
    property var backTabTarget: null
    property var tabTarget: null
    readonly property var firstFocusItem: programRouteButton
    readonly property var lastFocusItem: localSelected ? modelOutput : testVbCableChannelButton
    readonly property bool localSelected: SettingsController.localVoiceSelected
    readonly property bool localRemoving: SettingsController.localVoiceRemoving
    readonly property bool routeEditable: !root.configurationWriteBusy && !root.voiceHotkeyBusy
        && !root.localRemoving
        && !root.voiceHotkeyRecording && !root.voiceHotkeyRuntimeBusy
        && !SettingsController.settingsSaveBusy && !SettingsController.configurationReadOnly
        && !SettingsController.remoteSelectionBusy && !SettingsController.inputCaptureInUse
    onLocalSelectedChanged: {
        if (voiceScroll && voiceScroll.contentItem)
            voiceScroll.contentItem.contentY = 0
    }
    property bool voiceHotkeyRecording: false
    property string voiceHotkeyCaptureError: ""
    property string pendingVoiceHotkey: ""
    readonly property int settingsStateColumnWidth: tokens.statePillWidth
    readonly property int settingsActionColumnWidth: tokens.buttonWidth6Chars
    // One group width for provider, shortcut (including refresh), and mode + limit.
    // Long endpoint names and custom paths keep their own flexible columns.
    readonly property real voiceEditorGroupWidth:
        Math.max(130, Math.min(
            remoteRecordingModeComboWidth + tokens.spacingSmall + remoteRecordingLimitComboWidth,
            // Reserve the checkbox and the shared status/action columns in narrow windows.
            programRow.width - programRow.titleWidth - 2 * tokens.rowHorizontalPadding
                - settingsStateColumnWidth - 2 * settingsActionColumnWidth - 5 * tokens.spacingSmall))
    readonly property real voiceHotkeyEditorWidth: voiceEditorGroupWidth
    readonly property real modelChoiceWidth: Math.max(tokens.buttonWidth4Chars,
        Math.ceil(inputChoiceMetrics.advanceWidth) + 31)
    TextMetrics {
        id: inputChoiceMetrics
        font: remoteRecordingModeMetrics.font
        text: qsTr("仅显示结果")
    }
    readonly property real remoteRecordingModeComboWidth:
        localSelected ? modelChoiceWidth : Math.max(tokens.buttonWidth4Chars, Math.ceil(remoteRecordingModeMetrics.advanceWidth) + 31)
    readonly property real remoteRecordingLimitComboWidth:
        localSelected ? modelChoiceWidth : Math.max(tokens.buttonWidth4Chars, Math.ceil(remoteRecordingLimitMetrics.advanceWidth) + 31)

    TextMetrics {
        id: remoteRecordingModeMetrics
        font.family: root.tokens.fontFamily
        font.pixelSize: root.tokens.fontSizeControl
        font.weight: Font.Medium
        text: qsTr("开关型")
    }

    TextMetrics {
        id: remoteRecordingLimitMetrics
        font.family: root.tokens.fontFamily
        font.pixelSize: root.tokens.fontSizeControl
        font.weight: Font.Medium
        text: qsTr("10 分钟")
    }

    readonly property bool voiceProgramManaged:
        SettingsController.voiceProgramManaged
    readonly property bool voiceProgramLaunchable:
        SettingsController.voiceProgramLaunchable
    readonly property bool sogouSelected:
        SettingsController.voiceProgramSogouSelected
    readonly property bool wetypeSelected:
        SettingsController.voiceProgramWeTypeSelected
    readonly property bool doubaoSelected:
        SettingsController.voiceProgramDoubaoSelected
    readonly property bool chatterflySelected:
        SettingsController.voiceProgramChatterflySelected
    readonly property string voiceHotkeyModeLabel:
        root.chatterflySelected ? qsTr("语音输入") :
        !SettingsController.isRc003Device
            && SettingsController.remoteRecordingModeIndex === 1
            && (root.sogouSelected || root.wetypeSelected || root.doubaoSelected)
        ? qsTr("开关型") : qsTr("按住型")
    readonly property bool customProgramSelected:
        SettingsController.voiceProgramCustomSelected
    readonly property int voiceProgramMenuIndex:
        SettingsController.voiceProgramMenuIndex
    readonly property string voiceProgramDisplayText:
        root.customProgramSelected ? qsTr("自定义程序（旧）")
        : SettingsController.voiceProgramOptions[root.voiceProgramMenuIndex + 1]
            || qsTr("请选择语音程序")
    readonly property bool voiceProgramUnsupported:
        SettingsController.activeRemoteKey.length > 0
        && !SettingsController.isRc003Device
        && root.voiceProgramManaged
        && !root.wetypeSelected && !root.sogouSelected && !root.doubaoSelected
        && !root.chatterflySelected
    readonly property bool voiceHotkeyBusy: SettingsController.voiceHotkeyBusy
    readonly property bool voiceHotkeyNeedsSetup:
        (root.wetypeSelected || root.sogouSelected || root.doubaoSelected)
        && SettingsController.holdVoiceHotkeyText.length === 0
    readonly property bool emptyChatterflyReference:
        root.chatterflySelected && SettingsController.holdVoiceHotkeyText.length === 0
    readonly property bool voiceHotkeyRefreshVisible:
        root.sogouSelected || root.wetypeSelected || root.doubaoSelected || root.chatterflySelected
    readonly property bool voiceHotkeyRuntimeBusy: SettingsController.voiceRuntimeBusy
    readonly property bool voiceHotkeyRefreshEnabled:
        root.voiceHotkeyRefreshVisible
        && !root.voiceProgramUnsupported
        && !root.voiceHotkeyBusy
        && !SettingsController.settingsSaveBusy
        && !root.configurationWriteBusy
        && !root.voiceHotkeyRecording
        && !SettingsController.inputCaptureInUse
        && !root.voiceHotkeyRuntimeBusy
    readonly property bool endpointPreflightBusy:
        SettingsController.endpointPreflightBusy
    readonly property bool configurationWriteBusy:
        DiagnosticsController.driverActionRunning
        || DiagnosticsController.vbCableTestRunning
        || SettingsController.bridgeLaunchBusy
        || root.endpointPreflightBusy
    readonly property color voiceProgramStateColor:
        root.voiceProgramUnsupported ? tokens.disabledText
        : SettingsController.voiceProgramSettingsDirty
            ? tokens.voiceAccent
            : SettingsController.voiceProgramStatusCode === "running"
                ? tokens.successColor
                : SettingsController.voiceProgramStatusCode === "not_found"
                    ? tokens.errorColor : tokens.disabledText

    function voiceProgramStateText() {
        if (SettingsController.voiceProgramSettingsDirty)
            return qsTr("正在保存")
        const code = String(SettingsController.voiceProgramStatusCode)
        if (!root.voiceProgramManaged)
            return qsTr("待配置")
        if (root.voiceProgramUnsupported)
            return qsTr("尚未接通")
        if (code === "running")
            return qsTr("运行中")
        if (code === "stopped")
            return qsTr("已安装")
        if (code === "not_found") {
            if (root.customProgramSelected)
                return qsTr("点击“选择”")
            if (root.sogouSelected)
                return qsTr("点击“去安装”")
            return qsTr("点击“打开设置”")
        }
        return qsTr("正在检查")
    }

    function checkResult(checkId) {
        const rows = DiagnosticsController.checkResults
        for (var i = 0; i < rows.length; i++) {
            if (String(rows[i].checkId) === checkId)
                return rows[i]
        }
        return null
    }

    function checkState(checkId) {
        if (DiagnosticsController.isRefreshing)
            return qsTr("正在检查")
        const row = checkResult(checkId)
        if (!row)
            return qsTr("未检查")
        if (row.resultCode === "endpoint_timeout")
            return qsTr("检查超时")
        if (row.status === "pass")
            return qsTr("正常")
        if (row.status === "manual")
            return qsTr("请手动验证")
        if (checkId === "vb_cable_endpoints")
            return String(row.detail || "").indexOf(qsTr("缺少")) >= 0
                ? qsTr("点击“安装音频”") : qsTr("点击“重新检查”")
        if (checkId === "output_endpoint")
            return qsTr("请重新选择端点")
        return qsTr("点击“重新检查”")
    }

    function checkColor(checkId) {
        const state = checkState(checkId)
        if (state === qsTr("正常"))
            return tokens.successColor
        if (state === qsTr("点击“安装音频”")
                || state === qsTr("点击“重新检查”")
                || state === qsTr("请重新选择端点"))
            return tokens.errorColor
        if (state === qsTr("正在检查") || state === qsTr("请手动验证") || state === qsTr("检查超时"))
            return tokens.voiceAccent
        return tokens.disabledText
    }

    function startVoiceHotkeyCapture() {
        if (voiceHotkeyRecording) {
            stopVoiceHotkeyCapture("capture_field_tapped")
            return
        }
        voiceHotkeyCaptureError = ""
        pendingVoiceHotkey = ""
        if (!SettingsController.startHotkeyCapture()) {
            voiceHotkeyCaptureError = qsTr("无法开始录入，请结束其它按键操作后重试")
            return
        }
        voiceHotkeyRecording = true
        voiceHotkeyField.forceActiveFocus()
    }

    function stopVoiceHotkeyCapture(reason) {
        pendingVoiceHotkey = ""
        if (!voiceHotkeyRecording)
            return true
        SettingsController.reportHotkeyCaptureUiStop(reason || "unknown")
        if (!SettingsController.stopHotkeyCapture()) {
            voiceHotkeyCaptureError = qsTr("无法停止快捷键录入，请重试")
            return false
        }
        if (!SettingsController.hotkeyCaptureActive)
            voiceHotkeyRecording = false
        return true
    }

    function settleInputUiAfterStop() {
        if (!SettingsController.hotkeyCaptureActive) {
            voiceHotkeyRecording = false
            pendingVoiceHotkey = ""
        }
    }

    function finishCapturedVoiceHotkey(chord) {
        pendingVoiceHotkey = chord
        if (!SettingsController.stopHotkeyCapture()) {
            pendingVoiceHotkey = ""
            voiceHotkeyCaptureError = qsTr("无法停止快捷键录入，请重试")
            return
        }
        if (!SettingsController.hotkeyCaptureActive)
            commitCapturedVoiceHotkey()
    }

    function commitCapturedVoiceHotkey() {
        if (pendingVoiceHotkey.length === 0)
            return
        const chord = pendingVoiceHotkey
        pendingVoiceHotkey = ""
        voiceHotkeyRecording = false
        SettingsController.holdVoiceHotkeyText = chord
    }

    FileDialog {
        id: voiceProgramFileDialog
        title: qsTr("选择语音程序")
        nameFilters: [
            qsTr("程序或快捷方式 (*.exe *.lnk)"),
            qsTr("所有文件 (*)")
        ]
        onAccepted: SettingsController.voiceProgramCustomPath = selectedFile
    }

    SettingsDialog {
        id: driverConfirmDialog
        tokens: root.tokens
        objectName: "driverConfirmDialog"
        title: qsTr("安装虚拟音频？")
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: DiagnosticsController.launchVbCableSetup()

        contentItem: DialogInfo {
            tokens: root.tokens
            kind: bodyKind
            wrapMode: Text.WordWrap
            text: qsTr("将启动 VB-Audio 官方 VB-CABLE 安装程序并请求管理员权限。完成安装后需要重启电脑，再回到这里点击“选推荐端点”。")
        }
    }

    SettingsDialog {
        id: bridgeTestConfirmDialog
        tokens: root.tokens
        objectName: "bridgeTestConfirmDialog"
        title: qsTr("临时停止遥控器服务？")
        modal: true
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: DiagnosticsController.testVbCableChannelWithBridgeRestart()

        contentItem: DialogInfo {
            tokens: root.tokens
            kind: bodyKind
            wrapMode: Text.WordWrap
            text: qsTr("检查虚拟声卡时会发送一小段测试音，并临时停止遥控器服务，结束后自动恢复。此检查不测试语音识别，平时说话不用先点它。")
        }
    }

    Connections {
        target: SettingsController
        function onHotkeyCaptured(chord) {
            if (!root.voiceHotkeyRecording)
                return
            root.finishCapturedVoiceHotkey(chord)
        }
        function onHotkeyCaptureError(message) {
            root.pendingVoiceHotkey = ""
            if (!SettingsController.hotkeyCaptureActive)
                root.voiceHotkeyRecording = false
            root.voiceHotkeyCaptureError = message
        }
        function onHotkeyCaptureActiveChanged() {
            if (root.voiceHotkeyRecording
                    && !SettingsController.hotkeyCaptureActive) {
                if (root.pendingVoiceHotkey.length > 0)
                    root.commitCapturedVoiceHotkey()
                else
                    root.voiceHotkeyRecording = false
            }
        }
    }

    onVisibleChanged: {
        if (visible && !root.localSelected) {
            SettingsController.refreshVoiceProgramStatus()
            SettingsController.refreshVoiceProgramOptions()
            SettingsController.loadVoiceHotkeyFromProvider()
        } else {
            stopVoiceHotkeyCapture("page_hidden")
        }
    }

    SectionFrame {
        id: voiceRouteSwitcher
        objectName: "voiceRouteSwitcher"
        tokens: root.tokens
        fillColor: tokens.segmentedTrack
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.topMargin: tokens.pageVerticalPadding
        anchors.leftMargin: tokens.pageHorizontalPadding
        anchors.rightMargin: tokens.pageHorizontalPadding
        height: 36
        horizontalPadding: 3
        verticalPadding: 3
        radius: tokens.cornerRadiusSmall
        RowLayout {
            Layout.fillWidth: true
            Layout.fillHeight: true
            spacing: 3
            CompactButton {
                id: programRouteButton
                objectName: "programRouteButton"
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                text: qsTr("输入法转写")
                segmentedItem: true
                highlighted: !root.localSelected
                subduedText: !highlighted
                Accessible.checkable: true
                Accessible.checked: highlighted
                enabled: root.routeEditable
                onClicked: SettingsController.selectLocalVoice(false)
                KeyNavigation.backtab: root.backTabTarget
            }
            CompactButton {
                id: localRouteButton
                objectName: "localRouteButton"
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.preferredWidth: 1
                text: qsTr("模型转写")
                segmentedItem: true
                highlighted: root.localSelected
                subduedText: !highlighted
                Accessible.checkable: true
                Accessible.checked: highlighted
                enabled: root.routeEditable
                onClicked: SettingsController.selectLocalVoice(true)
            }
        }
    }

    ModelServiceDialog { id: modelService; tokens: root.tokens }

    ScrollView {
        id: voiceScroll
        objectName: "voiceScroll"
        anchors.top: voiceRouteSwitcher.bottom
        anchors.bottom: parent.bottom
        anchors.left: parent.left
        anchors.right: parent.right
        clip: true
        contentWidth: availableWidth
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

        ColumnLayout {
            id: voicePageContent
            objectName: "voicePageContent"
            width: Math.max(0, voiceScroll.availableWidth
                - tokens.pageHorizontalPadding * 2)
            x: tokens.pageHorizontalPadding
            y: tokens.pageVerticalPadding
            spacing: tokens.spacingSmall

            LocalVoiceSection {
                id: localVoiceSection
                visible: root.localSelected
                tokens: root.tokens
                Layout.fillWidth: true
                routeEditable: root.routeEditable && !SettingsController.modelOptions.testing
                settingsStateColumnWidth: root.settingsStateColumnWidth
                settingsActionColumnWidth: root.settingsActionColumnWidth
                onConfigureService: modelService.configure("speech")
            }
            PolishSection {
                visible: root.localSelected
                tokens: root.tokens
                Layout.fillWidth: true
                editable: root.routeEditable && !SettingsController.modelOptions.testing
                    && SettingsController.localVoiceProgress < 0
                choiceWidth: root.modelChoiceWidth
                onConfigureService: modelService.configure("polish")
            }

            SectionFrame {
                objectName: "audioPrerequisiteSection"
                visible: !root.localSelected
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: tokens.spacingMedium
                    SettingsSectionTitle {
                        objectName: "audioPrerequisiteSectionTitle"
                        Layout.fillWidth: false
                        tokens: root.tokens
                        text: qsTr("音频前置")
                    }
                    SettingsBadge {
                        tokens: root.tokens
                        objectName: "audioDeviceBadge"
                        text: SettingsController.activeRemoteLabel
                        Layout.rightMargin: tokens.rowHorizontalPadding
                    }
                    Item { Layout.fillWidth: true; Layout.preferredWidth: 0 }
                }

                InlineSettingsRow {
                    objectName: "virtualAudioRow"
                    tokens: root.tokens
                    editorColumnWidth: root.tokens.buttonWidth4Chars
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: qsTr("虚拟音频")
                    descriptionText: qsTr("此方式需要虚拟音频，初次安装后需要重启")
                    wrapDescription: true
                    stateText: DiagnosticsController.driverErrorMessage.length > 0
                        ? qsTr("点击“安装音频”")
                        : DiagnosticsController.driverStatusMessage.length > 0
                            ? qsTr("正常")
                            : DiagnosticsController.driverInfoMessage.length > 0
                                ? (DiagnosticsController.driverInfoMessage.indexOf(
                                    qsTr("正在")) >= 0
                                    ? qsTr("正在处理")
                                    : DiagnosticsController.driverInfoMessage.indexOf(
                                        qsTr("重启电脑")) >= 0
                                        ? qsTr("请重启电脑")
                                        : qsTr("点击“安装音频”"))
                                : root.checkState("vb_cable_endpoints")
                    stateColor: DiagnosticsController.driverErrorMessage.length > 0
                        ? tokens.errorColor
                        : DiagnosticsController.driverStatusMessage.length > 0
                            ? tokens.successColor
                            : DiagnosticsController.driverInfoMessage.length > 0
                                ? tokens.voiceAccent
                                : root.checkColor("vb_cable_endpoints")

                    editorData: [
                        CompactButton {
                            id: installVirtualAudioButton
                            objectName: "installVirtualAudioButton"
                            tokens: root.tokens
                            Layout.fillWidth: true
                            text: qsTr("安装音频")
                            enabled: !root.configurationWriteBusy
                                && !root.voiceHotkeyBusy
                            onClicked: driverConfirmDialog.open()
                            KeyNavigation.backtab: localRouteButton
                        }
                    ]
                    CompactButton {
                        objectName: "applyVirtualAudioButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        text: qsTr("选推荐端点")
                        highlighted: true
                        visible: SettingsController.recommendedEndpointIndex >= 0
                            && SettingsController.selectedEndpointIndex
                                !== SettingsController.recommendedEndpointIndex
                        enabled: !root.configurationWriteBusy
                            && !root.voiceHotkeyBusy
                        onClicked: SettingsController.selectAndPersistOutputEndpointIndex(
                            SettingsController.recommendedEndpointIndex
                        )
                    }
                }

                InlineSettingsRow {
                    id: outputEndpointRow
                    objectName: "outputEndpointRow"
                    showDivider: false
                    tokens: root.tokens
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: qsTr("输出端点")
                    descriptionText: ""
                    stateText: root.checkState("output_endpoint")
                    stateColor: root.checkColor("output_endpoint")

                    editorData: [
                        SelectionComboBox {
                            id: endpointCombo
                            objectName: "endpointCombo"
                            tokens: root.tokens
                            recommendedIndex: SettingsController.recommendedEndpointIndex
                            Layout.fillWidth: true
                            Layout.minimumWidth: 180
                            model: SettingsController.endpointOptions
                            currentIndex: SettingsController.selectedEndpointIndex
                            onActivated: SettingsController.selectAndPersistOutputEndpointIndex(index)
                            enabled: !root.configurationWriteBusy
                                && !root.voiceHotkeyBusy
                            Accessible.name: qsTr("输出端点")
                        }
                    ]
                    CompactButton {
                        objectName: "retryOutputEndpointButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        text: qsTr("重新检查")
                        visible: root.checkState("output_endpoint") === qsTr("检查超时")
                        enabled: !DiagnosticsController.isRefreshing
                            && !root.configurationWriteBusy && !root.voiceHotkeyBusy
                        onClicked: DiagnosticsController.refreshDiagnostics()
                    }
                }

                Item {
                    Layout.fillWidth: true
                    implicitHeight: endpointHint.implicitHeight + root.tokens.spacingSmall
                    UiLabel {
                        id: endpointHint
                        objectName: "endpointMicrophoneHint"
                        tokens: root.tokens
                        kind: noteKind
                        anchors.left: parent.left
                        anchors.leftMargin: root.tokens.rowHorizontalPadding
                            + outputEndpointRow.titleWidth + root.tokens.spacingSmall
                        anchors.right: parent.right
                        anchors.rightMargin: root.tokens.rowHorizontalPadding
                        wrapMode: Text.Wrap
                        text: qsTr("注意：这里选 CABLE Input，输入法设置里的「麦克风」也要选 CABLE Output。")
                    }
                    SettingsRowDivider { tokens: root.tokens }
                }

                InlineSettingsRow {
                    objectName: "microphonePrivacyRow"
                    baselineReference: privacyButton.contentItem
                    tokens: root.tokens
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: qsTr("麦克风权限")
                    descriptionText: qsTr("允许语音程序访问麦克风")
                    showDivider: false

                    CompactButton {
                        id: privacyButton
                        objectName: "openMicrophonePrivacyButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        text: qsTr("麦克风隐私")
                        onClicked: SettingsController.openMicrophonePrivacySettings()
                    }
                }
            }

            SectionFrame {
                objectName: "voiceProgramSection"
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: root.tokens.spacingMedium

                    SettingsSectionTitle {
                        objectName: "voiceProgramSectionTitle"
                        tokens: root.tokens
                        Layout.fillWidth: false
                        Layout.alignment: Qt.AlignBaseline
                        text: root.localSelected ? qsTr("录音与输入") : qsTr("语音程序")
                    }

                    UiLabel {
                        objectName: "voiceProgramUpdateNotice"
                        visible: !root.localSelected
                        tokens: root.tokens
                        kind: noteKind
                        Layout.fillWidth: true
                        Layout.alignment: Qt.AlignBaseline
                        Layout.rightMargin: root.tokens.rowHorizontalPadding
                        Layout.topMargin: root.tokens.spacingSmall
                        Layout.bottomMargin: root.tokens.spacingSmall
                        wrapMode: Text.Wrap
                        text: qsTr("建议关闭输入法自动更新，确认新版兼容后再手动更新。")
                    }
                }

                UiLabel {
                    objectName: "legacyVoiceProgramNotice"
                    visible: !root.localSelected && root.customProgramSelected
                    tokens: root.tokens
                    kind: noteKind
                    Layout.fillWidth: true
                    Layout.leftMargin: root.tokens.spacingLarge
                    Layout.rightMargin: root.tokens.spacingLarge
                    wrapMode: Text.WordWrap
                    text: root.voiceProgramUnsupported
                        ? qsTr("此旧配置不能用于谷歌语音，请改选已适配程序")
                        : qsTr("旧自定义配置已保留，请改选已适配程序")
                }

                InlineSettingsRow {
                    id: programRow
                    objectName: "voiceProgramSelectionRow"
                    visible: !root.localSelected
                    tokens: root.tokens
                    // Do not let a long note shrink the editor below its children.
                    // Keep this provider-specific sizing out of the shared row.
                    editorColumnWidth: root.voiceEditorGroupWidth
                        + (root.voiceProgramLaunchable
                            ? root.settingsActionColumnWidth + tokens.spacingSmall : 0)
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: qsTr("选择程序")
                    showDivider: !versionNote.visible
                    wrapDescription: true
                    descriptionText: !root.voiceProgramManaged
                            ? qsTr("选择语音程序，普通按键不受影响") : ""
                    stateText: root.voiceProgramStateText()
                    stateColor: root.voiceProgramStateColor

                    editorData: [
                        SelectionComboBox {
                            id: voiceProgramCombo
                            objectName: "voiceProgramCombo"
                            tokens: root.tokens
                            Layout.preferredWidth: root.voiceEditorGroupWidth
                            Layout.minimumWidth: root.voiceEditorGroupWidth
                            Layout.maximumWidth: root.voiceEditorGroupWidth
                            // Controller indices stay stable for legacy provider settings.
                            // Hide the reserved none entry; -1 is a prompt, not an option.
                            model: SettingsController.voiceProgramOptions.slice(1)
                            currentIndex: root.voiceProgramMenuIndex
                            // Qt selects row zero when an asynchronously refreshed
                            // model arrives; restore the explicit persisted choice.
                            function restoreSelectedProgram() {
                                currentIndex = Qt.binding(function() {
                                    return root.voiceProgramMenuIndex
                                })
                            }
                            onModelChanged: Qt.callLater(restoreSelectedProgram)
                            Component.onCompleted: Qt.callLater(restoreSelectedProgram)
                            displayText: root.voiceProgramDisplayText
                            enabled: !root.voiceHotkeyBusy
                                && !root.configurationWriteBusy
                            onActivated: SettingsController.selectVoiceProgramMenuOption(index)
                            Accessible.name: qsTr("语音程序")
                        },
                        CheckBox {
                            id: voiceProgramElevatedCheckBox
                            objectName: "voiceProgramElevatedCheckBox"
                            visible: root.voiceProgramLaunchable
                            hoverEnabled: true
                            implicitHeight: tokens.controlHeight
                            Layout.preferredWidth: root.settingsActionColumnWidth
                            Layout.minimumWidth: root.settingsActionColumnWidth
                            Layout.maximumWidth: root.settingsActionColumnWidth
                            leftPadding: 0
                            rightPadding: 0
                            spacing: tokens.spacingSmall
                            indicator.width: 16
                            indicator.height: 16
                            enabled: root.voiceProgramManaged
                                && !root.voiceHotkeyBusy
                                && !root.configurationWriteBusy
                            text: qsTr("管理员启动")
                            readonly property string launchHint:
                                (SettingsController.voiceProgramStatusCode === "running"
                                    ? SettingsController.voiceProgramStatusText : "")
                                + qsTr("此选项只在无线麦启动语音程序时生效。")
                            Accessible.description: launchHint
                            font.family: tokens.fontFamily
                            font.pixelSize: tokens.fontSizeSmall
                            checked: SettingsController.voiceProgramLaunchElevated
                            onClicked: SettingsController.voiceProgramLaunchElevated = checked

                            CompactToolTip {
                                objectName: "voiceProgramElevatedHint"
                                tokens: root.tokens
                                active: voiceProgramElevatedCheckBox.visible && voiceProgramElevatedCheckBox.hovered
                                text: voiceProgramElevatedCheckBox.launchHint
                            }
                        }
                    ]
                    CompactButton {
                        objectName: "openVoiceProgramSettingsButton"
                        visible: root.wetypeSelected
                            || root.doubaoSelected
                            || root.chatterflySelected
                            || (root.sogouSelected
                                && SettingsController.voiceProgramStatusCode === "not_found")
                        tokens: root.tokens
                        Layout.fillWidth: true
                        text: root.sogouSelected
                            && SettingsController.voiceProgramStatusCode === "not_found"
                            ? qsTr("去安装") : qsTr("打开设置")
                        enabled: !root.voiceHotkeyBusy
                        onClicked: SettingsController.openVoiceProgramSettings()
                    }
                }

                Item {
                    id: versionNote
                    objectName: "voiceProgramVersionNote"
                    readonly property var info: SettingsController.voiceProgramVersion
                    readonly property bool showHoldNote: !!info.holdMessage
                        && (SettingsController.isRc003Device || SettingsController.remoteRecordingModeIndex === 0)
                    visible: !root.localSelected && root.voiceProgramManaged
                        && !root.customProgramSelected && !!info.message
                    Layout.fillWidth: true
                    implicitHeight: versionFlow.implicitHeight + root.tokens.spacingSmall

                    Flow {
                        id: versionFlow
                        anchors.left: parent.left
                        anchors.leftMargin: root.tokens.rowHorizontalPadding
                            + programRow.titleWidth + root.tokens.spacingSmall
                        anchors.right: parent.right
                        anchors.rightMargin: root.tokens.rowHorizontalPadding
                        spacing: root.tokens.spacingSmall
                        UiLabel {
                            objectName: "voiceProgramVersionDetails"
                            tokens: root.tokens
                            kind: noteKind
                            visible: text.length > 0
                            text: versionNote.info.details || ""
                            width: Math.min(implicitWidth, versionFlow.width)
                            wrapMode: Text.Wrap
                        }
                        UiLabel {
                            objectName: "voiceProgramVersionState"
                            tokens: root.tokens
                            kind: noteKind
                            text: versionNote.showHoldNote ? versionNote.info.holdMessage
                                : versionNote.info.message || ""
                            color: versionNote.info.state === "matched" ? tokens.successColor
                                : versionNote.info.state === "unverified" ? tokens.voiceAccent
                                : versionNote.info.state === "withdrawn" ? tokens.errorColor
                                : tokens.disabledText
                            width: Math.min(implicitWidth, versionFlow.width)
                            wrapMode: Text.Wrap
                        }
                    }
                    SettingsRowDivider { tokens: root.tokens }
                }

                InlineSettingsRow {
                    objectName: "rc003RemoteRecordingModeRow"
                    alignTextBaseline: true
                    visible: SettingsController.isRc003Device
                    tokens: root.tokens
                    titleText: qsTr("按键模式")
                    descriptionText: qsTr("仅支持按住型")
                    showDivider: root.localSelected || root.voiceProgramManaged
                }

                InlineSettingsRow {
                    objectName: "remoteRecordingModeRow"
                    visible: !SettingsController.isRc003Device
                    tokens: root.tokens
                    titleText: qsTr("按键模式")
                    showDivider: root.localSelected || root.voiceProgramManaged
                    descriptionText: SettingsController.remoteRecordingModeIndex === 0
                        ? qsTr("按住说话，松开结束")
                        : root.localSelected ? qsTr("按一下开始，再按结束；到时自动结束")
                        : root.doubaoSelected
                            ? qsTr("按一下开始，再按结束；到时或操作键盘也会结束")
                        : root.wetypeSelected || root.sogouSelected || root.chatterflySelected
                            ? qsTr("按一下开始，再按结束；到时停止遥控音频")
                            : qsTr("按下开始，再按结束。注意期间按键处于按下状态")
                    editorColumnWidth: root.remoteRecordingModeComboWidth
                        + (SettingsController.remoteRecordingModeIndex === 1
                            ? root.remoteRecordingLimitComboWidth : 0)
                        + (SettingsController.remoteRecordingModeIndex === 1 ? root.tokens.spacingSmall : 0)
                    editorData: [SelectionComboBox {
                        id: localMode
                        objectName: "remoteRecordingModeCombo"
                        tokens: root.tokens
                        Layout.preferredWidth: root.remoteRecordingModeComboWidth
                        Layout.minimumWidth: root.remoteRecordingModeComboWidth
                        Layout.maximumWidth: root.remoteRecordingModeComboWidth
                        model: [
                            qsTr("按住型"),
                            qsTr("开关型")
                        ]
                        currentIndex: SettingsController.remoteRecordingModeIndex
                        enabled: !SettingsController.settingsSaveBusy && !root.configurationWriteBusy
                            && !SettingsController.remoteSelectionBusy && !SettingsController.inputCaptureInUse
                            && !root.voiceHotkeyRuntimeBusy && !root.voiceHotkeyBusy
                        onActivated: function(index) {
                            SettingsController.setRemoteRecordingPreferences(
                                index, SettingsController.remoteRecordingLimitIndex)
                            currentIndex = Qt.binding(function() {
                                return SettingsController.remoteRecordingModeIndex
                            })
                        }
                        Accessible.name: qsTr("按键模式")
                    }, SelectionComboBox {
                        id: localLimit
                        objectName: "remoteRecordingLimitCombo"
                        visible: SettingsController.remoteRecordingModeIndex === 1
                        tokens: root.tokens
                        Layout.preferredWidth: root.remoteRecordingLimitComboWidth
                        Layout.minimumWidth: root.remoteRecordingLimitComboWidth
                        Layout.maximumWidth: root.remoteRecordingLimitComboWidth
                        model: SettingsController.remoteRecordingLimitOptions
                        currentIndex: SettingsController.remoteRecordingLimitIndex
                        enabled: !SettingsController.settingsSaveBusy && !root.configurationWriteBusy
                            && !SettingsController.remoteSelectionBusy && !SettingsController.inputCaptureInUse
                            && !root.voiceHotkeyRuntimeBusy && !root.voiceHotkeyBusy
                        onActivated: function(index) {
                            SettingsController.setRemoteRecordingPreferences(
                                SettingsController.remoteRecordingModeIndex, index)
                            currentIndex = Qt.binding(function() {
                                return SettingsController.remoteRecordingLimitIndex
                            })
                        }
                        Accessible.name: qsTr("最长录音时间")
                    }]
                }

                InlineSettingsRow {
                    objectName: "localVoiceInputRow"
                    visible: root.localSelected
                    tokens: root.tokens
                    titleText: qsTr("文字输入")
                    showDivider: false
                    editorColumnWidth: root.modelChoiceWidth
                    editorData: [SelectionComboBox {
                        id: modelOutput
                        objectName: "modelOutput"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        enabled: root.routeEditable && !SettingsController.modelOptions.testing
                            && SettingsController.localVoiceProgress < 0
                        model: [qsTr("自动输入"), qsTr("仅显示结果")]
                        currentIndex: SettingsController.modelDisplayOnly ? 1 : 0
                        Accessible.name: qsTr("文字输入")
                        onActivated: function(index) {
                            SettingsController.setModelDisplayOnly(index === 1)
                            currentIndex = Qt.binding(() => SettingsController.modelDisplayOnly ? 1 : 0)
                        }
                    }]
                    descriptionText: SettingsController.modelDisplayOnly
                        ? qsTr("文字显示在气泡里，点「复制全文」后自行粘贴。")
                        : qsTr("录音结束时选好输入框。换了输入框或文字有多行时，结果留在气泡里。")
                    wrapDescription: true
                }
                InlineSettingsRow {
                    objectName: "voiceProgramCustomPathRow"
                    visible: !root.localSelected && root.customProgramSelected
                    tokens: root.tokens
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: qsTr("程序路径")
                    descriptionText: ""

                    editorData: [
                        CompactTextField {
                            objectName: "voiceProgramCustomPathField"
                            tokens: root.tokens
                            Layout.fillWidth: true
                            Layout.minimumWidth: 180
                            enabled: !root.voiceHotkeyBusy && !root.configurationWriteBusy
                            text: SettingsController.voiceProgramCustomPath
                            placeholderText: qsTr("选择或粘贴 .exe / .lnk 路径")
                            onEditingFinished: {
                                SettingsController.voiceProgramCustomPath = text
                                text = Qt.binding(function() { return SettingsController.voiceProgramCustomPath })
                            }
                            Accessible.name: qsTr("自定义语音程序路径")
                        }
                    ]
                        CompactButton {
                            objectName: "browseVoiceProgramButton"
                            tokens: root.tokens
                            Layout.fillWidth: true
                            text: qsTr("选择")
                            enabled: !root.voiceHotkeyBusy
                                && !root.configurationWriteBusy
                            onClicked: voiceProgramFileDialog.open()
                        }
                }

                InlineSettingsRow {
                    objectName: "voiceHotkeyRow"
                    visible: !root.localSelected && root.voiceProgramManaged
                    tokens: root.tokens
                    showDivider: root.customProgramSelected
                    editorColumnWidth: root.voiceHotkeyEditorWidth
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    titleText: root.chatterflySelected ? qsTr("键盘对照") : qsTr("语音按键")
                    descriptionText: root.voiceHotkeyCaptureError.length > 0
                        ? root.voiceHotkeyCaptureError
                        : root.voiceHotkeyNeedsSetup
                        ? qsTr("请刷新或手动录入")
                        : root.wetypeSelected
                        ? qsTr("刷新时会打开微信设置")
                        : root.doubaoSelected
                        ? SettingsController.remoteRecordingModeIndex === 1
                            ? qsTr("自动读取开关型快捷键")
                            : qsTr("自动读取按住型快捷键")
                        : root.sogouSelected
                        ? qsTr("自动读取%1快捷键").arg(root.voiceHotkeyModeLabel)
                        : root.chatterflySelected
                        ? qsTr("遥控器无需快捷键")
                        : qsTr("请录入按住型快捷键")
                    stateText: root.voiceHotkeyRecording
                        ? SettingsController.hotkeyCaptureReady
                            ? qsTr("录入中") : qsTr("准备中")
                        : root.voiceHotkeyBusy ? qsTr("正在处理")
                            : root.voiceHotkeyCaptureError.length > 0
                                || SettingsController.voiceHotkeySaveState === "retry"
                                ? root.chatterflySelected ? qsTr("未保存") : qsTr("点击手动录入")
                                : root.emptyChatterflyReference
                                    ? qsTr("可选")
                                : root.voiceHotkeyNeedsSetup
                                    ? qsTr("待录入")
                                : SettingsController.voiceHotkeySource === "manual"
                                    ? root.chatterflySelected ? qsTr("手动保存") : qsTr("手动录入")
                                    : SettingsController.voiceHotkeySource === "auto"
                                        ? qsTr("自动识别") : qsTr("已保存")
                    stateColor: root.voiceHotkeyRecording || root.voiceHotkeyBusy
                        ? tokens.voiceAccent
                        : root.voiceHotkeyCaptureError.length > 0
                            || SettingsController.voiceHotkeySaveState === "retry"
                            || root.voiceHotkeyNeedsSetup
                            ? tokens.errorColor
                            : root.emptyChatterflyReference
                                ? tokens.textSecondary : tokens.successColor

                    editorData: [
                        Item {
                            Layout.fillWidth: true
                            Layout.minimumWidth: 130
                            implicitHeight: tokens.controlHeight

                            Rectangle {
                                anchors.fill: parent
                                anchors.rightMargin: voiceHotkeyField.rightInset
                                anchors.topMargin: root.tokens.spacingTiny
                                anchors.bottomMargin: root.tokens.spacingTiny
                                visible: !voiceHotkeyField.background.visible && voiceHotkeyField.text.length > 0
                                color: root.tokens.neutralSoft
                                radius: root.tokens.cornerRadiusControl
                            }

                            CompactTextField {
                                id: voiceHotkeyField
                                objectName: "holdVoiceHotkeyField"
                                anchors.fill: parent
                                tokens: root.tokens
                                rightPadding: root.voiceHotkeyRefreshVisible ? 34 : 7
                                readOnly: true
                                background.visible: root.voiceHotkeyRecording
                                    || SettingsController.voiceHotkeySource === "manual"
                                    || SettingsController.voiceHotkeySaveState === "processing"
                                rightInset: root.voiceHotkeyRefreshVisible
                                    ? refreshVoiceHotkeyButton.width + tokens.spacingTiny : 0
                                activeFocusOnPress: root.voiceHotkeyRecording
                                activeFocusOnTab: root.voiceHotkeyRecording
                                selectByMouse: false
                                enabled: !root.voiceHotkeyBusy
                                    && !root.configurationWriteBusy
                                    && !root.voiceProgramUnsupported
                                text: root.voiceHotkeyRecording
                                    ? SettingsController.hotkeyCaptureReady
                                        ? qsTr("请按快捷键") : qsTr("正在准备…")
                                    : SettingsController.formatHotkeyText(SettingsController.holdVoiceHotkeyText)
                                color: root.voiceHotkeyRecording
                                    ? tokens.accent : tokens.textPrimary
                                placeholderText: root.chatterflySelected ? qsTr("未设置") : qsTr("尚未录入")
                                Accessible.name: root.chatterflySelected
                                    ? qsTr("键盘快捷键，仅供对照")
                                    : qsTr("语音按键，录入%1快捷键").arg(root.voiceHotkeyModeLabel)
                                Keys.onEscapePressed: root.stopVoiceHotkeyCapture(
                                    "escape_pressed")
                                onActiveFocusChanged: {
                                    if (!activeFocus && root.voiceHotkeyRecording)
                                        root.stopVoiceHotkeyCapture("focus_lost")
                                }
                            }
                            CompactButton {
                                id: refreshVoiceHotkeyButton
                                objectName: "refreshVoiceHotkeyButton"
                                visible: root.voiceHotkeyRefreshVisible
                                anchors.right: parent.right
                                anchors.verticalCenter: parent.verticalCenter
                                width: 28
                                height: parent.height
                                tokens: root.tokens
                                flat: true
                                enabled: root.voiceHotkeyRefreshEnabled
                                Accessible.name: qsTr("重新读取语音按键")
                                onClicked: SettingsController.refreshVoiceHotkeyFromProvider()
                                contentItem: IconGlyph {
                                    tokens: root.tokens
                                    glyph: "\uE72C"
                                    glyphSize: 14
                                    color: !refreshVoiceHotkeyButton.enabled
                                        ? tokens.disabledText
                                        : refreshVoiceHotkeyButton.hovered
                                            ? tokens.accent : tokens.textSecondary
                                }
                                HoverHandler { id: refreshVoiceHotkeyHover }
                                CompactToolTip {
                                    tokens: root.tokens
                                    active: refreshVoiceHotkeyHover.hovered
                                    text: root.wetypeSelected
                                        ? SettingsController.remoteRecordingModeIndex === 1
                                            ? qsTr("打开微信设置并读取启动语音输入快捷键；失败保留原值")
                                            : qsTr("打开微信设置并读取按住说话快捷键；失败保留原值")
                                        : qsTr("重新读取输入法当前的%1快捷键").arg(root.voiceHotkeyModeLabel)
                                }
                            }
                        }
                    ]
                    CompactButton {
                        id: recordVoiceHotkeyButton
                        objectName: "recordVoiceHotkeyButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        compactMinimumWidth: tokens.buttonWidth4Chars
                        text: root.voiceHotkeyRecording
                            ? qsTr("停止") : root.chatterflySelected ? qsTr("修改对照") : qsTr("手动录入")
                        enabled: !root.voiceHotkeyBusy
                            && !root.configurationWriteBusy
                            && !root.voiceProgramUnsupported
                            && (root.voiceHotkeyRecording || !root.voiceHotkeyRuntimeBusy)
                        onClicked: root.startVoiceHotkeyCapture()
                    }
                }

                SettingsListRow {
                    objectName: "voiceProgramAutoStartRow"
                    visible: !root.localSelected && root.customProgramSelected
                    tokens: root.tokens
                    showDivider: false
                    titleText: qsTr("随遥控器服务启动")
                    descriptionText: qsTr("关闭后请自行启动语音程序")
                    CompactSwitch {
                        objectName: "voiceProgramAutoStartSwitch"
                        tokens: root.tokens
                        checked: SettingsController.voiceProgramLaunchOnBridgeStart
                        enabled: !root.voiceHotkeyBusy && !root.configurationWriteBusy
                        Accessible.name: qsTr("随遥控器服务启动语音程序")
                        onToggled: {
                            if (checked !== SettingsController.voiceProgramLaunchOnBridgeStart)
                                SettingsController.voiceProgramLaunchOnBridgeStart = checked
                        }
                    }
                }

            }

            SectionFrame {
                objectName: "nativeAppVoiceSection"
                visible: !root.localSelected
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: root.tokens.spacingMedium

                    SettingsSectionTitle {
                        objectName: "nativeAppVoiceSectionTitle"
                        tokens: root.tokens
                        Layout.fillWidth: false
                        Layout.alignment: Qt.AlignBaseline
                        text: qsTr("应用自带语音")
                    }

                    UiLabel {
                        objectName: "nativeAppVoiceNote"
                        tokens: root.tokens
                        kind: noteKind
                        color: root.tokens.textSecondary
                        Layout.fillWidth: true
                        Layout.alignment: Qt.AlignBaseline
                        Layout.rightMargin: root.tokens.spacingLarge
                        Layout.topMargin: root.tokens.spacingSmall
                        Layout.bottomMargin: root.tokens.spacingSmall
                        wrapMode: Text.Wrap
                        text: qsTr("仅支持按住型。松手后直接发送还是留在草稿，由应用决定。")
                    }
                }

                Flow {
                    objectName: "nativeAppVoiceButtons"
                    Layout.fillWidth: true
                    Layout.leftMargin: root.tokens.rowHorizontalPadding
                    Layout.rightMargin: root.tokens.rowHorizontalPadding
                    Layout.topMargin: root.tokens.spacingSmall
                    Layout.bottomMargin: root.tokens.spacingMedium
                    spacing: root.tokens.spacingSmall

                    CompactButton {
                        id: workBuddyNativeVoiceButton
                        objectName: "workBuddyNativeVoiceButton"
                        readonly property string recordingModeHint: SettingsController.remoteRecordingModeIndex === 1
                            ? qsTr("切换到按住型后生效")
                            : qsTr("按住说，松手结束")
                        tokens: root.tokens
                        text: "WorkBuddy"
                        pillShaped: true
                        highlighted: SettingsController.workBuddyNativeVoiceEnabled
                        Accessible.checkable: true
                        Accessible.checked: highlighted
                        Accessible.description: recordingModeHint
                        enabled: !root.configurationWriteBusy
                            && !root.voiceHotkeyBusy && !root.voiceHotkeyRuntimeBusy
                        onClicked: SettingsController.setWorkBuddyNativeVoiceEnabled(!highlighted)

                        CompactToolTip {
                            tokens: root.tokens
                            active: workBuddyNativeVoiceButton.hovered
                            text: workBuddyNativeVoiceButton.recordingModeHint
                        }
                    }

                    CompactButton {
                        id: doubaoChatVoiceButton
                        objectName: "doubaoChatVoiceButton"
                        readonly property string recordingModeHint: SettingsController.remoteRecordingModeIndex === 1
                            ? qsTr("切换到按住型后生效")
                            : qsTr("在豆包聊天页或小窗口按住录音，松手即发送。")
                        tokens: root.tokens
                        text: qsTr("豆包")
                        pillShaped: true
                        highlighted: SettingsController.doubaoChatVoiceEnabled
                        Accessible.checkable: true
                        Accessible.checked: highlighted
                        Accessible.description: recordingModeHint
                        enabled: !root.configurationWriteBusy
                            && !root.voiceHotkeyBusy && !root.voiceHotkeyRuntimeBusy
                        onClicked: SettingsController.setDoubaoChatVoiceEnabled(!highlighted)

                        CompactToolTip {
                            tokens: root.tokens
                            active: doubaoChatVoiceButton.hovered
                            text: doubaoChatVoiceButton.recordingModeHint
                        }
                    }

                    CompactButton {
                        id: codexNativeVoiceButton
                        objectName: "codexNativeVoiceButton"
                        readonly property string recordingModeHint: SettingsController.remoteRecordingModeIndex === 1
                            ? qsTr("切换到按住型后生效")
                            : qsTr("在 Codex 按住听写，松手后文字留在草稿。")
                        tokens: root.tokens
                        text: qsTr("Codex")
                        pillShaped: true
                        highlighted: SettingsController.codexNativeVoiceEnabled
                        Accessible.checkable: true
                        Accessible.checked: highlighted
                        Accessible.description: recordingModeHint
                        enabled: !root.configurationWriteBusy
                            && !root.voiceHotkeyBusy && !root.voiceHotkeyRuntimeBusy
                        onClicked: SettingsController.setCodexNativeVoiceEnabled(!highlighted)

                        CompactToolTip {
                            tokens: root.tokens
                            active: codexNativeVoiceButton.hovered
                            text: codexNativeVoiceButton.recordingModeHint
                        }
                    }
                }
            }

            SectionFrame {
                objectName: "voiceTestSection"
                visible: !root.localSelected
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                SettingsSectionTitle {
                    objectName: "voiceTestSectionTitle"
                    tokens: root.tokens
                    text: qsTr("测试验证")
                }

                InlineSettingsRow {
                    objectName: "soundChannelTestRow"
                    tokens: root.tokens
                    stateColumnWidth: root.settingsStateColumnWidth
                    actionColumnWidth: root.settingsActionColumnWidth
                    editorColumnVisible: DiagnosticsController.vbCableBridgeRecoveryNeeded
                    showDivider: false
                    titleText: qsTr("虚拟声卡")
                    descriptionText: DiagnosticsController.vbCableTestMessage.length > 0
                        ? DiagnosticsController.vbCableTestMessage
                        : qsTr("只检查声音通路，不验证识别结果")
                    descriptionObjectName: "soundChannelTestDescription"
                    stateText: DiagnosticsController.vbCableBridgeRecoveryNeeded
                        ? qsTr("点击“启动服务”")
                        : DiagnosticsController.vbCableTestRunning
                        ? qsTr("测试中")
                        : DiagnosticsController.vbCableTestStatus === "pass"
                            ? qsTr("正常")
                            : DiagnosticsController.vbCableTestStatus === "fail"
                                ? qsTr("检查未通过")
                            : DiagnosticsController.vbCableTestStatus === "blocked"
                                ? qsTr("未检查")
                            : DiagnosticsController.vbCableTestStatus === "timeout"
                                ? qsTr("检查超时") : qsTr("按需检查")
                    stateColor: DiagnosticsController.vbCableBridgeRecoveryNeeded
                        ? tokens.errorColor
                        : DiagnosticsController.vbCableTestRunning
                        ? tokens.voiceAccent
                        : DiagnosticsController.vbCableTestStatus === "pass"
                            ? tokens.successColor
                            : DiagnosticsController.vbCableTestStatus === "fail"
                                ? tokens.errorColor : tokens.disabledText

                    editorData: [
                        CompactButton {
                            objectName: "recoverBridgeButton"
                            visible: DiagnosticsController.vbCableBridgeRecoveryNeeded
                            tokens: root.tokens
                            compactMinimumWidth: tokens.buttonWidth4Chars
                            text: qsTr("启动服务")
                            highlighted: true
                            enabled: !root.configurationWriteBusy
                                && !root.voiceHotkeyBusy
                            onClicked: SettingsController.startBridge()
                        }
                    ]
                    CompactButton {
                        id: testVbCableChannelButton
                        objectName: "testVbCableChannelButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        text: DiagnosticsController.vbCableTestRunning
                            ? qsTr("检查中…") : qsTr("检查虚拟声卡")
                        enabled: !DiagnosticsController.isRefreshing
                            && !root.configurationWriteBusy
                            && !root.voiceHotkeyBusy
                        onClicked: SettingsController.bridgeRunning
                            ? bridgeTestConfirmDialog.open()
                            : DiagnosticsController.testVbCableChannel()
                        KeyNavigation.tab: root.tabTarget
                    }
                }

            }

            UiLabel {
                objectName: "holdRecordingNote"
                visible: !root.localSelected && !root.chatterflySelected
                tokens: root.tokens
                kind: noteKind
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                text: qsTr("按住型录音期间，语音快捷键会保持按下。请避免同时操作其他按键/鼠标操作。设置快捷键时，请留意与常用操作的冲突。")
            }

            Item { Layout.preferredHeight: tokens.pageVerticalPadding }
        }
    }

    TapHandler {
        parent: voiceScroll.contentItem
        objectName: "voiceHotkeyOutsideTapHandler"
        enabled: root.voiceHotkeyRecording
        acceptedButtons: Qt.AllButtons
        onTapped: function(eventPoint, button) {
            const fieldPoint = voiceHotkeyField.mapFromItem(
                voiceScroll.contentItem,
                eventPoint.position.x,
                eventPoint.position.y
            )
            const insideField = fieldPoint.x >= 0
                && fieldPoint.y >= 0
                && fieldPoint.x < voiceHotkeyField.width
                && fieldPoint.y < voiceHotkeyField.height
            if (!insideField)
                root.stopVoiceHotkeyCapture()
        }
    }
}
