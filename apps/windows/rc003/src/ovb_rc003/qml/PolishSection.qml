import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

SectionFrame {
    id: root
    objectName: "polishSection"
    required property bool editable
    required property int choiceWidth
    readonly property var options: SettingsController.modelOptions
    readonly property var service: options.polish
    signal configureService()
    horizontalPadding: 0
    verticalPadding: 4
    contentSpacing: 0

    RowLayout {
        Layout.fillWidth: true
        spacing: root.tokens.spacingMedium
        SettingsSectionTitle {
            tokens: root.tokens
            text: qsTr("智能润色")
            Layout.fillWidth: false
        }
        UiLabel {
            tokens: root.tokens
            kind: noteKind
            text: root.options.enabled ? "" : qsTr("关闭后直接使用识别原文。")
            Layout.fillWidth: true
        }
        CompactSwitch {
            objectName: "polishEnabled"
            tokens: root.tokens
            Layout.rightMargin: tokens.rowHorizontalPadding
            Accessible.name: qsTr("智能润色")
            enabled: root.editable
            checked: root.options.enabled
            onToggled: {
                SettingsController.editModel("enabled", checked ? "true" : "false")
                checked = Qt.binding(() => root.options.enabled)
            }
        }
    }
    VoiceModelRow {
        id: modelRow
        objectName: "polishModelRow"
        visible: root.options.enabled
        field: "polish"
        tokens: root.tokens
        titleText: qsTr("润色模型")
        routeEditable: root.editable
        stateColumnWidth: tokens.statePillWidth
        buttonWidth: tokens.buttonWidth6Chars
        onConfigureService: root.configureService()
    }
    Item {
        visible: root.options.enabled
        Layout.fillWidth: true
        implicitHeight: note.implicitHeight + root.tokens.spacingSmall
        UiLabel {
            id: note
            objectName: "polishModelNote"
            tokens: root.tokens
            kind: noteKind
            textFormat: Text.PlainText
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: tokens.rowHorizontalPadding + modelRow.titleWidth + tokens.spacingSmall
            anchors.rightMargin: tokens.rowHorizontalPadding
            wrapMode: Text.Wrap
            text: !root.service.online && modelRow.localReady
                ? qsTr("本机离线润色，文字不上传。已占 %1").arg(modelRow.localStorage)
                : root.service.note
        }
        SettingsRowDivider { tokens: root.tokens }
    }
    InlineSettingsRow {
        visible: root.options.enabled
        objectName: "polishStyleRow"
        tokens: root.tokens
        titleText: qsTr("润色风格")
        editorColumnWidth: root.choiceWidth
        editorData: [SelectionComboBox {
            objectName: "polishStyle"
            tokens: root.tokens
            Layout.fillWidth: true
            enabled: root.editable
            model: root.options.styleNames
            currentIndex: root.options.styleIndex
            Accessible.name: qsTr("润色风格")
            onActivated: function(index) {
                SettingsController.editModel("style", root.options.styleKeys[index])
                currentIndex = Qt.binding(() => root.options.styleIndex)
            }
        }]
        descriptionText: root.options.styleNote
        wrapDescription: true
        actionColumnWidth: tokens.buttonWidth6Chars
        CompactButton {
            objectName: "editPrompt"
            tokens: root.tokens
            Layout.fillWidth: true
            text: qsTr("编辑指令")
            enabled: root.editable
            onClicked: editor.edit()
        }
    }
    InlineSettingsRow {
        visible: root.options.enabled
        objectName: "polishWordsRow"
        tokens: root.tokens
        titleText: qsTr("专业词典")
        descriptionText: qsTr("保留专有名词的写法，已添加 %1 个词。").arg(root.options.words.length)
        wrapDescription: true
        actionColumnWidth: tokens.buttonWidth6Chars
        showDivider: false
        CompactButton {
            objectName: "editWords"
            tokens: root.tokens
            Layout.fillWidth: true
            text: qsTr("管理词典")
            enabled: root.editable
            onClicked: dictionary.open()
        }
    }
    SettingsDialog {
        id: editor
        objectName: "polishEditor"
        tokens: root.tokens
        property string error: ""
        title: qsTr("编辑指令")
        titleNote: root.options.styleNames[root.options.styleIndex]
        function edit() {
            error = ""
            field.text = root.options.prompt
            field.cursorPosition = 0
            open()
            field.forceActiveFocus()
        }
        contentItem: ColumnLayout {
            spacing: root.tokens.spacingMedium
            DialogInfo {
                tokens: root.tokens
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                text: qsTr("完整指令，只修改当前风格。")
            }
            Rectangle {
                Layout.fillWidth: true
                Layout.preferredHeight: root.tokens.controlHeight * 6
                color: root.tokens.fieldBackground
                radius: root.tokens.cornerRadiusControl
                border.width: root.tokens.hairlineWidth
                border.color: field.activeFocus ? root.tokens.accent : root.tokens.border
                ScrollView {
                    anchors.fill: parent
                    anchors.margins: root.tokens.spacingMedium
                    clip: true
                    ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
                    PlainSettingsEditor {
                        id: field
                        objectName: "polishText"
                        tokens: root.tokens
                        Accessible.name: editor.title
                        onTextChanged: editor.error = ""
                    }
                }
            }
            DialogInfo {
                tokens: root.tokens
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                color: editor.error ? tokens.errorColor : tokens.textSecondary
                text: editor.error || (root.service.online
                    ? qsTr("使用在线润色时，指令和词条也会发给服务商。") : qsTr("指令和词条保存在本机。"))
            }
        }
        footer: SettingsDialogFooter {
            tokens: root.tokens
            CompactButton {
                objectName: "restorePrompt"
                tokens: root.tokens
                text: qsTr("恢复默认")
                onClicked: {
                    field.text = root.options.defaultPrompt
                    field.cursorPosition = 0
                }
            }
            Item { Layout.fillWidth: true }
            CompactButton {
                objectName: "cancelPolishEdit"
                tokens: root.tokens
                text: qsTr("取消")
                onClicked: editor.reject()
            }
            CompactButton {
                objectName: "savePolishEdit"
                tokens: root.tokens
                text: qsTr("保存")
                highlighted: true
                enabled: root.editable
                onClicked: {
                    if (!field.text.trim()) {
                        editor.error = qsTr("请输入指令，或点「恢复默认」。")
                    } else if (SettingsController.editModel("prompt", field.text)) {
                        editor.accept()
                    } else {
                        editor.error = qsTr("保存失败，请重试。")
                    }
                }
            }
        }
    }
    SettingsDialog {
        id: dictionary
        objectName: "polishDictionary"
        tokens: root.tokens
        title: qsTr("专业词典")
        property string error: ""
        onOpened: {
            word.clear()
            error = ""
            word.forceActiveFocus()
        }
        function save(words) {
            const saved = SettingsController.editModel("words", words.join("\n"))
            error = saved ? "" : qsTr("保存失败，请重试。")
            return saved
        }
        function addWord() {
            const value = word.text.trim()
            if (!value) error = qsTr("请先填写词条。")
            else if (root.options.words.includes(value)) error = qsTr("这个词已经添加了。")
            else if (save(root.options.words.concat([value]))) word.clear()
            word.forceActiveFocus()
        }
        contentItem: ColumnLayout {
            spacing: root.tokens.spacingMedium
            DialogInfo {
                tokens: root.tokens
                Layout.fillWidth: true
                wrapMode: Text.Wrap
                text: qsTr("添加容易写错的词，供润色时参考。") + (root.service.online
                    ? qsTr("在线润色时，词条也会发给服务商。") : "")
            }
            ScrollView {
                id: list
                Layout.fillWidth: true
                Layout.preferredHeight: Math.min(root.tokens.buttonHeight * 5, words.implicitHeight)
                contentWidth: availableWidth
                clip: true
                ScrollBar.horizontal.policy: ScrollBar.AlwaysOff
                Flow {
                    id: words
                    width: list.availableWidth - root.tokens.spacingLarge
                    spacing: root.tokens.spacingSmall
                    UiLabel {
                        tokens: root.tokens
                        visible: !root.options.words.length
                        kind: noteKind
                        text: qsTr("还没有添加词条。")
                    }
                    Repeater {
                        model: root.options.words
                        CompactButton {
                            objectName: "polishWord_" + index
                            tokens: root.tokens
                            width: Math.min(implicitWidth, words.width)
                            pillShaped: true
                            enabled: root.editable
                            text: modelData + "  ×"
                            Accessible.name: qsTr("移除 ") + modelData
                            onClicked: dictionary.save(root.options.words.filter(w => w !== modelData))
                        }
                    }
                }
            }
            RowLayout {
                Layout.fillWidth: true
                CompactTextField {
                    id: word
                    objectName: "newPolishWord"
                    tokens: root.tokens
                    Layout.fillWidth: true
                    maximumLength: 32
                    enabled: root.editable
                    placeholderText: qsTr("例如 TypeScript")
                    Accessible.name: qsTr("新词条")
                    onAccepted: dictionary.addWord()
                    onTextChanged: dictionary.error = ""
                }
                CompactButton {
                    objectName: "addPolishWord"
                    tokens: root.tokens
                    text: qsTr("添加")
                    enabled: root.editable
                    onClicked: dictionary.addWord()
                }
            }
            DialogInfo {
                tokens: root.tokens
                Layout.fillWidth: true
                color: dictionary.error ? tokens.errorColor : tokens.textSecondary
                text: dictionary.error || qsTr("点词条右侧的 × 可以移除。")
            }
        }
        footer: SettingsDialogFooter {
            tokens: root.tokens
            Item { Layout.fillWidth: true }
            CompactButton {
                objectName: "finishDictionary"
                tokens: root.tokens
                text: qsTr("完成")
                highlighted: true
                onClicked: dictionary.accept()
            }
        }
    }
}
