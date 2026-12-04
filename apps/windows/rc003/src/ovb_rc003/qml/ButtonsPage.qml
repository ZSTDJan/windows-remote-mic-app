// "按键" tab: an RC003 product-photo reference with a selected-button marker
// sits beside the existing one-row-per-button mapping matrix. Mapping selection
// and editing remain owned by the matrix and real-key detection.
// SettingsController/ButtonMappingModel are QML singletons - see main.qml.
import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Effects
import QtQuick.Dialogs
import OvbRc003Settings 1.0

Item {
    id: root
    property var tokens
    MappingPresetsDialog { id: mappingPresetsDialog; tokens: root.tokens }
    readonly property var leftButtonIds: SettingsController.isRc003Device
        ? ["power", "up", "left", "back", "home", "menu"]
        : ["up", "left", "down", "back", "home", "youtube", "power"]
    readonly property real mappingCardGap: 2
    readonly property real mappingBoardGap: 6
    readonly property real mappingPhotoColumnWidth: 114
    // GridLayout rounds child widths to whole logical pixels. Keep both
    // columns integral so the rightmost card cannot grow past the clip.
    readonly property int mappingCardColumnWidth: Math.floor(
        (mappingList.width - mappingPhotoColumnWidth - mappingBoardGap * 2) / 2
    )
    readonly property real mappingKeyLabelWidth: 56
    property bool connectorRepaintQueued: false
    property var backTabTarget: null
    property var tabTarget: null
    readonly property var firstFocusItem: SettingsController.configurationReadOnly
        ? manageMappingPresetsButton : rc003DeviceButton
    readonly property var lastFocusItem: manageMappingPresetsButton.enabled
        ? manageMappingPresetsButton : restoreMappingDefaultsButton
    readonly property bool hasPendingEditorDraft:
        actionEditor.visible && actionEditor.draftDirty

    function commitPendingEditorDraft() {
        if (!actionEditor.visible)
            return true
        return actionEditor.saveDraft()
    }

    function discardPendingEditorDraft() {
        if (actionEditor.visible)
            actionEditor.close()
    }

    function settleInputUiAfterStop() {
        if (shortcutRecorder.visible && !SettingsController.hotkeyCaptureActive)
            shortcutRecorder.finishClose()
    }

    function prepareForLifecyclePrompt() {
        if (!shortcutRecorder.visible)
            return true
        return shortcutRecorder.requestClose()
    }

    onWidthChanged: scheduleConnectorRepaint()
    onHeightChanged: scheduleConnectorRepaint()
    Component.onCompleted: scheduleConnectorRepaint()

    function scheduleConnectorRepaint() {
        if (connectorRepaintQueued)
            return
        connectorRepaintQueued = true
        Qt.callLater(function() {
            connectorRepaintQueued = false
            mappingLines.requestPaint()
            activeMappingLine.requestPaint()
        })
    }

    function isLeftButton(buttonId) {
        return leftButtonIds.indexOf(buttonId) >= 0
    }

    function visualRow(buttonId) {
        if (!SettingsController.isRc003Device) {
            const chromeRows = {
                "up": 0, "left": 1, "down": 2,
                "ok": 0, "right": 1, "volume_up": 2, "volume_down": 3,
                "back": 3, "mic": 4, "home": 4, "volume_mute": 5,
                "youtube": 5, "netflix": 6, "power": 6, "input_source": 7
            }
            return chromeRows[buttonId]
        }
        const rows = {
            "power": 0, "up": 1, "left": 2, "back": 3, "home": 4, "menu": 5,
            "mic": 0, "right": 1, "ok": 2, "down": 3,
            "volume_up": 4, "volume_down": 5, "tv": 6
        }
        return rows[buttonId]
    }

    function connectorControlRadius(startX, endX) {
        const span = Math.abs(endX - startX)
        const preferred = Math.max(12, Math.min(72, span * 0.56))
        return Math.min(preferred, span * 0.48)
    }

    function connectorStrokeColor(active) {
        if (active)
            return tokens.accent
        return tokens.borderStrong
    }

    function connectorRoute(card, hotspot, coordinateItem) {
        if (!card || !hotspot)
            return null

        const leftSide = root.isLeftButton(hotspot.buttonId)
        const start = card.mapToItem(
            coordinateItem,
            leftSide ? card.width : 0,
            card.height / 2
        )
        const center = hotspot.mapToItem(
            coordinateItem,
            hotspot.width / 2,
            hotspot.height / 2
        )
        // Chromecast connectors stop at the marker edge;
        // so neither the photo silhouette nor the line obscures the key symbol.
        const endX = center.x + (SettingsController.isRc003Device || hotspot.buttonId === "ok" ? 0
            : (leftSide ? -1 : 1) * hotspot.width / 2)
        const endY = center.y - (!SettingsController.isRc003Device && hotspot.buttonId === "ok"
            ? hotspot.height / 2 : 0)
        const direction = leftSide ? 1 : -1
        // Both profiles use one uninterrupted cubic over the full endpoint
        // span, with horizontal tangents. Do not squeeze its bend into a gutter.
        const controlRadius = root.connectorControlRadius(start.x, endX)
        const control1X = start.x + direction * controlRadius
        const control1Y = start.y
        const control2X = endX - direction * controlRadius
        const control2Y = endY
        return {
            startX: start.x,
            startY: start.y,
            control1X: control1X,
            control1Y: control1Y,
            control2X: control2X,
            control2Y: control2Y,
            endX: endX,
            endY: endY
        }
    }

    function paintConnectors(canvas, activeOnly) {
        const ctx = canvas.getContext("2d")
        ctx.reset()
        for (let i = 0; i < ButtonMappingModel.rowCount(); i++) {
            const leftCard = leftCardRepeater.itemAt(i)
            const rightCard = rightCardRepeater.itemAt(i)
            const hotspot = photoHotspotRepeater.itemAt(i)
            const buttonId = hotspot ? hotspot.buttonId : ""
            const active = SettingsController.selectedButtonId === buttonId
            if (active !== activeOnly)
                continue
            const card = root.isLeftButton(buttonId) ? leftCard : rightCard
            if (!card || !hotspot || !card.visible || !hotspot.visible)
                continue
            const route = root.connectorRoute(card, hotspot, canvas)
            if (!route)
                continue
            ctx.beginPath()
            ctx.lineCap = "round"
            ctx.lineJoin = "round"
            ctx.moveTo(route.startX, route.startY)
            ctx.bezierCurveTo(
                route.control1X,
                route.control1Y,
                route.control2X,
                route.control2Y,
                route.endX,
                route.endY
            )
            ctx.strokeStyle = root.connectorStrokeColor(active)
            ctx.lineWidth = active ? 2.2 : 1.25
            ctx.stroke()
        }
    }

    function shortButtonName(buttonId) {
        const names = {
            "power": qsTr("电源"), "up": qsTr("上"), "left": qsTr("左"),
            "back": qsTr("返回"), "home": qsTr("主页"), "menu": qsTr("菜单"),
            "mic": qsTr("语音"), "right": qsTr("右"), "ok": qsTr("确定"),
            "down": qsTr("下"), "volume_up": "+", "volume_down": "-", "tv": "TV"
        }
        const chromeNames = { "volume_mute": qsTr("静音"), "youtube": "YouTube",
            "netflix": "Netflix", "input_source": qsTr("输入源") }
        return names[buttonId] || chromeNames[buttonId] || buttonId
    }

    function openShortcutRecorder(buttonId, rowIndex, trigger, targetEditor) {
        shortcutRecorder.buttonId = buttonId
        shortcutRecorder.rowIndex = rowIndex
        shortcutRecorder.trigger = trigger || "single_click"
        shortcutRecorder.targetEditor = targetEditor || null
        shortcutRecorder.previewText = qsTr("请按下希望遥控器发送的键盘快捷键")
        shortcutRecorder.open()
    }

    Timer {
        interval: 100
        repeat: true
        running: SettingsController.keyDetectionActive
        onTriggered: SettingsController.pollKeyDetectionBridge()
    }

    Connections {
        target: ButtonMappingModel
        function onDataChanged() {
            root.scheduleConnectorRepaint()
        }
    }

    Dialog {
        id: restoreMappingDefaultsDialog
        objectName: "restoreMappingDefaultsDialog"
        title: qsTr("恢复内置默认？")
        modal: true
        anchors.centerIn: parent
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: SettingsController.restoreMappingDefaults()

        UiLabel {
            tokens: root.tokens
            kind: bodyKind
            width: 340
            wrapMode: Text.WordWrap
            text: qsTr("这会把当前遥控器的 %1 个按键恢复为内置映射，并立即自动保存。另一台的设置不变。")
                .arg(SettingsController.isRc003Device ? 13 : 15)
        }
    }


    Dialog {
        id: shortcutRecorder
        objectName: "shortcutRecorderDialog"
        modal: true
        popupType: Popup.Item
        anchors.centerIn: parent
        width: Math.min(430, root.width - 28)
        readonly property string headerText: qsTr("录入快捷键")
        title: headerText
        standardButtons: Dialog.NoButton
        leftPadding: 14
        rightPadding: 14
        topPadding: 0
        bottomPadding: 11
        leftInset: 0
        rightInset: 0
        topInset: 0
        bottomInset: 0
        closePolicy: Popup.NoAutoClose
        property string buttonId: ""
        property int rowIndex: -1
        property string trigger: "single_click"
        property string previewText: ""
        property var targetEditor: null
        property bool pendingClose: false
        property string pendingChord: ""
        property string inputMode: "capture"
        property string manualErrorText: ""

        function beginCapture() {
            previewText = qsTr("请按下希望遥控器发送的键盘快捷键")
            captureArea.forceActiveFocus()
            const promptBeforeStart = previewText
            if (!SettingsController.startMappingHotkeyCapture()
                    && previewText === promptBeforeStart) {
                previewText = qsTr("无法开始录入，请结束其它按键操作后重试")
            }
        }

        function selectCaptureMode() {
            if (inputMode === "capture")
                return
            inputMode = "capture"
            manualErrorText = ""
            beginCapture()
        }

        function selectManualMode() {
            if (inputMode === "manual")
                return
            if (SettingsController.hotkeyCaptureActive
                    && !SettingsController.stopHotkeyCapture()) {
                previewText = qsTr("无法停止快捷键录入，请重试")
                return
            }
            inputMode = "manual"
            manualErrorText = ""
            Qt.callLater(function() {
                if (!SettingsController.hotkeyCaptureActive)
                    manualShortcutField.forceActiveFocus()
            })
        }

        function commitManualShortcut() {
            const result = SettingsController.normalizeMappingHotkeyText(
                manualShortcutField.text
            )
            if (!result || !result.ok) {
                manualErrorText = result && result.message
                    ? result.message : qsTr("快捷键格式无效")
                manualShortcutField.forceActiveFocus()
                return
            }
            manualErrorText = ""
            commitShortcut(result.text)
        }

        function commitShortcut(chord) {
            const result = SettingsController.normalizeMappingHotkeyText(chord)
            if (!result.ok) {
                pendingChord = ""
                selectManualMode()
                manualShortcutField.text = SettingsController.formatHotkeyText(chord)
                manualErrorText = result.message
                return
            }
            previewText = SettingsController.formatHotkeyText(result.text)
            pendingChord = SettingsController.formatActionText(result.text)
            requestClose()
        }

        function finishClose() {
            if (pendingChord.length > 0) {
                if (targetEditor) {
                    targetEditor.setEditorValue(pendingChord)
                } else {
                    actionEditor.applyCapturedShortcut(
                        rowIndex, trigger, pendingChord
                    )
                }
            }
            pendingChord = ""
            pendingClose = false
            close()
        }

        function requestClose() {
            pendingClose = true
            if (!SettingsController.hotkeyCaptureActive) {
                finishClose()
                return true
            }
            if (!SettingsController.stopHotkeyCapture()) {
                pendingClose = false
                previewText = qsTr("无法停止快捷键录入，请重试")
                return false
            }
            if (!SettingsController.hotkeyCaptureActive)
                finishClose()
            return true
        }

        onOpened: {
            pendingClose = false
            pendingChord = ""
            inputMode = "capture"
            manualErrorText = ""
            manualShortcutField.text = ""
            beginCapture()
        }

        onClosed: {
            if (SettingsController.hotkeyCaptureActive)
                SettingsController.stopHotkeyCapture()
            targetEditor = null
            pendingClose = false
            pendingChord = ""
            manualErrorText = ""
        }

        background: Rectangle {
            radius: tokens.cornerRadiusLarge
            color: tokens.surface
            border.width: tokens.hairlineWidth
            border.color: tokens.border
        }

        header: Item {
            width: shortcutRecorder.width
            implicitHeight: 38

            UiLabel {
                anchors.left: parent.left
                anchors.leftMargin: 14
                anchors.verticalCenter: parent.verticalCenter
                tokens: root.tokens
                kind: sectionTitleKind
                text: shortcutRecorder.headerText
                font.weight: Font.Medium
            }

            DialogCloseButton {
                id: shortcutRecorderCloseButton
                objectName: "shortcutRecorderCloseButton"
                tokens: root.tokens
                anchors.right: parent.right
                anchors.rightMargin: 7
                anchors.verticalCenter: parent.verticalCenter
                onCloseRequested: shortcutRecorder.requestClose()
            }
        }

        Connections {
            target: SettingsController
            function onHotkeyCaptured(chord) {
                if (shortcutRecorder.visible
                        && shortcutRecorder.inputMode === "capture")
                    shortcutRecorder.commitShortcut(chord)
            }
            function onHotkeyCaptureError(message) {
                if (shortcutRecorder.visible
                        && shortcutRecorder.inputMode === "capture") {
                    shortcutRecorder.previewText = message
                    shortcutRecorder.pendingClose = false
                }
            }
            function onHotkeyCaptureActiveChanged() {
                if (shortcutRecorder.visible
                        && shortcutRecorder.pendingClose
                        && !SettingsController.hotkeyCaptureActive) {
                    shortcutRecorder.finishClose()
                } else if (shortcutRecorder.visible
                        && shortcutRecorder.inputMode === "manual"
                        && !SettingsController.hotkeyCaptureActive) {
                    Qt.callLater(function() {
                        manualShortcutField.forceActiveFocus()
                    })
                }
            }
        }

        contentItem: FocusScope {
            id: captureArea
            implicitHeight: 164
            focus: true
            Keys.onEscapePressed: shortcutRecorder.requestClose()

            ColumnLayout {
                anchors.fill: parent
                spacing: tokens.spacingMedium

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 0

                    CompactButton {
                        id: captureModeButton
                        objectName: "shortcutRecorderCaptureModeButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        checkable: true
                        checked: shortcutRecorder.inputMode === "capture"
                        highlighted: checked
                        enabled: shortcutRecorder.inputMode === "capture"
                            || !SettingsController.hotkeyCaptureActive
                        text: qsTr("按键录入")
                        onClicked: shortcutRecorder.selectCaptureMode()
                    }
                    CompactButton {
                        id: manualModeButton
                        objectName: "shortcutRecorderManualModeButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        checkable: true
                        checked: shortcutRecorder.inputMode === "manual"
                        highlighted: checked
                        text: qsTr("手动输入")
                        onClicked: shortcutRecorder.selectManualMode()
                    }
                }

                ColumnLayout {
                    visible: shortcutRecorder.inputMode === "capture"
                    Layout.fillWidth: true
                    spacing: tokens.spacingSmall

                    UiLabel {
                        tokens: root.tokens
                        kind: sectionTitleKind
                        Layout.fillWidth: true
                        horizontalAlignment: Text.AlignHCenter
                        text: shortcutRecorder.previewText
                        color: tokens.accent
                    }
                    UiLabel {
                        tokens: root.tokens
                        kind: noteKind
                        Layout.fillWidth: true
                        horizontalAlignment: Text.AlignHCenter
                        text: qsTr("按下要发送的单键或组合键")
                        elide: Text.ElideRight
                    }
                }

                ColumnLayout {
                    visible: shortcutRecorder.inputMode === "manual"
                    Layout.fillWidth: true
                    spacing: tokens.spacingTiny

                    CompactTextField {
                        id: manualShortcutField
                        objectName: "shortcutRecorderManualField"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        enabled: !SettingsController.hotkeyCaptureActive
                        placeholderText: qsTr("例如 Ctrl+[、Win+L 或 左 Ctrl+←")
                        selectByMouse: true
                        onTextChanged: shortcutRecorder.manualErrorText = ""
                        onAccepted: shortcutRecorder.commitManualShortcut()
                        Accessible.name: qsTr("手动输入快捷键")
                    }
                    UiLabel {
                        tokens: root.tokens
                        kind: noteKind
                        Layout.fillWidth: true
                        wrapMode: Text.WordWrap
                        text: shortcutRecorder.manualErrorText.length > 0
                            ? shortcutRecorder.manualErrorText
                            : qsTr("可直接修改键名；用 + 连接，确认时检查；单独 Win 按左 Win 发送")
                        color: shortcutRecorder.manualErrorText.length > 0
                            ? tokens.errorColor : tokens.textSecondary
                    }
                }

                RowLayout {
                    Layout.fillWidth: true
                    Item { Layout.fillWidth: true }
                    CompactButton {
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth2Chars
                        text: qsTr("取消")
                        onClicked: shortcutRecorder.requestClose()
                    }
                    CompactButton {
                        objectName: "shortcutRecorderManualConfirmButton"
                        tokens: root.tokens
                        visible: shortcutRecorder.inputMode === "manual"
                        enabled: manualShortcutField.text.trim().length > 0
                            && !SettingsController.hotkeyCaptureActive
                        compactMinimumWidth: tokens.buttonWidth2Chars
                        text: qsTr("确定")
                        highlighted: true
                        onClicked: shortcutRecorder.commitManualShortcut()
                    }
                }
            }
        }
    }

    component EditorActionCombo: ComboBox {
        id: editorCombo
        property var tokens

        function groupHeaderHeightAt(optionIndex) {
            const title = SettingsController.actionOptionGroupTitle(String(model[optionIndex]))
            const starts = title.length > 0 && (optionIndex === 0
                || title !== SettingsController.actionOptionGroupTitle(String(model[optionIndex - 1])))
            return starts ? Math.ceil(tokens.fontSizeTiny) + tokens.spacingMedium : 0
        }

        readonly property real optionsHeight: {
            let total = 0
            for (let i = 0; i < model.length; ++i)
                total += tokens.controlHeight + groupHeaderHeightAt(i)
            return total
        }

        // Grouped rows have different heights. Use their exact sum so the
        // platform popup does not resize from ListView's changing estimate.
        Binding {
            target: editorCombo.popup.contentItem
            property: "implicitHeight"
            value: editorCombo.optionsHeight
        }

        function setEditorValue(value) {
            const display = SettingsController.formatActionText(value)
            currentIndex = -1
            for (let i = 0; i < model.length; ++i) {
                if (SettingsController.formatActionText(String(model[i])) === display) {
                    currentIndex = i
                    break
                }
            }
            editText = display
        }

        editable: editText.trim() !== SettingsController.textActionLabel
            && editText.trim() !== SettingsController.programActionLabel
        displayText: editText
        onAccepted: actionEditor.validationRequested = true
        selectTextByMouse: true
        implicitHeight: tokens.controlHeight
        leftPadding: 7
        rightPadding: 22
        font.family: tokens.fontFamily
        font.pixelSize: tokens.fontSizeControl

        indicator: DropDownIndicator {
            x: editorCombo.width - width - 7
            y: (editorCombo.height - height) / 2
            indicatorColor: editorCombo.enabled
                ? tokens.textSecondary : tokens.disabledText
        }

        background: Rectangle {
            radius: tokens.cornerRadiusControl
            color: tokens.fieldBackground
            border.width: tokens.hairlineWidth
            border.color: editorCombo.activeFocus ? tokens.accent : tokens.border
        }

        delegate: ItemDelegate {
            id: optionDelegate
            readonly property string groupTitle:
                SettingsController.actionOptionGroupTitle(String(modelData))
            readonly property int groupHeaderHeight: editorCombo.groupHeaderHeightAt(index)
            readonly property bool startsGroup: groupHeaderHeight > 0
            objectName: editorCombo.objectName + "_option_" + index
            width: ListView.view ? ListView.view.width : editorCombo.width
            height: tokens.controlHeight + groupHeaderHeight
            topPadding: groupHeaderHeight
            bottomPadding: 0
            leftPadding: 7
            rightPadding: 7
            highlighted: editorCombo.highlightedIndex === index
            contentItem: Label {
                text: SettingsController.formatActionText(String(modelData))
                color: tokens.textPrimary
                font.family: tokens.fontFamily
                font.pixelSize: tokens.fontSizeControl
                font.weight: index === editorCombo.currentIndex
                    ? Font.DemiBold : Font.Normal
                verticalAlignment: Text.AlignVCenter
                elide: Text.ElideRight
            }
            background: Item {
                Rectangle {
                    visible: optionDelegate.startsGroup
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    height: tokens.hairlineWidth
                    color: tokens.border
                }
                Label {
                    visible: optionDelegate.startsGroup
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.top: parent.top
                    anchors.leftMargin: 7
                    anchors.rightMargin: 7
                    anchors.topMargin: 1
                    height: optionDelegate.groupHeaderHeight - 1
                    text: optionDelegate.groupTitle
                    color: tokens.textSecondary
                    font.family: tokens.fontFamily
                    font.pixelSize: tokens.fontSizeTiny
                    font.weight: Font.Medium
                    verticalAlignment: Text.AlignVCenter
                    elide: Text.ElideRight
                }
                Rectangle {
                    anchors.left: parent.left
                    anchors.right: parent.right
                    anchors.bottom: parent.bottom
                    height: tokens.controlHeight
                    color: optionDelegate.highlighted
                    ? tokens.accentSoft : tokens.surface
                }
            }
            MouseArea {
                visible: optionDelegate.startsGroup
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.top: parent.top
                height: optionDelegate.groupHeaderHeight
                acceptedButtons: Qt.LeftButton
            }
            Accessible.name: SettingsController.formatActionText(String(modelData))
        }
    }

    component ProgramPathEditor: ColumnLayout {
        id: programEditor
        property var tokens
        property alias text: pathField.text
        property string accessibleLabel
        spacing: tokens.spacingSmall
        RowLayout {
            Layout.fillWidth: true
            spacing: programEditor.tokens.spacingSmall
            UiLabel {
                objectName: programEditor.objectName + "Label"
                tokens: programEditor.tokens
                kind: noteKind
                text: qsTr("程序路径")
            }
            CompactTextField {
                id: pathField
                objectName: programEditor.objectName + "Field"
                tokens: programEditor.tokens
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                placeholderText: qsTr("填写完整的 .exe 路径")
                Accessible.name: programEditor.accessibleLabel
                color: activeFocus ? tokens.textPrimary : "transparent"
                onTextChanged: actionEditor.validationRequested = false
                Label {
                    objectName: programEditor.objectName + "Preview"
                    anchors.fill: parent
                    anchors.leftMargin: pathField.leftPadding
                    anchors.rightMargin: pathField.rightPadding
                    text: pathField.text
                    textFormat: Text.PlainText
                    font: pathField.font
                    color: programEditor.tokens.textPrimary
                    elide: Text.ElideLeft
                    verticalAlignment: Text.AlignVCenter
                    visible: !pathField.activeFocus && pathField.text.length > 0
                }
            }
            CompactButton {
                objectName: programEditor.objectName + "Browse"
                tokens: programEditor.tokens
                compactMinimumWidth: programEditor.tokens.buttonWidth2Chars
                text: qsTr("浏览…")
                Accessible.name: programEditor.accessibleLabel + qsTr("浏览")
                onClicked: {
                    programFileDialog.targetEditor = programEditor
                    programFileDialog.open()
                }
            }
        }
        UiLabel {
            tokens: programEditor.tokens
            kind: noteKind
            Layout.fillWidth: true
            wrapMode: Text.WordWrap
            text: qsTr("只填写程序路径。程序移动后请重新选择。")
        }
    }

    FileDialog {
        id: programFileDialog
        objectName: "mappingProgramFileDialog"
        property var targetEditor: null
        title: qsTr("选择要打开的程序")
        fileMode: FileDialog.OpenFile
        nameFilters: [qsTr("应用程序 (*.exe)")]
        onAccepted: {
            if (targetEditor && actionEditor.visible)
                targetEditor.text = SettingsController.programPathFromFileUrl(String(selectedFile))
            targetEditor = null
        }
        onRejected: targetEditor = null
    }

    component PresetTextEditor: Rectangle {
        id: presetEditor
        property var tokens
        property alias text: contentField.text
        property string inputMode: "typing"
        property string accessibleLabel
        onInputModeChanged: actionEditor.validationRequested = false

        implicitHeight: textLayout.implicitHeight + 2 * inset
        readonly property real inset: presetEditor.tokens.spacingSmall
        radius: presetEditor.tokens.cornerRadiusControl
        color: presetEditor.tokens.fieldBackground
        border.width: presetEditor.tokens.hairlineWidth
        border.color: contentField.activeFocus ? presetEditor.tokens.accent : presetEditor.tokens.border

        ColumnLayout {
            id: textLayout
            anchors.fill: parent
            anchors.margins: presetEditor.inset
            anchors.bottomMargin: presetEditor.tokens.spacingTiny
            spacing: presetEditor.tokens.spacingSmall
            ScrollView {
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.preferredHeight: presetEditor.tokens.controlHeight * 2
                clip: true
                ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

                TextArea {
                    id: contentField
                    objectName: presetEditor.objectName + "Field"
                    textFormat: TextEdit.PlainText
                    wrapMode: TextEdit.Wrap
                    selectByMouse: true
                    padding: 0
                    color: presetEditor.tokens.textPrimary
                    placeholderTextColor: presetEditor.tokens.disabledText
                    selectionColor: presetEditor.tokens.accent
                    selectedTextColor: presetEditor.tokens.accentText
                    font.family: presetEditor.tokens.fontFamily
                    font.pixelSize: presetEditor.tokens.fontSizeControl
                    placeholderText: qsTr("填写要输入的文字")
                    Accessible.name: presetEditor.accessibleLabel
                    onTextChanged: actionEditor.validationRequested = false
                    background: null
                }
            }
            RowLayout {
                Layout.fillWidth: true
                spacing: presetEditor.tokens.spacingMedium
                CheckBox {
                    objectName: presetEditor.objectName + "Paste"
                    text: qsTr("剪贴板粘贴")
                    leftPadding: 0
                    font.family: presetEditor.tokens.fontFamily
                    font.pixelSize: presetEditor.tokens.fontSizeControl
                    indicator.width: font.pixelSize
                    indicator.height: font.pixelSize
                    Accessible.role: Accessible.RadioButton
                    checked: presetEditor.inputMode === "paste"
                    nextCheckState: function() { return Qt.Checked }
                    onClicked: presetEditor.inputMode = "paste"
                }
                CheckBox {
                    objectName: presetEditor.objectName + "Typing"
                    text: qsTr("模拟键入")
                    leftPadding: 0
                    font.family: presetEditor.tokens.fontFamily
                    font.pixelSize: presetEditor.tokens.fontSizeControl
                    indicator.width: font.pixelSize
                    indicator.height: font.pixelSize
                    Accessible.role: Accessible.RadioButton
                    checked: presetEditor.inputMode === "typing"
                    nextCheckState: function() { return Qt.Checked }
                    onClicked: presetEditor.inputMode = "typing"
                }
                UiLabel {
                    id: typingHint
                    objectName: presetEditor.objectName + "Hint"
                    tokens: presetEditor.tokens
                    kind: noteKind
                    Layout.fillWidth: true
                    wrapMode: Text.WordWrap
                    visible: presetEditor.inputMode === "typing"
                    text: qsTr("仅支持单行，保留剪贴板")
                }
                Item {
                    Layout.fillWidth: true
                    visible: !typingHint.visible
                }
            }
        }
    }

    Dialog {
        id: actionEditor
        objectName: "actionEditorDialog"
        modal: true
        popupType: Popup.Item
        anchors.centerIn: parent
        width: Math.min(430, root.width - tokens.spacingLarge * 2)
        height: Math.min(implicitHeight, root.height - tokens.spacingLarge * 2)
        readonly property string headerText: buttonName.length > 0
            ? qsTr("编辑：") + buttonName
            : qsTr("编辑")
        title: headerText
        standardButtons: Dialog.NoButton
        leftPadding: 14
        rightPadding: 14
        topPadding: 0
        bottomPadding: 11
        leftInset: 0
        rightInset: 0
        topInset: 0
        bottomInset: 0
        closePolicy: Popup.CloseOnEscape

        onOpened: editorScroll.contentItem.contentY = editorScroll.contentItem.originY

        background: Rectangle {
            radius: tokens.cornerRadiusLarge
            color: tokens.surface
            border.width: tokens.hairlineWidth
            border.color: tokens.border
        }

        header: Item {
            width: actionEditor.width
            implicitHeight: 34

            UiLabel {
                anchors.left: parent.left
                anchors.leftMargin: 14
                anchors.verticalCenter: parent.verticalCenter
                tokens: root.tokens
                kind: sectionTitleKind
                text: actionEditor.headerText
                font.pixelSize: tokens.fontSizeTitle
                font.weight: Font.Medium
            }

            DialogCloseButton {
                id: actionEditorCloseButton
                objectName: "actionEditorCloseButton"
                tokens: root.tokens
                anchors.right: parent.right
                anchors.rightMargin: 7
                anchors.verticalCenter: parent.verticalCenter
                onCloseRequested: actionEditor.close()
            }
        }

        property int rowIndex: -1
        property string buttonId: ""
        property string buttonName: ""
        property string primaryText: ""
        property string doubleText: "未设置"
        property string longText: "未设置"
        property string primaryNote: ""
        property string doubleNote: ""
        property string longNote: ""
        property string originalPrimaryText: ""
        property string originalDoubleText: "未设置"
        property string originalLongText: "未设置"
        property string originalPrimaryNote: ""
        property string originalDoubleNote: ""
        property string originalLongNote: ""
        property string originalPrimaryContent: ""
        property string originalDoubleContent: ""
        property string originalLongContent: ""
        property var originalTextContents: ({})
        property var originalTextModes: ({})
        property string originalPrimaryPath: ""
        property string originalDoublePath: ""
        property string originalLongPath: ""
        readonly property bool primaryIsText: primaryText.trim() === SettingsController.textActionLabel
        readonly property bool primaryIsProgram: primaryText.trim() === SettingsController.programActionLabel
        readonly property bool doubleIsText: doubleText.trim() === SettingsController.textActionLabel
        readonly property bool doubleIsProgram: doubleText.trim() === SettingsController.programActionLabel
        readonly property bool longIsText: longText.trim() === SettingsController.textActionLabel
        readonly property bool longIsProgram: longText.trim() === SettingsController.programActionLabel
        property bool syncing: false
        property bool validationRequested: false
        onPrimaryTextChanged: validationRequested = false
        onDoubleTextChanged: validationRequested = false
        onLongTextChanged: validationRequested = false
        readonly property string normalizedPrimaryText: primaryText.trim()
        readonly property bool primaryIsVoice:
            normalizedPrimaryText === "按住说话"
            || normalizedPrimaryText.indexOf("已停用：旧语音配置") === 0
        readonly property string primaryValidationError: rowIndex >= 0
            ? SettingsController.buttonActionValidationMessage(
                buttonId, "single_click", primaryText, primaryContent.text, primaryPath.text,
                primaryContent.inputMode
            ) : ""
        readonly property string doubleValidationError: rowIndex >= 0
            ? SettingsController.buttonActionValidationMessage(
                buttonId, "double_click", doubleText, doubleContent.text, doublePath.text,
                doubleContent.inputMode
            ) : ""
        readonly property string longValidationError: rowIndex >= 0
            ? SettingsController.buttonActionValidationMessage(
                buttonId, "long_press", longText, longContent.text, longPath.text,
                longContent.inputMode
            ) : ""
        readonly property string validationError:
            primaryValidationError.length > 0 ? primaryValidationError
            : doubleValidationError.length > 0 ? doubleValidationError
            : longValidationError
        readonly property bool draftDirty:
            primaryText !== originalPrimaryText
            || doubleText !== originalDoubleText
            || longText !== originalLongText
            || primaryNote !== originalPrimaryNote
            || doubleNote !== originalDoubleNote
            || longNote !== originalLongNote
            || (primaryIsText && (primaryContent.text !== originalPrimaryContent
                || primaryContent.inputMode !== originalTextModes.single_click))
            || (primaryIsProgram && primaryPath.text !== originalPrimaryPath)
            || (doubleIsText && (doubleContent.text !== originalDoubleContent
                || doubleContent.inputMode !== originalTextModes.double_click))
            || (doubleIsProgram && doublePath.text !== originalDoublePath)
            || (longIsText && (longContent.text !== originalLongContent
                || longContent.inputMode !== originalTextModes.long_press))
            || (longIsProgram && longPath.text !== originalLongPath)

        function openForRow(rowIndexValue, buttonIdValue, buttonNameValue,
                            primaryValue, doubleValue, longValue,
                            primaryNoteValue, doubleNoteValue, longNoteValue) {
            syncing = true
            validationRequested = false
            rowIndex = rowIndexValue
            buttonId = buttonIdValue
            buttonName = buttonNameValue
            primaryText = primaryValue
            doubleText = doubleValue
            longText = longValue
            primaryNote = primaryNoteValue
            doubleNote = doubleNoteValue
            longNote = longNoteValue
            originalPrimaryText = primaryValue
            originalDoubleText = doubleValue
            originalLongText = longValue
            originalPrimaryNote = primaryNoteValue
            originalDoubleNote = doubleNoteValue
            originalLongNote = longNoteValue
            originalTextContents = {
                single_click: ButtonMappingModel.textContentAt(rowIndex, "single_click"),
                double_click: ButtonMappingModel.textContentAt(rowIndex, "double_click"),
                long_press: ButtonMappingModel.textContentAt(rowIndex, "long_press")
            }
            originalTextModes = {
                single_click: ButtonMappingModel.textInputModeAt(rowIndex, "single_click"),
                double_click: ButtonMappingModel.textInputModeAt(rowIndex, "double_click"),
                long_press: ButtonMappingModel.textInputModeAt(rowIndex, "long_press")
            }
            primaryContent.inputMode = originalTextModes.single_click
            doubleContent.inputMode = originalTextModes.double_click
            longContent.inputMode = originalTextModes.long_press
            primaryContent.text = originalTextContents.single_click
            doubleContent.text = originalTextContents.double_click
            longContent.text = originalTextContents.long_press
            // TextArea renders CRLF as LF. Compare with its initial rendering,
            // but keep the original stored content when no text was edited.
            originalPrimaryContent = primaryContent.text
            primaryPath.text = ButtonMappingModel.programPathAt(rowIndex, "single_click")
            originalPrimaryPath = primaryPath.text
            originalDoubleContent = doubleContent.text
            doublePath.text = ButtonMappingModel.programPathAt(rowIndex, "double_click")
            originalDoublePath = doublePath.text
            originalLongContent = longContent.text
            longPath.text = ButtonMappingModel.programPathAt(rowIndex, "long_press")
            originalLongPath = longPath.text
            primaryCombo.setEditorValue(primaryValue)
            doubleCombo.setEditorValue(doubleValue)
            longCombo.setEditorValue(longValue)
            primaryNoteField.text = primaryNoteValue
            doubleNoteField.text = doubleNoteValue
            longNoteField.text = longNoteValue
            syncing = false
            open()
            primaryCombo.forceActiveFocus()
        }

        function applyCapturedShortcut(targetRow, trigger, chord) {
            if (!visible || targetRow !== rowIndex)
                return
            syncing = true
            if (trigger === "single_click") {
                primaryText = chord
                primaryCombo.setEditorValue(chord)
            } else if (trigger === "double_click") {
                doubleText = chord
                doubleCombo.setEditorValue(chord)
            } else if (trigger === "long_press") {
                longText = chord
                longCombo.setEditorValue(chord)
            }
            syncing = false
        }

        function contentForSave(trigger, content, baseline) {
            return content === baseline ? originalTextContents[trigger] : content
        }

        function saveDraft() {
            validationRequested = true
            if (rowIndex < 0 || validationError.length > 0)
                return false
            ButtonMappingModel.setTextContentAt(rowIndex, "single_click", primaryIsText
                ? contentForSave("single_click", primaryContent.text, originalPrimaryContent) : "",
                primaryIsText ? primaryContent.inputMode : "")
            ButtonMappingModel.setTextContentAt(rowIndex, "double_click", doubleIsText
                ? contentForSave("double_click", doubleContent.text, originalDoubleContent) : "",
                doubleIsText ? doubleContent.inputMode : "")
            ButtonMappingModel.setTextContentAt(rowIndex, "long_press", longIsText
                ? contentForSave("long_press", longContent.text, originalLongContent) : "",
                longIsText ? longContent.inputMode : "")
            ButtonMappingModel.setProgramPathAt(rowIndex, "single_click", primaryIsProgram ? primaryPath.text : "")
            ButtonMappingModel.setProgramPathAt(rowIndex, "double_click", doubleIsProgram ? doublePath.text : "")
            ButtonMappingModel.setProgramPathAt(rowIndex, "long_press", longIsProgram ? longPath.text : "")
            ButtonMappingModel.setActionTextAt(rowIndex, primaryText)
            ButtonMappingModel.setSecondaryActionTextAt(
                rowIndex, "double_click", doubleText
            )
            ButtonMappingModel.setSecondaryActionTextAt(
                rowIndex, "long_press", longText
            )
            ButtonMappingModel.setDisplayNoteAt(
                rowIndex, "single_click", primaryNote
            )
            ButtonMappingModel.setDisplayNoteAt(
                rowIndex, "double_click", doubleNote
            )
            ButtonMappingModel.setDisplayNoteAt(
                rowIndex, "long_press", longNote
            )
            close()
            return true
        }

        onClosed: {
            programFileDialog.close()
            programFileDialog.targetEditor = null
            syncing = true
            rowIndex = -1
        }

        contentItem: ColumnLayout {
            spacing: 9

            ScrollView {
                id: editorScroll
                objectName: "actionEditorScroll"
                Layout.fillWidth: true
                Layout.fillHeight: true
                implicitHeight: editorGrid.implicitHeight
                clip: true
                ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

            GridLayout {
                id: editorGrid
                width: editorScroll.availableWidth
                Layout.fillWidth: true
                columns: 3
                columnSpacing: tokens.spacingMedium
                rowSpacing: tokens.spacingSmall

                Item {
                    Layout.preferredWidth: 34
                    Layout.minimumWidth: 34
                    Layout.maximumWidth: 34
                }
                UiLabel {
                    tokens: root.tokens
                    kind: noteKind
                    text: qsTr("映射动作")
                }
                UiLabel {
                    tokens: root.tokens
                    kind: noteKind
                    Layout.preferredWidth: 126
                    Layout.minimumWidth: 126
                    Layout.maximumWidth: 126
                    text: qsTr("备注名称")
                }

                UiLabel {
                    id: primaryGestureTitle
                    objectName: "actionEditorPrimaryTitle"
                    tokens: root.tokens
                    kind: bodyKind
                    text: qsTr("单击")
                    font.pixelSize: tokens.fontSizeControl
                    font.weight: Font.Medium
                    Layout.fillHeight: true
                    verticalAlignment: Text.AlignVCenter
                    HoverHandler { id: primaryGestureTitleHover }
                    CompactToolTip {
                        objectName: "actionEditorPrimaryHelp"
                        tokens: root.tokens
                        active: primaryGestureTitleHover.hovered
                        text: actionEditor.buttonId === "mic"
                            ? qsTr("话筒键可选按住说话、普通动作、快捷键或 Quicker URI；滚轮点按一格，按住连滚并提速；启动应用需已安装")
                            : qsTr("可选普通动作、快捷键或 Quicker URI；滚轮点按一格，按住连滚并提速；启动应用需已安装")
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    spacing: tokens.spacingSmall

                    EditorActionCombo {
                    id: primaryCombo
                    objectName: "actionEditorPrimaryCombo"
                        tokens: root.tokens
                    Layout.fillWidth: true
                    model: SettingsController.primaryActionOptionsFor(
                        actionEditor.buttonId
                    )
                    Accessible.name: actionEditor.buttonName + qsTr("单击动作")
                    onEditTextChanged: {
                            if (!actionEditor.syncing)
                            actionEditor.primaryText = editText
                    }
                    onActivated: {
                        const selectedText = SettingsController.formatActionText(currentText)
                        actionEditor.syncing = true
                        editText = selectedText
                        actionEditor.primaryText = selectedText
                        actionEditor.syncing = false
                    }
                }
                    CompactButton {
                    objectName: "actionEditorPrimaryRecordButton"
                    visible: !actionEditor.primaryIsText && !actionEditor.primaryIsProgram
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth2Chars
                    text: qsTr("录入")
                    onClicked: root.openShortcutRecorder(
                        actionEditor.buttonId, actionEditor.rowIndex,
                        "single_click", ""
                    )
                    Accessible.name: qsTr("录制单击快捷键")
                }
                }
                CompactTextField {
                    id: primaryNoteField
                    objectName: "actionEditorPrimaryNoteField"
                    tokens: root.tokens
                    Layout.preferredWidth: 126
                    Layout.minimumWidth: 126
                    Layout.maximumWidth: 126
                    placeholderText: qsTr("如：复制")
                    onTextChanged: {
                        if (!actionEditor.syncing)
                            actionEditor.primaryNote = text
                    }
                    Accessible.name: qsTr("单击备注名称")
                }

                Item { visible: actionEditor.primaryIsProgram || actionEditor.primaryIsText }

                ProgramPathEditor {
                    id: primaryPath
                    objectName: "actionEditorPrimaryPath"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.primaryIsProgram
                    enabled: true
                    accessibleLabel: qsTr("单击程序路径")
                }

                PresetTextEditor {
                    id: primaryContent
                    objectName: "actionEditorPrimaryContent"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.primaryIsText
                    accessibleLabel: qsTr("单击预设文字")
                }

                UiLabel {
                    id: doubleGestureTitle
                    objectName: "actionEditorDoubleTitle"
                    tokens: root.tokens
                    kind: bodyKind
                    text: qsTr("双击")
                    font.pixelSize: tokens.fontSizeControl
                    font.weight: Font.Medium
                    Layout.fillHeight: true
                    Layout.topMargin: tokens.spacingTiny
                    verticalAlignment: Text.AlignVCenter
                    HoverHandler { id: doubleGestureTitleHover }
                    CompactToolTip {
                        tokens: root.tokens
                        active: doubleGestureTitleHover.hovered
                        text: qsTr("会等待约 0.3 秒区分单击和双击；设置双击或长按后，此键不再支持按住连发")
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.topMargin: tokens.spacingTiny
                    spacing: tokens.spacingSmall

                    EditorActionCombo {
                    id: doubleCombo
                    objectName: "actionEditorDoubleCombo"
                        tokens: root.tokens
                    Layout.fillWidth: true
                    enabled: !actionEditor.primaryIsVoice
                    model: SettingsController.secondaryActionOptionsFor(actionEditor.buttonId)
                    Accessible.name: actionEditor.buttonName + qsTr("双击动作")
                    onEditTextChanged: {
                            if (!actionEditor.syncing)
                            actionEditor.doubleText = editText
                    }
                    onActivated: {
                        const selectedText = SettingsController.formatActionText(currentText)
                        actionEditor.syncing = true
                        editText = selectedText
                        actionEditor.doubleText = selectedText
                        actionEditor.syncing = false
                    }
                }
                    CompactButton {
                    objectName: "actionEditorDoubleRecordButton"
                    visible: !actionEditor.doubleIsText && !actionEditor.doubleIsProgram
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth2Chars
                    enabled: !actionEditor.primaryIsVoice
                    text: qsTr("录入")
                    onClicked: root.openShortcutRecorder(
                        actionEditor.buttonId, actionEditor.rowIndex,
                        "double_click", ""
                    )
                    Accessible.name: qsTr("录制双击快捷键")
                }
                }
                CompactTextField {
                    id: doubleNoteField
                    objectName: "actionEditorDoubleNoteField"
                    tokens: root.tokens
                    Layout.topMargin: tokens.spacingTiny
                    Layout.preferredWidth: 126
                    Layout.minimumWidth: 126
                    Layout.maximumWidth: 126
                    enabled: !actionEditor.primaryIsVoice
                    placeholderText: qsTr("如：复制")
                    onTextChanged: {
                        if (!actionEditor.syncing)
                            actionEditor.doubleNote = text
                    }
                    Accessible.name: qsTr("双击备注名称")
                }

                Item { visible: actionEditor.doubleIsProgram || actionEditor.doubleIsText }

                ProgramPathEditor {
                    id: doublePath
                    objectName: "actionEditorDoublePath"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.doubleIsProgram
                    enabled: !actionEditor.primaryIsVoice
                    accessibleLabel: qsTr("双击程序路径")
                }

                PresetTextEditor {
                    id: doubleContent
                    objectName: "actionEditorDoubleContent"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.doubleIsText
                    enabled: !actionEditor.primaryIsVoice
                    accessibleLabel: qsTr("双击预设文字")
                }

                UiLabel {
                    id: longGestureTitle
                    objectName: "actionEditorLongTitle"
                    tokens: root.tokens
                    kind: bodyKind
                    text: qsTr("长按")
                    font.pixelSize: tokens.fontSizeControl
                    font.weight: Font.Medium
                    Layout.fillHeight: true
                    Layout.topMargin: tokens.spacingTiny
                    verticalAlignment: Text.AlignVCenter
                    HoverHandler { id: longGestureTitleHover }
                    CompactToolTip {
                        tokens: root.tokens
                        active: longGestureTitleHover.hovered
                        text: qsTr("按住约 0.55 秒触发；鼠标长按保持到松手，其它动作触发一次；设置后不再支持按住连发")
                    }
                }
                RowLayout {
                    Layout.fillWidth: true
                    Layout.topMargin: tokens.spacingTiny
                    spacing: tokens.spacingSmall

                    EditorActionCombo {
                    id: longCombo
                    objectName: "actionEditorLongCombo"
                        tokens: root.tokens
                    Layout.fillWidth: true
                    enabled: !actionEditor.primaryIsVoice
                    model: SettingsController.longPressActionOptionsFor(actionEditor.buttonId)
                    Accessible.name: actionEditor.buttonName + qsTr("长按动作")
                    onEditTextChanged: {
                            if (!actionEditor.syncing)
                            actionEditor.longText = editText
                    }
                    onActivated: {
                        const selectedText = SettingsController.formatActionText(currentText)
                        actionEditor.syncing = true
                        editText = selectedText
                        actionEditor.longText = selectedText
                        actionEditor.syncing = false
                    }
                }
                    CompactButton {
                    objectName: "actionEditorLongRecordButton"
                    visible: !actionEditor.longIsText && !actionEditor.longIsProgram
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth2Chars
                    enabled: !actionEditor.primaryIsVoice
                    text: qsTr("录入")
                    onClicked: root.openShortcutRecorder(
                        actionEditor.buttonId, actionEditor.rowIndex,
                        "long_press", ""
                    )
                    Accessible.name: qsTr("录制长按快捷键")
                }
                }
                CompactTextField {
                    id: longNoteField
                    objectName: "actionEditorLongNoteField"
                    tokens: root.tokens
                    Layout.topMargin: tokens.spacingTiny
                    Layout.preferredWidth: 126
                    Layout.minimumWidth: 126
                    Layout.maximumWidth: 126
                    enabled: !actionEditor.primaryIsVoice
                    placeholderText: qsTr("如：复制")
                    onTextChanged: {
                        if (!actionEditor.syncing)
                            actionEditor.longNote = text
                    }
                    Accessible.name: qsTr("长按备注名称")
                }

                Item { visible: actionEditor.longIsProgram || actionEditor.longIsText }

                ProgramPathEditor {
                    id: longPath
                    objectName: "actionEditorLongPath"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.longIsProgram
                    enabled: !actionEditor.primaryIsVoice
                    accessibleLabel: qsTr("长按程序路径")
                }

                PresetTextEditor {
                    id: longContent
                    objectName: "actionEditorLongContent"
                    tokens: root.tokens
                    Layout.columnSpan: 2
                    Layout.fillWidth: true
                    visible: actionEditor.longIsText
                    enabled: !actionEditor.primaryIsVoice
                    accessibleLabel: qsTr("长按预设文字")
                }
            }
            }

            UiLabel {
                id: actionEditorValidationError
                objectName: "actionEditorValidationError"
                tokens: root.tokens
                kind: noteKind
                Layout.fillWidth: true
                visible: text.length > 0
                text: actionEditor.validationRequested ? actionEditor.validationError : ""
                color: tokens.errorColor
                wrapMode: Text.WordWrap
                Accessible.name: text
            }

            RowLayout {
                Layout.fillWidth: true
                spacing: tokens.spacingSmall
                Item { Layout.fillWidth: true }
                CompactButton {
                    objectName: "actionEditorCancelButton"
                    tokens: root.tokens
                    compactMinimumWidth: tokens.buttonWidth2Chars
                    text: qsTr("取消")
                    onClicked: actionEditor.close()
                }
                CompactButton {
                    objectName: "actionEditorSaveButton"
                    tokens: root.tokens
                    compactMinimumWidth: tokens.buttonWidth2Chars
                    text: qsTr("完成")
                    enabled: actionEditor.rowIndex >= 0
                    highlighted: true
                    onClicked: actionEditor.saveDraft()
                }
            }
        }
    }

    Item {
        id: rc003MappingLayout
        objectName: "rc003MappingLayout"
        anchors.fill: parent

        ColumnLayout {
            anchors.fill: parent
            anchors.margins: tokens.pageHorizontalPadding
            spacing: tokens.spacingSmall

            SectionFrame {
                id: mappingViewSwitcher
                objectName: "mappingViewSwitcher"
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.preferredHeight: 36
                horizontalPadding: 3
                verticalPadding: 3
                radius: tokens.cornerRadiusSmall

                RowLayout {
                    Layout.fillWidth: true
                    Layout.fillHeight: true
                    spacing: 3

                    CompactButton {
                        id: rc003DeviceButton
                        objectName: "rc003DeviceButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        Layout.preferredWidth: 1
                        text: SettingsController.deviceOptions[0]
                        highlighted: SettingsController.isRc003Device
                        subduedText: !highlighted
                        KeyNavigation.backtab: root.backTabTarget
                    }
                    CompactButton {
                        id: futureDeviceButton
                        objectName: "futureDeviceButton"
                        tokens: root.tokens
                        Layout.fillWidth: true
                        Layout.preferredWidth: 1
                        text: SettingsController.deviceOptions[1]
                        highlighted: !SettingsController.isRc003Device
                        subduedText: !highlighted
                    }
                }
            }

            SectionFrame {
                id: enhancedKeysSection
                objectName: "xiaomiEnhancedKeysSection"
                tokens: root.tokens
                visible: SettingsController.isRc003Device
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 0
                radius: tokens.cornerRadiusSmall

                SettingsListRow {
                    tokens: root.tokens
                    titleText: qsTr("增强按键")
                    descriptionText: SettingsController.xiaomiButtonDriverBusy
                        ? qsTr("正在切换按键驱动…")
                        : !SettingsController.activeRemoteKey ? qsTr("请先在设备页选择小米遥控器")
                        : !SettingsController.xiaomiButtonDriverAvailable ? qsTr("请连接遥控器后再切换")
                        : SettingsController.xiaomiEnhancedKeys ? qsTr("返回、音量加、音量减")
                        : qsTr("使用系统基础按键，开启后可自定义映射")
                    inlineDescription: true
                    showDivider: false
                    CompactSwitch {
                        objectName: "xiaomiEnhancedKeysSwitch"
                        tokens: root.tokens
                        checked: SettingsController.xiaomiEnhancedKeys
                        checkable: false
                        enabled: SettingsController.xiaomiButtonDriverAvailable
                            && !SettingsController.remoteSelectionBusy && !SettingsController.configurationReadOnly
                        Accessible.name: qsTr("增强按键")
                        Accessible.checkable: true
                        Accessible.checked: SettingsController.xiaomiEnhancedKeys
                        onClicked: SettingsController.setXiaomiEnhancedKeys(!SettingsController.xiaomiEnhancedKeys)
                    }
                }

                Timer {
                    running: SettingsController.isRc003Device && SettingsController.activePageIndex === 1
                        && SettingsController.activeRemoteKey.length > 0 && !SettingsController.xiaomiButtonDriverBusy
                    triggeredOnStart: true
                    repeat: true
                    interval: 4000
                    onTriggered: SettingsController.refreshXiaomiButtonDriver()
                }
                Connections {
                    target: SettingsController
                    function onRemoteSelectionChanged() {
                        if (SettingsController.isRc003Device)
                            SettingsController.refreshXiaomiButtonDriver()
                    }
                }
                Component.onCompleted: {
                    if (SettingsController.isRc003Device)
                        SettingsController.refreshXiaomiButtonDriver()
                }
            }

            Flickable {
                id: mappingList
                objectName: "mappingList"
                enabled: !SettingsController.configurationReadOnly
                clip: true
                contentWidth: width
                contentHeight: Math.max(height, leftSideCards.implicitHeight, rightSideCards.implicitHeight)
                flickableDirection: Flickable.VerticalFlick
                boundsBehavior: Flickable.StopAtBounds
                ScrollBar.vertical: ScrollBar {
                    objectName: "mappingScrollBar"
                    policy: ScrollBar.AsNeeded
                    // Use the page gutter, not the right-hand mapping cards.
                    // Reparent outside both the clipping Flickable and its
                    // ColumnLayout so neither can position the bar over content.
                    parent: rc003MappingLayout
                    x: mappingList.parent.x + mappingList.x + mappingList.width
                    y: mappingList.parent.y + mappingList.y
                    height: mappingList.height
                }
                Layout.fillWidth: true
                Layout.fillHeight: true
                Layout.minimumHeight: 306
                onWidthChanged: root.scheduleConnectorRepaint()
                onHeightChanged: root.scheduleConnectorRepaint()
                property int count: SettingsController.isRc003Device ? 13 : 15
                property int currentIndex: ButtonMappingModel.indexOfButton(
                    SettingsController.selectedButtonId
                )

                Canvas {
                    id: mappingLines
                    objectName: "mappingLines"
                    anchors.fill: parent
                    z: 0
                    antialiasing: true

                    onPaint: root.paintConnectors(mappingLines, false)

                    onWidthChanged: root.scheduleConnectorRepaint()
                    onHeightChanged: root.scheduleConnectorRepaint()

                    Connections {
                        target: SettingsController
                        function onSelectedButtonIdChanged() {
                            root.scheduleConnectorRepaint()
                        }
                    }
                }

                Canvas {
                    id: activeMappingLine
                    objectName: "activeMappingLine"
                    anchors.fill: parent
                    z: 2
                    antialiasing: true
                    onPaint: root.paintConnectors(activeMappingLine, true)
                    onWidthChanged: root.scheduleConnectorRepaint()
                    onHeightChanged: root.scheduleConnectorRepaint()

                    Connections {
                        target: SettingsController
                        function onSelectedButtonIdChanged() {
                            root.scheduleConnectorRepaint()
                        }
                    }
                }

                GridLayout {
                    id: leftSideCards
                    objectName: "leftMappingCards"
                    anchors.left: parent.left
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.mappingCardColumnWidth
                    columns: 1
                    rows: SettingsController.isRc003Device ? 6 : 7
                    rowSpacing: root.mappingCardGap
                    z: 3
                    onXChanged: root.scheduleConnectorRepaint()
                    onYChanged: root.scheduleConnectorRepaint()
                    onWidthChanged: root.scheduleConnectorRepaint()
                    onHeightChanged: root.scheduleConnectorRepaint()

                    Repeater {
                        id: leftCardRepeater
                        model: ButtonMappingModel
                        onItemAdded: root.scheduleConnectorRepaint()
                        delegate: MappingCard {
                            required property int index
                            required property string buttonId
                            required property string displayName
                            required property string actionText
                            required property string doubleClickText
                            required property string longPressText
                            required property string singleNote
                            required property string doubleNote
                            required property string longNote
                            required property bool isSelected

                            visible: root.isLeftButton(buttonId)
                            enabled: SettingsController.isRc003Device || buttonId !== "mic"
                            exposeObjectNames: visible
                            tokens: root.tokens
                            cardId: buttonId
                            Layout.row: root.visualRow(buttonId)
                            Layout.fillWidth: true
                            Layout.preferredHeight: visible ? implicitHeight : 0
                            buttonName: root.shortButtonName(buttonId)
                            keyLabelWidth: root.mappingKeyLabelWidth
                            singleText: !SettingsController.isRc003Device && buttonId === "mic"
                                ? SettingsController.remoteRecordingModeText : actionText
                            doubleText: doubleClickText
                            longText: longPressText
                            singleNoteText: singleNote
                            doubleNoteText: doubleNote
                            longNoteText: longNote
                            selected: isSelected
                            voiceAction: actionText.trim() === "按住说话"
                                || actionText.indexOf("已停用：旧语音配置") === 0
                            onXChanged: root.scheduleConnectorRepaint()
                            onYChanged: root.scheduleConnectorRepaint()
                            onWidthChanged: root.scheduleConnectorRepaint()
                            onHeightChanged: root.scheduleConnectorRepaint()
                            onVisibleChanged: root.scheduleConnectorRepaint()
                            Component.onCompleted: root.scheduleConnectorRepaint()
                            onClicked: {
                                SettingsController.selectButton(buttonId)
                                actionEditor.openForRow(
                                    index, buttonId, root.shortButtonName(buttonId), actionText,
                                    doubleClickText, longPressText,
                                    singleNote, doubleNote, longNote
                                )
                            }
                        }
                    }
                }

                Item {
                    id: photoSidebar
                    objectName: "photoSidebar"
                    anchors.horizontalCenter: parent.horizontalCenter
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.mappingPhotoColumnWidth
                    height: photoFrame.height + 20
                    z: 1
                    onXChanged: root.scheduleConnectorRepaint()
                    onYChanged: root.scheduleConnectorRepaint()
                    onWidthChanged: root.scheduleConnectorRepaint()
                    onHeightChanged: root.scheduleConnectorRepaint()

                    Item {
                        id: photoFrame
                        objectName: "photoFrame"
                        anchors.top: parent.top
                        anchors.horizontalCenter: parent.horizontalCenter
                        width: 86
                        // Xiaomi's 240x360 source has transparent padding:
                        // 270 renders its 337px body at ~253px, close to Google.
                        height: SettingsController.isRc003Device ? 270 : 250
                        // Keep the Xiaomi photo crop, but let Google's shadow
                        // extend beyond the image without moving its hotspots.
                        clip: SettingsController.isRc003Device
                        onXChanged: root.scheduleConnectorRepaint()
                        onYChanged: root.scheduleConnectorRepaint()
                        onWidthChanged: root.scheduleConnectorRepaint()
                        onHeightChanged: root.scheduleConnectorRepaint()

                        Image {
                            id: photoImage
                            objectName: "photoImage"
                            anchors.horizontalCenter: parent.horizontalCenter
                            anchors.verticalCenter: parent.verticalCenter
                            width: SettingsController.isRc003Device ? height * 240 / 360
                                : height * sourceSize.width / Math.max(1, sourceSize.height)
                            height: parent.height
                            source: SettingsController.photoAvailable
                                ? SettingsController.photoSource : ""
                            visible: SettingsController.photoAvailable
                            fillMode: SettingsController.isRc003Device ? Image.Stretch : Image.PreserveAspectFit
                            smooth: true
                            mipmap: true
                            layer.enabled: !SettingsController.isRc003Device
                                && SettingsController.photoAvailable
                                && GraphicsInfo.shaderType === GraphicsInfo.RhiShader
                            layer.effect: MultiEffect {
                                shadowEnabled: true
                                shadowColor: root.tokens.remotePhotoShadowColor
                                shadowBlur: 1.0
                                blurMax: root.tokens.remotePhotoShadowRadius
                                shadowHorizontalOffset: 0
                                shadowVerticalOffset: root.tokens.remotePhotoShadowOffset
                            }
                            onXChanged: root.scheduleConnectorRepaint()
                            onYChanged: root.scheduleConnectorRepaint()
                            onWidthChanged: root.scheduleConnectorRepaint()
                            onHeightChanged: root.scheduleConnectorRepaint()
                        }

                        UiLabel {
                            anchors.centerIn: parent
                            width: parent.width
                            visible: !SettingsController.photoAvailable
                            tokens: root.tokens
                            kind: noteKind
                            text: qsTr("实物图缺失")
                            horizontalAlignment: Text.AlignHCenter
                        }

                        Repeater {
                            id: photoHotspotRepeater
                            model: ButtonMappingModel
                            onItemAdded: root.scheduleConnectorRepaint()
                            delegate: Item {
                                id: photoHotspot
                                objectName: "photoHotspot_" + buttonId

                                required property int index
                                required property string buttonId
                                required property real hotspotX
                                required property real hotspotY
                                required property real hotspotWidth
                                required property real hotspotHeight
                                required property bool isSelected
                                required property bool isVoice

                                width: hotspotWidth * photoImage.paintedWidth
                                height: hotspotHeight * photoImage.paintedHeight
                                x: photoImage.x
                                    + (photoImage.width - photoImage.paintedWidth) / 2
                                    + hotspotX * photoImage.paintedWidth
                                    - width / 2
                                y: photoImage.y
                                    + (photoImage.height - photoImage.paintedHeight) / 2
                                    + hotspotY * photoImage.paintedHeight
                                    - height / 2
                                visible: SettingsController.photoAvailable
                                z: 2
                                onXChanged: root.scheduleConnectorRepaint()
                                onYChanged: root.scheduleConnectorRepaint()
                                onWidthChanged: root.scheduleConnectorRepaint()
                                onHeightChanged: root.scheduleConnectorRepaint()
                                onVisibleChanged: root.scheduleConnectorRepaint()
                                Component.onCompleted: root.scheduleConnectorRepaint()

                                Rectangle {
                                    objectName: "photoHotspotMarker_" + photoHotspot.buttonId
                                    anchors.fill: parent
                                    z: 1
                                    visible: photoHotspot.isSelected
                                    radius: Math.min(width, height) / 2
                                    color: photoHotspot.isVoice
                                        ? Qt.rgba(tokens.voiceAccent.r, tokens.voiceAccent.g,
                                                  tokens.voiceAccent.b, 0.24)
                                        : Qt.rgba(tokens.accent.r, tokens.accent.g,
                                                  tokens.accent.b, 0.20)
                                    border.width: 2
                                    border.color: photoHotspot.isVoice
                                        ? tokens.voiceAccent : tokens.accent
                                }

                                TapHandler {
                                    onTapped: SettingsController.selectButton(photoHotspot.buttonId)
                                }
                                HoverHandler { id: hotspotHover }
                                Rectangle {
                                    anchors.fill: parent
                                    z: 1
                                    visible: hotspotHover.hovered && !photoHotspot.isSelected
                                    radius: Math.min(width, height) / 2
                                    color: Qt.rgba(tokens.accent.r, tokens.accent.g,
                                                   tokens.accent.b, 0.10)
                                    border.color: tokens.accent
                                }
                            }
                        }

                        Connections {
                            target: photoImage
                            function onPaintedWidthChanged() {
                                root.scheduleConnectorRepaint()
                            }
                            function onPaintedHeightChanged() {
                                root.scheduleConnectorRepaint()
                            }
                        }
                    }

                }

                GridLayout {
                    id: rightSideCards
                    objectName: "rightMappingCards"
                    anchors.right: parent.right
                    anchors.verticalCenter: parent.verticalCenter
                    width: root.mappingCardColumnWidth
                    columns: 1
                    rows: SettingsController.isRc003Device ? 7 : 8
                    rowSpacing: root.mappingCardGap
                    z: 3
                    onXChanged: root.scheduleConnectorRepaint()
                    onYChanged: root.scheduleConnectorRepaint()
                    onWidthChanged: root.scheduleConnectorRepaint()
                    onHeightChanged: root.scheduleConnectorRepaint()

                    Repeater {
                        id: rightCardRepeater
                        model: ButtonMappingModel
                        onItemAdded: root.scheduleConnectorRepaint()
                        delegate: MappingCard {
                            required property int index
                            required property string buttonId
                            required property string displayName
                            required property string actionText
                            required property string doubleClickText
                            required property string longPressText
                            required property string singleNote
                            required property string doubleNote
                            required property string longNote
                            required property bool isSelected

                            visible: !root.isLeftButton(buttonId)
                            enabled: SettingsController.isRc003Device || buttonId !== "mic"
                            exposeObjectNames: visible
                            tokens: root.tokens
                            cardId: buttonId
                            Layout.row: root.visualRow(buttonId)
                            Layout.fillWidth: true
                            Layout.preferredHeight: visible ? implicitHeight : 0
                            buttonName: root.shortButtonName(buttonId)
                            keyLabelWidth: root.mappingKeyLabelWidth
                            singleText: !SettingsController.isRc003Device && buttonId === "mic"
                                ? SettingsController.remoteRecordingModeText : actionText
                            doubleText: doubleClickText
                            longText: longPressText
                            singleNoteText: singleNote
                            doubleNoteText: doubleNote
                            longNoteText: longNote
                            selected: isSelected
                            voiceAction: actionText.trim() === "按住说话"
                                || actionText.indexOf("已停用：旧语音配置") === 0
                            onXChanged: root.scheduleConnectorRepaint()
                            onYChanged: root.scheduleConnectorRepaint()
                            onWidthChanged: root.scheduleConnectorRepaint()
                            onHeightChanged: root.scheduleConnectorRepaint()
                            onVisibleChanged: root.scheduleConnectorRepaint()
                            Component.onCompleted: root.scheduleConnectorRepaint()
                            onClicked: {
                                SettingsController.selectButton(buttonId)
                                actionEditor.openForRow(
                                    index, buttonId, root.shortButtonName(buttonId), actionText,
                                    doubleClickText, longPressText,
                                    singleNote, doubleNote, longNote
                                )
                            }
                        }
                    }
                }
            }

            SectionFrame {
                id: mappingActionsPanel
                objectName: "mappingActionsPanel"
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.preferredHeight: 36
                horizontalPadding: 4
                verticalPadding: 3
                radius: tokens.cornerRadiusSmall

                RowLayout {
                    Layout.fillWidth: true
                    spacing: 4

                    CompactButton {
                        id: detectRealKeyButton
                        objectName: "detectRealKeyButton"
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth6Chars
                        text: SettingsController.keyDetectionActive
                            ? qsTr("停止测试") : qsTr("测试遥控器按键")
                        enabled: SettingsController.activeRemoteReady && !SettingsController.configurationReadOnly
                        highlighted: SettingsController.keyDetectionActive
                        onClicked: SettingsController.keyDetectionActive
                            ? SettingsController.stopKeyDetection()
                            : SettingsController.startKeyDetection()
                        Accessible.name: text
                    }
                    UiLabel {
                        objectName: "voiceGestureRestrictionText"
                        tokens: root.tokens
                        kind: noteKind
                        Layout.fillWidth: true
                        Layout.fillHeight: true
                        verticalAlignment: Text.AlignVCenter
                        lineHeight: 1
                        text: qsTr("每次点测试，再按一个遥控键，列表会选中对应键。")
                        elide: Text.ElideRight
                    }
                    Item { Layout.fillWidth: true }
                    CompactButton {
                        id: restoreMappingDefaultsButton
                        objectName: "restoreMappingDefaultsButton"
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth6Chars
                        text: qsTr("恢复内置默认")
                        enabled: !SettingsController.configurationReadOnly
                        onClicked: restoreMappingDefaultsDialog.open()
                        KeyNavigation.tab: manageMappingPresetsButton
                    }
                    CompactButton {
                        id: manageMappingPresetsButton
                        objectName: "manageMappingPresetsButton"
                        tokens: root.tokens
                        compactMinimumWidth: tokens.buttonWidth6Chars
                        text: qsTr("管理按键配置")
                        enabled: !SettingsController.settingsSaveBusy && !SettingsController.keyDetectionActive
                        onClicked: mappingPresetsDialog.open()
                        KeyNavigation.tab: root.tabTarget
                    }
                }
            }


        }

    }

}
