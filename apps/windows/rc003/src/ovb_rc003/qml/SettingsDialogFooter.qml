import QtQuick
import QtQuick.Layouts

Rectangle {
    id: bar
    required property var tokens
    default property alias actions: row.data
    implicitHeight: row.implicitHeight + 2 * tokens.spacingLarge
    color: tokens.infoSurface
    bottomLeftRadius: tokens.cornerRadiusLarge
    bottomRightRadius: tokens.cornerRadiusLarge

    Rectangle {
        width: parent.width
        height: bar.tokens.structuralDividerWidth
        color: bar.tokens.border
    }

    RowLayout {
        id: row
        anchors.fill: parent
        anchors.leftMargin: bar.tokens.dialogPadding
        anchors.rightMargin: bar.tokens.dialogPadding
        spacing: bar.tokens.spacingMedium
    }
}
