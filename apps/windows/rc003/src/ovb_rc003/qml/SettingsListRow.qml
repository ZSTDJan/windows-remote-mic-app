import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root

    property var tokens
    property string titleText: ""
    property string descriptionText: ""
    property string descriptionObjectName: ""
    property bool compact: false
    property bool inlineDescription: false
    property bool wrapDescription: false
    property bool showDivider: true
    default property alias actionData: actionRow.data

    color: "transparent"
    Layout.fillWidth: true
    implicitHeight: inlineDescription
        ? rowLayout.implicitHeight + 10
        : Math.max(compact ? 45 : 50,
                   rowLayout.implicitHeight + (compact ? 2 * tokens.spacingTiny : tokens.spacingLarge))

    RowLayout {
        id: rowLayout
        anchors.fill: parent
        anchors.leftMargin: root.tokens.rowHorizontalPadding
        anchors.rightMargin: root.tokens.rowHorizontalPadding
        anchors.topMargin: root.compact ? root.tokens.spacingTiny : root.tokens.spacingSmall
        anchors.bottomMargin: anchors.topMargin
        spacing: root.tokens.spacingLarge

        GridLayout {
            Layout.fillWidth: true
            columns: root.inlineDescription ? 2 : 1
            columnSpacing: root.tokens.spacingSmall
            rowSpacing: 2
            UiLabel {
                id: titleLabel
                tokens: root.tokens
                kind: bodyKind
                Layout.row: 0
                Layout.column: 0
                Layout.fillWidth: !root.inlineDescription
                Layout.alignment: Qt.AlignVCenter
                text: root.titleText
                font.pixelSize: root.tokens.fontSizeBody
                font.weight: Font.Medium
                elide: Text.ElideRight
                HoverHandler { id: titleHover }
                CompactToolTip {
                    tokens: root.tokens
                    active: titleHover.hovered && titleLabel.truncated
                    text: root.titleText
                }
            }
            UiLabel {
                id: descriptionLabel
                objectName: root.descriptionObjectName.length > 0
                    ? root.descriptionObjectName : root.objectName + "_descriptionLabel"
                tokens: root.tokens
                kind: noteKind
                Layout.row: root.inlineDescription ? 0 : 1
                Layout.column: root.inlineDescription ? 1 : 0
                Layout.fillWidth: true
                Layout.alignment: Qt.AlignVCenter
                text: root.descriptionText
                maximumLineCount: root.wrapDescription ? 2147483647 : 1
                elide: root.wrapDescription ? Text.ElideNone : Text.ElideRight
                wrapMode: root.wrapDescription ? Text.Wrap : Text.NoWrap
                HoverHandler { id: descriptionHover }
                CompactToolTip {
                    tokens: root.tokens
                    active: descriptionHover.hovered && descriptionLabel.truncated
                    text: root.descriptionText
                }
            }
        }

        RowLayout {
            id: actionRow
            spacing: root.tokens.spacingSmall
            Layout.preferredWidth: implicitWidth
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
        }
    }

    SettingsRowDivider {
        objectName: root.objectName + "_divider"
        tokens: root.tokens
        visible: root.showDivider
    }
}
