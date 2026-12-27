import QtQuick
import QtQuick.Layouts

UiLabel {
    id: message
    Layout.fillWidth: true
    textFormat: Text.PlainText
    wrapMode: Text.Wrap
    padding: tokens.spacingLarge
    background: Rectangle {
        radius: message.tokens.cornerRadiusControl
        color: message.tokens.infoSurface
    }
}
