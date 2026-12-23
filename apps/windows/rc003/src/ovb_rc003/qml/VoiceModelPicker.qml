import QtQuick
import QtQuick.Layouts
import OvbRc003Settings 1.0

SelectionComboBox {
    id: picker
    required property string field
    readonly property var choice: SettingsController.modelOptions[field]
    objectName: field + "ModelPicker"
    Layout.fillWidth: true
    Layout.minimumWidth: 0
    model: choice.names
    currentIndex: choice.index
    Accessible.name: field === "speech" ? qsTr("识别模型") : qsTr("润色模型")
    onActivated: function(index) {
        SettingsController.editModel(field, choice.keys[index])
        currentIndex = Qt.binding(() => choice.index)
    }
    optionNotes: choice.notes
}
