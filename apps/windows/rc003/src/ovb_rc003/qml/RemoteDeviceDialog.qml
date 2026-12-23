import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

SettingsDialog {
    id: root
    objectName: "remoteDeviceDialog"
    title: qsTr("选择设备")
    titleNote: qsTr("当前使用：") + SettingsController.activeRemoteLabel
    dismissalEnabled: !SettingsController.remoteSelectionBusy
    closeButtonObjectName: "closeRemoteDialogButton"
    preferredWidth: 520
    readonly property var deviceRows: SettingsController.remoteDeviceChoices
    property string pendingRemoteKey: ""
    readonly property int pendingRemoteIndex: indexForKey(pendingRemoteKey)
    readonly property var pendingChoice: {
        for (const row of deviceRows) {
            if (row.key === pendingRemoteKey)
                return row
        }
        return null
    }
    onPendingRemoteKeyChanged: {
        restoreLegacySwitch.checked = false
        syncSelection()
    }

    function syncSelection() {
        devices.currentIndex = indexForKey(pendingRemoteKey)
    }

    function indexForKey(key) {
        const rows = deviceRows
        for (let i = 0; i < rows.length; i++) {
            if (rows[i].key === key)
                return i
        }
        return -1
    }
    onAboutToShow: {
        pendingRemoteKey = SettingsController.activeRemoteKey
        SettingsController.refreshRemoteDevices()
    }
    onAboutToHide: pendingRemoteKey = ""
    contentItem: ColumnLayout {
        spacing: root.tokens.spacingLarge
        RowLayout {
            Layout.fillWidth: true
            spacing: root.tokens.spacingSmall
            UiLabel { tokens: root.tokens; kind: bodyKind; text: qsTr("遥控器") }
            Item { Layout.fillWidth: true }
            CompactButton {
                objectName: "refreshRemotesButton"
                tokens: root.tokens
                flat: true
                leadingGlyph: "\uE72C"
                text: qsTr("刷新")
                enabled: !SettingsController.remoteSelectionBusy && !SettingsController.remoteDevicesRefreshing
                onClicked: SettingsController.refreshRemoteDevices()
            }
        }
        SelectionComboBox {
            id: devices
            objectName: "remoteDeviceCombo"
            tokens: root.tokens
            Layout.fillWidth: true
            Layout.minimumWidth: 0
            model: root.deviceRows
            textRole: "label"
            currentIndex: -1
            // ComboBox may reset to row zero when its model is replaced.
            // Restore the explicit draft after its native model update.
            onModelChanged: Qt.callLater(root.syncSelection)
            onCountChanged: Qt.callLater(root.syncSelection)
            effectiveIndex: root.indexForKey(SettingsController.activeRemoteKey)
            showEffectiveMarker: true
            displayText: root.pendingChoice
                ? decoratedText(root.pendingRemoteIndex, root.pendingChoice.label)
                : SettingsController.remoteDevicesRefreshing ? qsTr("正在读取设备…")
                : count > 0 ? qsTr("请选择遥控器") : qsTr("没有可用的已配对遥控器")
            enabled: !SettingsController.remoteSelectionBusy && count > 0
            Accessible.name: qsTr("已配对的受支持遥控器")
            onActivated: index => root.pendingRemoteKey = model[index].key
        }
        SettingsListRow {
            tokens: root.tokens
            Layout.fillWidth: true
            visible: root.pendingChoice !== null && root.pendingChoice.canRestoreLegacy
            titleText: qsTr("给这只小米恢复旧设置")
            descriptionText: qsTr("会替换它当前的按键和语音设置")
            CompactSwitch {
                id: restoreLegacySwitch
                objectName: "restoreLegacyRemoteSettingsSwitch"
                tokens: root.tokens
                enabled: !SettingsController.remoteSelectionBusy
                Accessible.name: qsTr("给这只小米恢复旧设置")
            }
        }
        UiLabel {
            objectName: "remoteSelectionMessage"
            tokens: root.tokens
            kind: noteKind
            Layout.fillWidth: true
            text: SettingsController.remoteSelectionMessage
            visible: text.length > 0
            wrapMode: Text.WordWrap
        }
        DialogInfo {
            objectName: "remoteDeviceHelpNote"
            tokens: root.tokens
            kind: noteKind
            Layout.fillWidth: true
            text: qsTr("切换会结束当前录音，按键和语音设置按设备保存。")
            wrapMode: Text.WordWrap
        }
    }

    footer: SettingsDialogFooter {
        tokens: root.tokens
        Item { Layout.fillWidth: true }
        CompactButton {
            tokens: root.tokens
            text: qsTr("取消")
            enabled: root.dismissalEnabled
            compactMinimumWidth: tokens.buttonWidth4Chars
            onClicked: root.reject()
        }
        CompactButton {
            objectName: "useRemoteButton"
            tokens: root.tokens
            text: qsTr("使用此设备")
            highlighted: true
            enabled: !SettingsController.remoteSelectionBusy
                && !SettingsController.remoteDevicesRefreshing
                && root.pendingRemoteKey.length > 0
                && root.pendingChoice !== null && root.pendingChoice.canUse
            onClicked: {
                if (restoreLegacySwitch.visible && restoreLegacySwitch.checked) {
                    restoreLegacySwitch.checked = false
                    SettingsController.restoreLegacyRemoteSettings(root.pendingRemoteKey)
                } else {
                    SettingsController.useRemoteDevice(root.pendingRemoteKey)
                }
            }
        }
    }
}
