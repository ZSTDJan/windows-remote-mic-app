import QtQuick
import QtQuick.Layouts

UiLabel {
    id: badge
    kind: noteKind
    textFormat: Text.PlainText
    verticalAlignment: Text.AlignVCenter
    leftPadding: tokens.spacingMedium
    rightPadding: leftPadding
    topPadding: tokens.spacingTiny
    bottomPadding: topPadding
    color: tokens.textSecondary
    elide: Text.ElideRight
    Layout.minimumWidth: 0
    // Round up before the layout snaps fractional text widths to whole pixels.
    Layout.preferredWidth: Math.ceil(implicitWidth)
    Layout.maximumWidth: Layout.preferredWidth
    Layout.fillWidth: true
    background: Rectangle {
        radius: height / 2
        color: badge.tokens.neutralSoft
    }
    HoverHandler { id: hover }
    CompactToolTip {
        tokens: badge.tokens
        active: hover.hovered && badge.truncated
        text: badge.text
    }
}
