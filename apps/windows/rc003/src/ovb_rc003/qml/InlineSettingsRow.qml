import QtQuick
import QtQuick.Layouts

Rectangle {
    id: root

    property var tokens
    property string titleText: ""
    property int stepNumber: 0
    property int minimumRowHeight: 43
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
    property Item baselineReference: null
    property bool alignTextBaseline: baselineReference !== null
    property alias editorData: editorRow.data
    default property alias actionData: actionRow.data

    color: "transparent"
    Layout.fillWidth: true
    implicitHeight: wrapDescription
        ? Math.max(minimumRowHeight, descriptionLabel.implicitHeight + rowLayout.anchors.topMargin
            + rowLayout.anchors.bottomMargin)
        : minimumRowHeight

    readonly property color statePillFill: !tokens ? "transparent"
        : Qt.colorEqual(stateColor, tokens.successColor) ? tokens.successSoft
        : Qt.colorEqual(stateColor, tokens.errorColor) ? tokens.errorSoft
        : Qt.colorEqual(stateColor, tokens.voiceAccent) ? tokens.warningSoft
        : Qt.colorEqual(stateColor, tokens.accent) ? tokens.accentSoft
        : tokens.neutralSoft

    readonly property color statePillBorder: !tokens ? "transparent"
        : Qt.colorEqual(stateColor, tokens.successColor) ? tokens.successBorder
        : Qt.colorEqual(stateColor, tokens.errorColor) ? tokens.errorBorder
        : Qt.colorEqual(stateColor, tokens.voiceAccent) ? tokens.warningBorder
        : Qt.colorEqual(stateColor, tokens.accent) ? tokens.accentBorder
        : tokens.neutralBorder

    function rowBaseline(item: Item): real {
        let baseline = item.baselineOffset
        for (let child = item; child && child !== root; child = child.parent)
            baseline += child.y
        return baseline
    }

    function textBaselineShift(item: Item): real {
        if (!alignTextBaseline || !item)
            return 0
        const target = baselineReference ? rowBaseline(baselineReference)
            : Math.floor((height + titleMetrics.ascent - titleMetrics.descent) / 2)
        return target - rowBaseline(item)
    }

    FontMetrics {
        id: titleMetrics
        font: titleLabel.font
    }

    RowLayout {
        id: rowLayout
        anchors.fill: parent
        anchors.leftMargin: root.tokens.rowHorizontalPadding
        anchors.rightMargin: root.tokens.rowHorizontalPadding
        anchors.topMargin: 6
        anchors.bottomMargin: 6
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
            Accessible.name: root.stepNumber ? root.stepNumber + ". " + text : text
            leftPadding: titleIcon.active ? titleIcon.width + root.tokens.spacingSmall : padding
            font.weight: root.titleFontWeight
            elide: Text.ElideRight
            transform: Translate { y: root.textBaselineShift(titleLabel) }
            Loader {
                id: titleIcon
                active: root.stepNumber > 0 || root.titleGlyph.length > 0 || root.titleIconComponent !== null
                width: root.stepNumber ? root.tokens.stepSize : root.tokens.iconSize
                height: width
                anchors.left: parent.left
                anchors.verticalCenter: parent.verticalCenter
                sourceComponent: root.stepNumber ? stepBadge : root.titleIconComponent || glyphIcon
            }
            Component {
                id: stepBadge
                Rectangle {
                    objectName: root.objectName + "_step"
                    readonly property bool ready: root.stateText.length > 0
                        && Qt.colorEqual(root.stateColor, root.tokens.successColor)
                    color: ready ? root.tokens.successSoft : root.tokens.neutralSoft
                    radius: width / 2
                    UiLabel {
                        tokens: root.tokens
                        anchors.centerIn: parent
                        verticalAlignment: Text.AlignVCenter
                        text: root.stepNumber
                        font.pixelSize: tokens.fontSizeControl
                        font.weight: Font.DemiBold
                        color: parent.ready ? tokens.successColor : tokens.textSecondary
                    }
                }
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
            readonly property real columnWidth: root.stateColumnWidth > 0
                ? root.stateColumnWidth : stateLabel.implicitWidth + root.tokens.spacingMedium * 2
            visible: root.stateText.length > 0 || root.stateColumnWidth > 0
            implicitHeight: root.tokens.statePillHeight
            baselineOffset: stateLabel.baselineOffset
            Layout.preferredWidth: columnWidth
            Layout.minimumWidth: columnWidth
            Layout.maximumWidth: columnWidth
            Layout.alignment: Qt.AlignVCenter

            Rectangle {
                objectName: root.objectName.length > 0
                    ? root.objectName + "_statePill" : ""
                visible: root.stateText.length > 0
                anchors.left: parent.left
                anchors.right: parent.right
                anchors.verticalCenter: parent.verticalCenter
                height: root.tokens.statePillHeight
                radius: height / 2
                color: root.statePillFill
                border.width: root.tokens.hairlineWidth
                border.color: root.statePillBorder
            }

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
                horizontalAlignment: Text.AlignHCenter
                verticalAlignment: Text.AlignVCenter
                fontSizeMode: Text.HorizontalFit
                minimumPixelSize: 9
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
