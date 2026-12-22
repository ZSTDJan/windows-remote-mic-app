import QtQuick
import QtQuick.Controls

Label {
    id: root

    property var tokens
    readonly property int bodyKind: 0
    readonly property int noteKind: 1
    readonly property int sectionTitleKind: 2
    readonly property int pageTitleKind: 3
    readonly property int warningNoticeKind: 4
    property int kind: bodyKind

    color: kind === warningNoticeKind
        ? tokens.voiceAccent
        : kind === noteKind ? tokens.disabledText : tokens.textPrimary
    font.family: tokens.fontFamily
    font.pixelSize: kind === pageTitleKind || kind === sectionTitleKind
        ? tokens.fontSizeSection
        : kind === noteKind || kind === warningNoticeKind
            ? tokens.fontSizeSmall
            : tokens.fontSizeBody
    font.weight: kind === pageTitleKind || kind === sectionTitleKind
        ? Font.Medium : Font.Normal
    lineHeightMode: Text.ProportionalHeight
    lineHeight: kind === noteKind || kind === warningNoticeKind ? 1.32 : 1.2
}
