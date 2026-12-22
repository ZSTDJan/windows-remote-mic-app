import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Dialog {
    id: root
    property var tokens
    property real preferredWidth: tokens.confirmationWidth
    property bool destructive: false
    property string acceptText: qsTr("确定")
    property var dismiss: function() { root.reject() }
    property string titleNote: ""
    property string closeButtonObjectName: ""
    property bool dismissalEnabled: true

    parent: Overlay.overlay
    modal: true
    popupType: Popup.Item
    anchors.centerIn: parent
    width: Math.min(preferredWidth, parent.width - 32)
    padding: tokens.dialogPadding
    spacing: 0
    leftInset: 0
    rightInset: 0
    topInset: 0
    bottomInset: 0
    standardButtons: Dialog.NoButton
    closePolicy: dismissalEnabled ? Popup.CloseOnEscape : Popup.NoAutoClose

    background: Rectangle {
        radius: root.tokens.cornerRadiusLarge
        color: root.tokens.surface
        border.width: root.tokens.hairlineWidth
        border.color: root.tokens.border
    }

    header: Item {
        implicitHeight: root.tokens.dialogHeaderHeight
        Rectangle {
            anchors.bottom: parent.bottom
            width: parent.width
            height: root.tokens.structuralDividerWidth
            color: root.tokens.border
        }
        RowLayout {
            anchors.fill: parent
            anchors.leftMargin: root.leftPadding
            anchors.rightMargin: root.tokens.spacingMedium
            spacing: root.tokens.spacingLarge
            UiLabel {
                tokens: root.tokens
                kind: sectionTitleKind
                text: root.title
                font.pixelSize: root.tokens.fontSizeSection
                font.weight: Font.DemiBold
            }
            SettingsBadge {
                tokens: root.tokens
                text: root.titleNote
                visible: text.length > 0
            }
            Item { Layout.fillWidth: true; Layout.preferredWidth: 0 }
            DialogCloseButton {
                objectName: root.closeButtonObjectName
                tokens: root.tokens
                enabled: root.dismissalEnabled
                onCloseRequested: root.dismiss()
            }
        }
    }

    onOpened: {
        if (standardButtons !== Dialog.NoButton)
            buttons.translateButtons()
    }
    onAcceptTextChanged: Qt.callLater(buttons.translateButtons)
    onDestructiveChanged: Qt.callLater(buttons.translateButtons)
    footer: DialogButtonBox {
        id: buttons
        visible: root.standardButtons !== Dialog.NoButton
        standardButtons: root.standardButtons
        alignment: Qt.AlignRight
        spacing: root.tokens.spacingSmall
        leftPadding: root.leftPadding
        rightPadding: root.rightPadding
        topPadding: root.tokens.spacingLarge
        bottomPadding: topPadding
        buttonLayout: DialogButtonBox.AndroidLayout
        background: SettingsDialogFooter { tokens: root.tokens }
        function translateButtons() {
            const ok = standardButton(Dialog.Ok)
            const cancel = standardButton(Dialog.Cancel)
            if (ok) {
                ok.text = root.acceptText
                ok.danger = root.destructive
                ok.highlighted = !root.destructive
            }
            if (cancel) cancel.text = qsTr("取消")
        }
        Component.onCompleted: translateButtons()
        onStandardButtonsChanged: Qt.callLater(translateButtons)
        delegate: CompactButton {
            tokens: root.tokens
            compactMinimumWidth: root.tokens.buttonWidth4Chars
        }
    }
}
