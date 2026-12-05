import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root

    property var tokens
    property string titleText: ""
    property string titleGlyph: ""
    property Component titleIconComponent: null
    property int titleFontWeight: Font.Medium
    property string descriptionText: ""
    property string descriptionObjectName: ""
    property bool descriptionNeverElide: false
    property bool wrapDescription: false
    property string stateText: ""
    property color stateColor: tokens.textSecondary
    property int titleWidth: 72
    property real editorColumnWidth: 0
    property bool editorColumnVisible: editorRow.children.length > 0
    property int stateColumnWidth: 0
    property int actionColumnWidth: 0
    property bool showDivider: true
    property bool alignTextBaseline: false
    property alias editorData: editorRow.data
    default property alias actionData: actionRow.data

    color: "transparent"
    Layout.fillWidth: true
    implicitHeight: wrapDescription
        ? Math.max(42, descriptionLabel.implicitHeight + rowLayout.anchors.topMargin
            + rowLayout.anchors.bottomMargin)
        : 42

    function textBaselineShift(item: Item): real {
        if (!alignTextBaseline || !item)
            return 0
        // Center the text band on a whole logical pixel using the title font.
        const rowBaseline = Math.floor((height + titleMetrics.ascent - titleMetrics.descent) / 2)
        let baseline = item.baselineOffset
        for (let child = item; child && child !== root; child = child.parent)
            baseline += child.y
        return rowBaseline - baseline
    }

    FontMetrics {
        id: titleMetrics
        font: titleLabel.font
    }

    RowLayout {
        id: rowLayout
        anchors.fill: parent
        anchors.leftMargin: 10
        anchors.rightMargin: 10
        anchors.topMargin: 5
        anchors.bottomMargin: 5
        spacing: root.tokens.spacingSmall

        UiLabel {
            id: titleLabel
            objectName: root.objectName.length > 0
                ? root.objectName + "_titleLabel" : ""
            tokens: root.tokens
            kind: bodyKind
            Layout.preferredWidth: root.titleWidth
            Layout.minimumWidth: root.titleWidth
            Layout.maximumWidth: root.titleWidth
            Layout.alignment: Qt.AlignVCenter
            text: root.titleText
            leftPadding: titleIcon.active ? titleIcon.width + root.tokens.spacingSmall : padding
            font.weight: root.titleFontWeight
            elide: Text.ElideRight
            transform: Translate { y: root.textBaselineShift(titleLabel) }
            Loader {
                id: titleIcon
                active: root.titleGlyph.length > 0 || root.titleIconComponent !== null
                width: root.tokens.iconSize
                height: root.tokens.iconSize
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                sourceComponent: root.titleIconComponent || glyphIcon
            }
            Component {
                id: glyphIcon
                IconGlyph {
                    objectName: root.objectName + "_titleIcon"
                    tokens: root.tokens
                    glyph: root.titleGlyph
                }
            }
            HoverHandler { id: titleHover }
            CompactToolTip {
                tokens: root.tokens
                active: titleHover.hovered && titleLabel.truncated
                text: root.titleText
            }
        }

        RowLayout {
            id: editorRow
            objectName: root.objectName.length > 0
                ? root.objectName + "_editorColumn" : ""
            visible: root.editorColumnVisible
            spacing: root.tokens.spacingSmall
            Layout.fillWidth: visible && root.editorColumnWidth <= 0
            Layout.preferredWidth: root.editorColumnWidth > 0
                ? root.editorColumnWidth : implicitWidth
            Layout.minimumWidth: root.editorColumnWidth > 0
                ? root.editorColumnWidth : 0
            Layout.maximumWidth: root.editorColumnWidth > 0
                ? root.editorColumnWidth : 16777215
            Layout.alignment: Qt.AlignVCenter
        }

        UiLabel {
            id: descriptionLabel
            objectName: root.descriptionObjectName.length > 0
                ? root.descriptionObjectName
                : root.objectName.length > 0
                    ? root.objectName + "_descriptionLabel" : ""
            visible: root.descriptionText.length > 0
            tokens: root.tokens
            kind: noteKind
            Layout.fillWidth: true
            Layout.minimumWidth: root.descriptionNeverElide && !root.wrapDescription
                ? implicitWidth : 0
            Layout.alignment: Qt.AlignVCenter
            text: root.descriptionText
            wrapMode: root.wrapDescription ? Text.Wrap : Text.NoWrap
            elide: root.descriptionNeverElide || root.wrapDescription ? Text.ElideNone : Text.ElideRight
            transform: Translate { y: root.textBaselineShift(descriptionLabel) }
            HoverHandler { id: descriptionHover }
            CompactToolTip {
                tokens: root.tokens
                active: descriptionHover.hovered && descriptionLabel.truncated
                text: root.descriptionText
            }
        }

        Item {
            visible: !descriptionLabel.visible
                && (!editorRow.visible || root.editorColumnWidth > 0)
            Layout.fillWidth: true
        }

        Item {
            id: stateColumn
            objectName: root.objectName.length > 0
                ? root.objectName + "_stateColumn" : ""
            readonly property real columnWidth: Math.max(
                root.stateColumnWidth,
                stateLabel.implicitWidth
            )
            visible: root.stateText.length > 0 || root.stateColumnWidth > 0
            implicitHeight: stateLabel.implicitHeight
            baselineOffset: stateLabel.baselineOffset
            Layout.preferredWidth: columnWidth
            Layout.minimumWidth: columnWidth
            Layout.maximumWidth: columnWidth
            Layout.alignment: Qt.AlignVCenter

            UiLabel {
                id: stateLabel
                objectName: root.objectName.length > 0
                    ? root.objectName + "_stateLabel" : ""
                anchors.fill: parent
                tokens: root.tokens
                kind: noteKind
                text: root.stateText
                color: root.stateColor
                font.weight: Font.Medium
                horizontalAlignment: root.stateColumnWidth > 0
                    ? Text.AlignRight : Text.AlignLeft
                verticalAlignment: Text.AlignVCenter
                wrapMode: Text.NoWrap
                elide: Text.ElideNone
            }
        }

        RowLayout {
            id: actionRow
            objectName: root.objectName.length > 0
                ? root.objectName + "_actionColumn" : ""
            readonly property real columnWidth: root.actionColumnWidth > 0
                ? root.actionColumnWidth : implicitWidth
            spacing: root.tokens.spacingSmall
            Layout.preferredWidth: columnWidth
            Layout.minimumWidth: columnWidth
            Layout.maximumWidth: columnWidth
            Layout.alignment: Qt.AlignRight | Qt.AlignVCenter
        }
    }

    SettingsRowDivider {
        objectName: root.objectName + "_divider"
        tokens: root.tokens
        visible: root.showDivider
    }
}
