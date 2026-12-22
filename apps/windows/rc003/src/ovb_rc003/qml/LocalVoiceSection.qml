import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

SectionFrame {
    id: root
    objectName: "localVoiceSection"
    required property bool routeEditable
    required property int settingsStateColumnWidth
    required property int settingsActionColumnWidth
    readonly property var lastFocusItem: localMore.visible && localMore.enabled ? localMore : downloadLocalVoiceButton
    readonly property int localProgress: SettingsController.localVoiceProgress
    readonly property bool localReady: SettingsController.localVoiceReady
    readonly property bool localRemoving: SettingsController.localVoiceRemoving
    readonly property string localStorage: SettingsController.localVoiceStorage

    horizontalPadding: 0
    verticalPadding: 4
    contentSpacing: 0

    SettingsDialog {
        id: removeVoiceDialog
        objectName: "removeLocalVoiceDialog"
        tokens: root.tokens
        destructive: true
        acceptText: qsTr("删除")
        title: qsTr("删除识别组件？")
        property string sizeText: ""
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: SettingsController.removeLocalVoice()
        onRejected: SettingsController.cancelLocalVoiceRemoval()

        contentItem: DialogInfo {
            tokens: root.tokens
            kind: bodyKind
            wrapMode: Text.WordWrap
            text: qsTr("将删除识别组件和未完成的下载，预计释放 %1。\n占用中的运行库会在下次启动时清理。\n\n设置和按键映射会保留。再次使用本地转写需重新下载组件。").arg(removeVoiceDialog.sizeText)
        }
    }

    RowLayout {
        Layout.fillWidth: true
        spacing: tokens.spacingMedium
        SettingsSectionTitle {
            objectName: "localVoiceSectionTitle"
            Layout.fillWidth: false
            tokens: root.tokens
            text: qsTr("本地模型转写")
        }
        SettingsBadge {
            tokens: root.tokens
            text: SettingsController.activeRemoteLabel
            objectName: "localVoiceDeviceBadge"
            Layout.rightMargin: tokens.rowHorizontalPadding
        }
        Item { Layout.fillWidth: true; Layout.preferredWidth: 0 }
    }
    InlineSettingsRow {
        objectName: "localVoiceComponentRow"
        tokens: root.tokens
        titleText: qsTr("识别组件")
        showDivider: false
        descriptionText: (root.localReady
            ? qsTr("在本机识别，无需联网或虚拟声卡")
            : qsTr("首次下载约 870 MB，完成后可离线使用"))
            + (root.localStorage ? qsTr(" · 已占 %1").arg(root.localStorage) : "")
        wrapDescription: true
        stateColumnWidth: root.settingsStateColumnWidth
        actionColumnWidth: root.settingsActionColumnWidth
            + (localMore.visible ? tokens.spacingSmall + tokens.buttonHeight : 0)
        stateText: root.localRemoving ? qsTr("删除中")
            : root.localProgress >= 0
            ? (root.localProgress === 100 ? qsTr("校验中") : qsTr("下载中 %1%").arg(root.localProgress))
            : (root.localReady ? qsTr("已安装")
               : root.localProgress === -3 ? qsTr("下载失败")
               : root.localProgress === -2 ? qsTr("已暂停") : qsTr("未安装"))
        stateColor: root.localRemoving ? tokens.textSecondary
            : root.localProgress === -3 ? tokens.errorColor
            : root.localReady ? tokens.successColor : tokens.textSecondary
        CompactButton {
            id: downloadLocalVoiceButton
            objectName: "downloadLocalVoiceButton"
            tokens: root.tokens
            Layout.fillWidth: true
            text: root.localProgress >= 0 ? qsTr("暂停下载")
                : root.localReady ? qsTr("检查修复")
                : root.localProgress === -2 ? qsTr("继续下载")
                : root.localProgress === -3 ? qsTr("重试下载") : qsTr("下载组件")
            enabled: root.localProgress >= 0 || root.routeEditable
            onClicked: SettingsController.downloadLocalVoice()
        }
        CompactButton {
            id: localMore
            objectName: "localVoiceMoreButton"
            tokens: root.tokens
            Layout.preferredWidth: tokens.buttonHeight
            text: "···"
            Accessible.name: qsTr("识别组件更多操作")
            visible: root.localStorage.length > 0
            enabled: !root.localRemoving && root.localProgress < 0
            onClicked: localMenu.open()
            CompactToolTip {
                tokens: root.tokens
                text: localMore.Accessible.name
                active: localMore.hovered && !localMenu.visible
            }
            Menu {
                id: localMenu
                objectName: "localVoiceMoreMenu"
                popupType: Popup.Item
                width: root.tokens.buttonWidth9Chars + padding * 2
                padding: root.tokens.spacingTiny
                leftInset: 0
                rightInset: 0
                topInset: 0
                bottomInset: 0
                x: localMore.width - width
                y: localMore.height + root.tokens.spacingTiny
                font.family: root.tokens.fontFamily
                font.pixelSize: root.tokens.fontSizeControl
                background: Rectangle {
                    color: root.tokens.surface
                    radius: root.tokens.cornerRadiusSmall
                    border.width: root.tokens.hairlineWidth
                    border.color: root.tokens.borderStrong
                }
                component VoiceAction: MenuItem {
                    id: action
                    implicitHeight: root.tokens.buttonHeight
                    leftPadding: root.tokens.spacingLarge
                    contentItem: Label {
                        text: action.text
                        color: action.enabled ? root.tokens.textPrimary : root.tokens.disabledText
                        font: action.font
                        verticalAlignment: Text.AlignVCenter
                    }
                    background: Rectangle {
                        color: action.highlighted ? root.tokens.accentSoft : "transparent"
                        radius: root.tokens.cornerRadiusControl
                    }
                }
                VoiceAction {
                    objectName: "openLocalVoiceFolder"
                    text: qsTr("打开存放位置")
                    onTriggered: SettingsController.openLocalVoiceFolder()
                }
                VoiceAction {
                    objectName: "removeLocalVoiceItem"
                    text: qsTr("删除识别组件")
                    enabled: root.routeEditable && root.localProgress < 0
                    onTriggered: {
                        const size = SettingsController.prepareLocalVoiceRemoval()
                        if (size) {
                            removeVoiceDialog.sizeText = size
                            removeVoiceDialog.open()
                        }
                    }
                }
            }
        }
    }
}
