import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

SettingsDialog {
    id: dialog
    objectName: "modelServiceDialog"
    property string field: "speech"
    readonly property var options: SettingsController.modelOptions
    readonly property var service: options[field]
    readonly property bool details: ["custom", "aliyun"].includes(service.id)
    readonly property bool busy: !!options.testing || SettingsController.voiceRuntimeBusy
    property string error: ""
    property bool removing: false
    title: service.name
    function configure(which) {
        field = which
        endpoint.text = service.url
        model.text = service.model
        secret.clear()
        removing = false
        error = ""
        open()
    }
    function save(remove) {
        if (!SettingsController.configureModelService(service.id, endpoint.text.trim(), model.text.trim(), secret.text.trim(), remove)) {
            error = qsTr("保存失败。请检查密钥和地址，修改地址后需要重新填写密钥。")
            return false
        }
        secret.clear()
        error = ""
        removing = false
        return true
    }
    onClosed: secret.clear()
    contentItem: ColumnLayout {
        spacing: dialog.tokens.spacingMedium
        DialogInfo {
            tokens: dialog.tokens
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            text: (dialog.field === "speech" ? qsTr("使用时会把录音发给此服务识别。")
                : qsTr("使用时会把文字、完整指令和词条发给此服务润色。"))
                + qsTr("可能产生费用。密钥由当前 Windows 账户保护。")
        }
        CompactTextField {
            id: endpoint
            objectName: "modelEndpoint"
            visible: dialog.details
            tokens: dialog.tokens
            Layout.fillWidth: true
            enabled: !dialog.busy
            placeholderText: dialog.service.id === "aliyun" ? qsTr("百炼接口地址，留空使用北京公共地址")
                : qsTr("HTTPS 接口地址，例如 https://example.com/v1")
            Accessible.name: qsTr("接口地址")
        }
        CompactTextField {
            id: model
            objectName: "serviceModelName"
            visible: dialog.details
            tokens: dialog.tokens
            Layout.fillWidth: true
            enabled: !dialog.busy
            placeholderText: dialog.service.id === "aliyun" ? qsTr("模型名称，默认 qwen-plus") : qsTr("模型名称")
            Accessible.name: qsTr("模型名称")
        }
        CompactTextField {
            id: secret
            objectName: "serviceSecret"
            tokens: dialog.tokens
            Layout.fillWidth: true
            enabled: !dialog.busy
            echoMode: TextInput.Password
            inputMethodHints: Qt.ImhHiddenText | Qt.ImhNoPredictiveText
            placeholderText: dialog.service.configured ? qsTr("密钥已保存，留空不更换") : qsTr("API 密钥")
            Accessible.name: qsTr("API 密钥")
        }
        RowLayout {
            Layout.fillWidth: true
            CompactButton {
                objectName: "testModelConnection"
                tokens: dialog.tokens
                text: qsTr("测试连接")
                enabled: !dialog.busy && dialog.service.configured && !secret.text.length
                    && (!dialog.details || (endpoint.text === dialog.service.url && model.text === dialog.service.model))
                onClicked: SettingsController.testModelService(dialog.service.id)
            }
            UiLabel {
                tokens: dialog.tokens
                Layout.fillWidth: true
                kind: noteKind
                wrapMode: Text.Wrap
                text: dialog.service.test || qsTr("保存后可测试，仅查询模型列表。")
            }
        }
        DialogInfo {
            tokens: dialog.tokens
            Layout.fillWidth: true
            wrapMode: Text.Wrap
            visible: text.length > 0
            color: tokens.errorColor
            text: dialog.error || (dialog.removing ? qsTr("移除后需重新配置才能使用。") : "")
        }
    }
    footer: SettingsDialogFooter {
        tokens: dialog.tokens
        CompactButton {
            tokens: dialog.tokens
            objectName: "removeServiceKey"
            text: dialog.removing ? qsTr("确认移除") : qsTr("移除密钥")
            visible: dialog.service.configured
            enabled: !dialog.busy
            onClicked: {
                if (!dialog.removing) dialog.removing = true
                else if (dialog.save(true)) dialog.close()
            }
        }
        Item { Layout.fillWidth: true }
        CompactButton {
            tokens: dialog.tokens
            objectName: "closeService"
            text: qsTr("关闭")
            onClicked: dialog.reject()
        }
        CompactButton {
            objectName: "saveService"
            tokens: dialog.tokens
            highlighted: true
            text: qsTr("同意并保存")
            enabled: !dialog.busy
            onClicked: {
                if (dialog.save(false)) {
                    endpoint.text = dialog.service.url
                    model.text = dialog.service.model
                }
            }
        }
    }
}
