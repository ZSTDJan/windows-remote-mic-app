import QtQuick
import QtQuick.Controls

AbstractButton {
    id: root

    property var tokens
    property string glyph: ""

    checkable: false
    hoverEnabled: true
    implicitWidth: 44
    implicitHeight: tokens.navigationItemHeight
    leftPadding: 0
    rightPadding: 0
    topPadding: 0
    bottomPadding: 0
    leftInset: 0
    rightInset: 0
    topInset: 0
    bottomInset: 0

    contentItem: Column {
        spacing: 2
        IconGlyph {
            tokens: root.tokens
            glyph: root.glyph
            width: parent.width
            height: 19
            color: root.checked
                ? root.tokens.accent
                : root.hovered ? root.tokens.textSecondary : root.tokens.disabledText
        }
        Label {
            width: parent.width
            text: root.text
            color: root.checked
                ? root.tokens.accent
                : root.hovered ? root.tokens.textSecondary : root.tokens.disabledText
            font.pixelSize: 10
            font.weight: root.checked ? Font.DemiBold : Font.Normal
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
        }
    }

    background: Rectangle {
        objectName: root.objectName + "_background"
        x: 0
        y: 0
        width: root.width
        height: root.height
        radius: root.tokens.cornerRadiusSmall
        color: root.checked
            ? root.tokens.accentSoft
            : root.hovered
                ? root.tokens.surfaceMuted
                : "transparent"

        Rectangle {
            visible: root.checked
            x: 0
            y: 11
            width: 3
            height: parent.height - 22
            radius: 1.5
            color: root.tokens.accent
        }
    }
}
