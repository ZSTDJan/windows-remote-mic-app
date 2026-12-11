import QtQuick
import QtQuick.Controls

Button {
    id: root

    property var tokens
    property int compactMinimumWidth: 0
    property bool subduedText: false
    property bool pillShaped: false
    readonly property color selectedFill: tokens
        ? (pillShaped ? tokens.accentSoft : tokens.accent) : "transparent"

    hoverEnabled: true
    implicitHeight: tokens ? tokens.buttonHeight : 30
    implicitWidth: Math.max(compactMinimumWidth, contentItem.implicitWidth + 14)
    leftPadding: 7
    rightPadding: 7
    font.family: tokens ? tokens.fontFamily : "Microsoft YaHei UI"
    font.pixelSize: tokens ? tokens.fontSizeControl : 12
    font.weight: Font.Normal

    contentItem: Label {
        text: root.text
        color: !root.enabled
            ? root.tokens.disabledText
            : root.pillShaped
                ? (root.highlighted ? root.tokens.textPrimary : root.tokens.textSecondary)
            : root.highlighted
                ? root.tokens.accentText
                : root.subduedText ? root.tokens.disabledText : root.tokens.textPrimary
        font: root.font
        horizontalAlignment: Text.AlignHCenter
        verticalAlignment: Text.AlignVCenter
        elide: Text.ElideRight
    }

    background: Rectangle {
        radius: root.pillShaped ? height / 2 : root.tokens.cornerRadiusControl
        color: root.flat
            ? root.down
                ? Qt.darker(root.tokens.buttonHover, 1.05)
                : root.hovered
                    ? root.tokens.buttonHover
                    : "transparent"
            : !root.enabled
            ? root.tokens.surfaceMuted
            : root.highlighted
                ? (root.down ? Qt.darker(root.selectedFill, 1.12) : root.selectedFill)
                : root.down
                    ? Qt.darker(root.tokens.buttonHover, 1.05)
                    : root.hovered
                        ? root.tokens.buttonHover
                        : root.pillShaped ? root.tokens.fieldBackground : root.tokens.buttonBackground
        border.width: root.pillShaped ? root.tokens.hairlineWidth : root.flat
            ? (root.activeFocus ? root.tokens.hairlineWidth : 0)
            : root.highlighted ? 0 : root.tokens.hairlineWidth
        border.color: (root.flat && root.activeFocus)
            || (root.pillShaped && root.enabled && (root.highlighted || root.visualFocus))
            ? root.tokens.accent
            : root.hovered ? root.tokens.borderStrong : root.tokens.border
        opacity: root.enabled ? 1 : 0.62
    }
}
