import QtQuick
import QtQuick.Controls

Button {
    id: root

    property var tokens
    property int compactMinimumWidth: 0
    property bool subduedText: false
    property bool pillShaped: false
    property bool danger: false
    property string leadingGlyph: ""
    property bool segmentedItem: false
    readonly property color selectedFill: tokens
        ? (segmentedItem ? tokens.segmentedThumb
            : pillShaped ? tokens.accentSoft : tokens.accent) : "transparent"

    hoverEnabled: true
    implicitHeight: tokens ? tokens.buttonHeight : 30
    implicitWidth: Math.max(compactMinimumWidth, contentItem.implicitWidth + 14)
    leftPadding: 7
    rightPadding: 7
    font.family: tokens ? tokens.fontFamily : "Microsoft YaHei UI"
    font.pixelSize: tokens ? tokens.fontSizeControl : 12
    font.weight: (segmentedItem && highlighted) || (highlighted && !pillShaped)
        ? Font.DemiBold : Font.Normal

    contentItem: Label {
        text: root.text
        textFormat: Text.PlainText
        leftPadding: root.leadingGlyph ? root.tokens.iconSize + root.tokens.spacingTiny : 0
        Loader {
            active: root.leadingGlyph.length > 0
            anchors.left: parent.left
            anchors.verticalCenter: parent.verticalCenter
            sourceComponent: IconGlyph {
                tokens: root.tokens
                glyph: root.leadingGlyph
                glyphSize: root.tokens.fontSizeBody
                color: root.contentItem.color
            }
        }
        color: !root.enabled
            ? root.tokens.disabledText
            : root.danger ? root.tokens.errorColor
            : root.leadingGlyph ? root.tokens.accentForeground
            : root.segmentedItem
                ? (root.highlighted ? root.tokens.textPrimary : root.tokens.textSecondary)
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
        Rectangle {
            z: -1
            y: 1
            width: parent.width
            height: parent.height
            radius: parent.radius
            color: root.tokens.surfaceShadow
            visible: root.enabled && !root.down && !root.flat && !root.pillShaped
                && (!root.segmentedItem || root.highlighted)
        }
        radius: root.pillShaped ? height / 2 : root.tokens.cornerRadiusControl
        color: root.segmentedItem
            ? (!root.enabled
                ? "transparent"
                : root.highlighted
                    ? (root.down ? root.tokens.buttonHover : root.selectedFill)
                    : root.hovered
                        ? Qt.rgba(root.tokens.surface.r, root.tokens.surface.g, root.tokens.surface.b, 0.45)
                        : "transparent")
            : root.flat
            ? root.down
                ? root.tokens.buttonPressed
                : root.hovered
                    ? root.tokens.buttonHover
                    : "transparent"
            : !root.enabled
            ? root.tokens.surfaceMuted
            : root.danger && (root.hovered || root.down) ? root.tokens.errorSoft
            : root.highlighted
                ? (root.down ? Qt.darker(root.selectedFill, 1.12) : root.selectedFill)
                : root.down
                    ? root.tokens.buttonPressed
                    : root.hovered
                        ? root.tokens.buttonHover
                        : root.pillShaped ? root.tokens.fieldBackground : root.tokens.buttonBackground
        border.width: root.segmentedItem
            ? (root.highlighted ? root.tokens.hairlineWidth : 0)
            : root.pillShaped ? root.tokens.hairlineWidth : root.flat
            ? (root.activeFocus ? root.tokens.hairlineWidth : 0)
            : root.highlighted ? 0 : root.tokens.hairlineWidth
        border.color: (root.flat && root.activeFocus)
            || (root.pillShaped && root.enabled && (root.highlighted || root.visualFocus))
            ? root.tokens.accent
            : root.segmentedItem
                ? root.tokens.segmentedThumbBorder
                : root.danger && root.enabled ? root.tokens.errorBorder
                : root.hovered ? root.tokens.borderStrong : root.tokens.buttonBorder
        opacity: root.enabled ? 1 : 0.58
    }
}
