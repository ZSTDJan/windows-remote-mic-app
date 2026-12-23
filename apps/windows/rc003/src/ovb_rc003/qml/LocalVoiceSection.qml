import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

SectionFrame {
    id: root
    objectName: "localVoiceSection"
    required property bool routeEditable
    required property int settingsStateColumnWidth
    required property int settingsActionColumnWidth
    readonly property var lastFocusItem: componentRow.lastFocusItem
    signal configureService()
    horizontalPadding: 0
    verticalPadding: 4
    contentSpacing: 0

    RowLayout {
        Layout.fillWidth: true
        spacing: tokens.spacingMedium
        SettingsSectionTitle {
            objectName: "localVoiceSectionTitle"
            Layout.fillWidth: false
            tokens: root.tokens
            text: qsTr("语音识别")
        }
        SettingsBadge {
            tokens: root.tokens
            text: SettingsController.activeRemoteLabel
            objectName: "localVoiceDeviceBadge"
            Layout.rightMargin: tokens.rowHorizontalPadding
        }
        Item { Layout.fillWidth: true; Layout.preferredWidth: 0 }
    }
    VoiceModelRow {
        id: componentRow
        objectName: "localVoiceComponentRow"
        field: "speech"
        tokens: root.tokens
        titleText: qsTr("识别模型")
        routeEditable: root.routeEditable
        stateColumnWidth: root.settingsStateColumnWidth
        buttonWidth: root.settingsActionColumnWidth
        onConfigureService: root.configureService()
    }
    UiLabel {
        objectName: "speechModelNote"
        tokens: root.tokens
        kind: noteKind
        Layout.fillWidth: true
        Layout.leftMargin: tokens.rowHorizontalPadding + componentRow.titleWidth + tokens.spacingSmall
        Layout.rightMargin: tokens.rowHorizontalPadding
        Layout.bottomMargin: tokens.spacingSmall
        wrapMode: Text.Wrap
        text: componentRow.choice.note + (componentRow.localStorage ? qsTr(" · 已占 %1").arg(componentRow.localStorage) : "")
    }
}
