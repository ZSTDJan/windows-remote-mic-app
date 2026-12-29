import QtQuick
import QtQuick.Controls

TextArea {
    required property var tokens
    textFormat: TextEdit.PlainText
    wrapMode: TextEdit.Wrap
    selectByMouse: true
    padding: 0
    color: tokens.textPrimary
    placeholderTextColor: tokens.disabledText
    selectionColor: tokens.accent
    selectedTextColor: tokens.accentText
    font.family: tokens.fontFamily
    font.pixelSize: tokens.fontSizeControl
    background: null
}
