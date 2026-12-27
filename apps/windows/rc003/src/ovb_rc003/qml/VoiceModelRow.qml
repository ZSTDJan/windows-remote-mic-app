import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import QtQuick.Dialogs as Native
import OvbRc003Settings 1.0

InlineSettingsRow {
    id: root
    required property string field
    required property bool routeEditable
    required property int buttonWidth
    readonly property bool polish: field === "polish"
    readonly property var choice: SettingsController.modelOptions[field]
    readonly property int localProgress: choice.progress
    readonly property bool localReady: choice.ready
    readonly property bool localRemoving: choice.removing
    readonly property string localStorage: choice.online ? "" : choice.storage
    readonly property bool editable: routeEditable && SettingsController.localVoiceProgress < 0
    readonly property var lastFocusItem: localMore.visible && localMore.enabled ? localMore : downloadLocalVoiceButton
    signal configureService()

    showDivider: false
    editorData: [VoiceModelPicker {
        field: root.field
        tokens: root.tokens
        enabled: root.editable
    }]
    actionColumnWidth: root.buttonWidth
        + (localMore.visible ? tokens.spacingSmall + tokens.buttonHeight : 0)
    stateText: root.choice.online ? (root.choice.test || (root.choice.configured ? qsTr("已配置") : qsTr("未配置")))
        : root.choice.moving ? qsTr("移动中")
        : root.localRemoving ? qsTr("删除中")
        : root.localProgress >= 0
        ? (root.localProgress === 100 ? qsTr("校验中") : qsTr("下载中 %1%").arg(root.localProgress))
        : (root.localReady ? qsTr("已安装")
           : root.localProgress === -3 ? qsTr("下载失败")
           : root.localProgress === -2 ? qsTr("已暂停") : qsTr("未安装"))
    stateColor: root.choice.online ? (root.choice.test && root.choice.test !== qsTr("已连接")
        ? tokens.voiceAccent : root.choice.configured ? tokens.successColor : tokens.textSecondary)
        : root.localRemoving ? tokens.textSecondary
        : root.localProgress === -3 ? tokens.errorColor
        : root.localReady ? tokens.successColor : tokens.textSecondary
    CompactButton {
        id: downloadLocalVoiceButton
        objectName: root.polish ? "polishService" : "downloadLocalVoiceButton"
        tokens: root.tokens
        Layout.fillWidth: true
        text: root.choice.online ? (root.choice.id === "custom" ? qsTr("配置接口") : root.choice.configured ? qsTr("管理密钥") : qsTr("配置密钥"))
            : root.localProgress >= 0 ? qsTr("暂停下载")
            : root.localReady ? qsTr("检查修复")
            : root.localProgress === -2 ? qsTr("继续下载")
            : root.localProgress === -3 ? qsTr("重试下载") : qsTr("下载组件")
        enabled: root.localProgress >= 0 || root.editable
        onClicked: root.choice.online ? root.configureService() : SettingsController.downloadLocalVoice(root.polish)
    }
    CompactButton {
        id: localMore
        objectName: root.polish ? "polishMoreButton" : "localVoiceMoreButton"
        tokens: root.tokens
        Layout.preferredWidth: tokens.buttonHeight
        text: "···"
        Accessible.name: root.polish ? qsTr("润色组件更多操作") : qsTr("识别组件更多操作")
        visible: !root.choice.online
        enabled: root.editable
        onClicked: localMenu.open()
        CompactToolTip {
            tokens: root.tokens
            text: localMore.Accessible.name
            active: localMore.hovered && !localMenu.visible
        }
        Menu {
            id: localMenu
            objectName: root.polish ? "polishMoreMenu" : "localVoiceMoreMenu"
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
                objectName: root.field + "ChangeFolder"
                text: qsTr("更改存放位置")
                enabled: root.editable
                onTriggered: location.edit()
            }
            VoiceAction {
                objectName: root.polish ? "openPolishFolder" : "openLocalVoiceFolder"
                text: qsTr("打开存放位置")
                enabled: root.localStorage.length > 0
                onTriggered: SettingsController.openLocalVoiceFolder(root.polish)
            }
            VoiceAction {
                objectName: root.polish ? "removePolishItem" : "removeLocalVoiceItem"
                text: root.polish ? qsTr("删除润色组件") : qsTr("删除识别组件")
                enabled: root.editable && root.localStorage.length > 0
                onTriggered: {
                    const size = SettingsController.prepareLocalVoiceRemoval(root.polish)
                    if (size) {
                        removeVoiceDialog.sizeText = size
                        removeVoiceDialog.open()
                    }
                }
            }
        }
    }

    Native.FolderDialog {
        id: folderPicker
        objectName: root.field + "FolderPicker"
        title: root.polish ? qsTr("选择润色模型存放位置") : qsTr("选择识别模型存放位置")
        onAccepted: location.choose(selectedFolder.toString())
    }

    SettingsDialog {
        id: location
        objectName: root.field + "LocationDialog"
        tokens: root.tokens
        title: qsTr("更改存放位置")
        titleNote: root.polish ? qsTr("润色模型") : qsTr("识别模型")
        property string folder: ""
        property string url: ""
        function edit() {
            folder = root.choice.folder
            url = root.choice.folderUrl
            open()
        }
        function choose(value) {
            const path = SettingsController.programPathFromFileUrl(value)
            if (path) {
                folder = path.replace(/\//g, "\\")
                url = value
            }
        }
        contentItem: ColumnLayout {
            spacing: root.tokens.spacingMedium
            RowLayout {
                Layout.fillWidth: true
                spacing: root.tokens.spacingSmall
                UiLabel {
                    id: pathLabel
                    objectName: root.field + "LocationPath"
                    tokens: root.tokens
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    text: location.folder
                    textFormat: Text.PlainText
                    wrapMode: Text.WrapAnywhere
                    maximumLineCount: 4
                    elide: Text.ElideRight
                    HoverHandler { id: pathHover }
                    CompactToolTip {
                        tokens: root.tokens
                        text: pathLabel.text
                        active: pathHover.hovered && pathLabel.truncated
                    }
                }
                CompactButton {
                    objectName: root.field + "BrowseFolder"
                    tokens: root.tokens
                    text: qsTr("选择文件夹")
                    onClicked: {
                        folderPicker.currentFolder = location.url || root.choice.folderUrl
                        folderPicker.open()
                    }
                }
            }
            DialogInfo {
                tokens: root.tokens
                text: root.polish
                    ? qsTr("润色模型和未完成的下载会一起移动。")
                    : qsTr("所有本地识别模型和未完成的下载会一起移动。")
            }
        }
        footer: SettingsDialogFooter {
            tokens: root.tokens
            CompactButton {
                objectName: root.field + "DefaultFolder"
                tokens: root.tokens
                text: qsTr("恢复默认")
                enabled: location.folder !== root.choice.defaultFolder
                onClicked: {
                    location.url = ""
                    location.folder = root.choice.defaultFolder
                }
            }
            Item { Layout.fillWidth: true }
            CompactButton {
                tokens: root.tokens
                text: qsTr("取消")
                objectName: root.field + "CancelFolder"
                onClicked: location.reject()
            }
            CompactButton {
                objectName: root.field + "SaveFolder"
                tokens: root.tokens
                text: qsTr("保存")
                highlighted: true
                enabled: root.editable && location.folder !== root.choice.folder
                onClicked: {
                    SettingsController.changeModelFolder(root.polish, location.url)
                    location.accept()
                }
            }
        }
    }

    SettingsDialog {
        id: removeVoiceDialog
        objectName: root.polish ? "removePolishDialog" : "removeLocalVoiceDialog"
        tokens: root.tokens
        destructive: true
        acceptText: qsTr("删除")
        title: root.polish ? qsTr("删除润色组件？") : qsTr("删除识别组件？")
        property string sizeText: ""
        standardButtons: Dialog.Ok | Dialog.Cancel
        onAccepted: SettingsController.removeLocalVoice(root.polish)
        onRejected: SettingsController.cancelLocalVoiceRemoval(root.polish)

        contentItem: DialogInfo {
            tokens: root.tokens
            kind: bodyKind
            wrapMode: Text.WordWrap
            text: root.polish
                ? qsTr("将删除 %1、润色运行组件和未完成的下载，预计释放 %2。识别模型、指令和词典会保留。").arg(root.choice.name).arg(removeVoiceDialog.sizeText)
                : qsTr("将删除 %1 和它未完成的下载，预计释放 %2。其他模型、设置和按键映射会保留。\n\n仅在没有其他模型时删除共用运行库。").arg(root.choice.name).arg(removeVoiceDialog.sizeText)
        }
    }
}
