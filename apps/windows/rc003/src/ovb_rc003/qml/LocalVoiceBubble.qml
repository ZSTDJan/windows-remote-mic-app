import QtQuick
import QtQuick.Controls
import QtQuick.Layouts
import OvbRc003Settings 1.0

Window {
    id: bubble
    objectName: "localVoiceBubble"
    required property var tokens
    signal retired()

    transientParent: null
    color: "transparent"
    flags: Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
           | Qt.WindowDoesNotAcceptFocus | Qt.NoDropShadowWindowHint
           | (showResult ? 0 : Qt.WindowTransparentForInput)

    property var area: SettingsController.voiceBubbleArea()
    property string phase: ""
    property string preview: ""
    property real level: 0
    property int seconds: 0
    property bool heard: false
    property bool loading: false
    property bool stalled: false
    property bool copyFailed: false
    // Kept only here, until explicitly copied/dismissed or the desktop exits.
    property var pending: []
    readonly property bool showResult: phase === "result" && pending.length > 0
    readonly property bool live: phase === "audio" && !stalled
    readonly property int inset: tokens.spacingLarge + tokens.spacingTiny
    readonly property int capsuleHeight: tokens.controlHeight + 2 * tokens.spacingMedium
    readonly property int safeWidth: Math.max(1, area.width - 2 * inset)
    readonly property string elapsed: Math.floor(seconds / 60) + ":" + ("0" + seconds % 60).slice(-2)

    width: Math.min(safeWidth, showResult ? 356 : Math.min(420,
        Math.max(168, label.implicitWidth + indicator.width + clock.width
            + 2 * inset + 2 * tokens.spacingLarge)))
    height: showResult ? result.implicitHeight + 2 * inset : capsuleHeight
    x: Math.round(area.x + (area.width - width) / 2)
    y: area.bottom - height - 2 * tokens.spacingLarge

    function restore() {
        dismissTimer.stop()
        if (pending.length) {
            phase = "result"
            copyFailed = false
            resultView.contentY = 0
            show()
        } else {
            hide()
            retired()
        }
    }

    function removeResult() {
        pending = pending.slice(1)
        restore()
    }

    function updateVoice(event) {
        const stage = event.stage
        if (stage === "audio") {
            phase = stage
            stalled = false
            seconds = event.seconds
            loading = event.loading
            level = event.level
            heard = heard || level > 0
            frameTimer.restart()
            return
        }
        if (stage === "preview" || stage === "slow") {
            preview = stage === "preview" ? event.text : ""
            return
        }
        frameTimer.stop()
        dismissTimer.stop()
        stalled = false
        level = 0
        if (stage === "waiting") {
            area = SettingsController.voiceBubbleArea()
            seconds = 0
            heard = false
            frameTimer.restart()
        }
        if (stage === "finishing" && phase === "finishing")
            return
        preview = ""
        if (["uncertain", "retained", "display", "original"].includes(stage)) {
            pending = pending.concat([{text: event.text, original: stage === "original",
                                        displayOnly: stage === "display", uncertain: stage === "uncertain"}])
            restore()
            return
        }
        if (stage === "cancelled") {
            restore()
            return
        }
        phase = stage
        if (!["waiting", "finishing", "loading", "pending", "online", "polishing"].includes(stage))
            dismissTimer.restart()
        show()
    }

    Timer {
        id: frameTimer
        interval: 900
        onTriggered: { bubble.stalled = true; bubble.level = 0 }
    }
    Timer {
        id: dismissTimer
        interval: bubble.phase === "done" ? 650 : 3500
        onTriggered: bubble.restore()
    }

    Rectangle {
        anchors.fill: parent
        color: bubble.showResult || tokens.darkMode ? tokens.surface : tokens.textPrimary
        radius: bubble.showResult ? tokens.cornerRadiusLarge : height / 2
        border.width: tokens.hairlineWidth
        border.color: bubble.showResult ? tokens.borderStrong : tokens.windowFrameBorder
    }

    Row {
        id: indicator
        visible: !bubble.showResult
        anchors.left: parent.left
        anchors.leftMargin: bubble.inset
        anchors.verticalCenter: parent.verticalCenter
        spacing: tokens.spacingTiny
        height: tokens.controlHeight
        Repeater {
            model: 5
            Rectangle {
                required property int index
                anchors.verticalCenter: parent.verticalCenter
                width: tokens.spacingTiny
                radius: width / 2
                height: width + (bubble.live ? bubble.level * (22 - Math.abs(2 - index) * 7) : 0)
                color: bubble.live || bubble.phase === "done" ? tokens.successColor
                       : dismissTimer.running ? tokens.voiceAccent : tokens.accent
                Behavior on height { NumberAnimation { duration: 65 } }
            }
        }
    }

    Text {
        id: label
        objectName: "localVoiceMessage"
        visible: !bubble.showResult
        anchors.left: indicator.right
        anchors.leftMargin: tokens.spacingLarge
        anchors.right: clock.left
        anchors.rightMargin: clock.visible ? tokens.spacingLarge : 0
        anchors.verticalCenter: parent.verticalCenter
        textFormat: Text.PlainText
        font.family: tokens.fontFamily
        font.pixelSize: tokens.fontSizeSection
        color: tokens.accentText
        elide: Text.ElideLeft
        horizontalAlignment: Text.AlignHCenter
        text: {
            if (bubble.stalled) return qsTr("等待遥控器的声音…")
            switch (bubble.phase) {
            case "waiting": return qsTr("正在打开麦克风…")
            case "audio":
                if (!bubble.heard) return qsTr("请开始说话")
                if (bubble.loading) return qsTr("正在收音，模型加载中")
                return bubble.preview || qsTr("正在收音")
            case "loading": return qsTr("正在加载本地模型…")
            case "finishing": return qsTr("正在转写…")
            case "online": return qsTr("正在在线识别…")
            case "polishing": return qsTr("正在润色…")
            case "unconfigured": return qsTr("请先在语音页配置服务密钥")
            case "onlineFailed": return qsTr("在线识别失败，请检查网络和服务设置")
            case "fallback": return qsTr("润色未完成，已输入原文")
            case "done": return qsTr("转写完成")
            case "noAudio": return qsTr("未收到遥控器声音，请重新按下语音键")
            case "interrupted": return qsTr("遥控器声音中断，请再说一次")
            case "busy": return qsTr("麦克风还没准备好，请稍后重试")
            case "pending": return qsTr("上一段仍在转写，请稍后再试")
            case "quiet": return qsTr("声音太轻或太短，请再说一次")
            case "empty": return qsTr("没听清，请再说一次")
            case "missing": return qsTr("请先在语音页下载识别组件")
            case "failed": return qsTr("转写失败，请在语音页检查组件")
            default: return ""
            }
        }
    }
    Text {
        id: clock
        anchors.right: parent.right
        anchors.rightMargin: bubble.inset
        anchors.verticalCenter: parent.verticalCenter
        visible: bubble.phase === "audio"
        text: visible ? bubble.elapsed : ""
        font.family: tokens.fontFamilyMono
        font.pixelSize: tokens.fontSizeBody
        color: tokens.accentText
        opacity: 0.75
    }

    ColumnLayout {
        id: result
        visible: bubble.showResult
        x: bubble.inset
        y: bubble.inset
        width: parent.width - 2 * bubble.inset
        spacing: tokens.spacingMedium
        RowLayout {
            Layout.fillWidth: true
            Text {
                Layout.fillWidth: true
                color: tokens.textSecondary
                font.family: tokens.fontFamily
                font.pixelSize: tokens.fontSizeBody
                wrapMode: Text.Wrap
                text: bubble.copyFailed ? qsTr("复制失败，请重试")
                    : bubble.showResult && bubble.pending[0].uncertain
                      ? qsTr("可能只输入了部分文字，请核对")
                      : bubble.showResult && bubble.pending[0].original ? qsTr("润色未完成，已保留原文")
                      : bubble.showResult && bubble.pending[0].displayOnly
                        ? qsTr("已显示全文，可复制") : qsTr("未自动输入，已保留全文")
            }
            DialogCloseButton {
                objectName: "localVoiceDismiss"
                tokens: bubble.tokens
                onCloseRequested: bubble.removeResult()
            }
        }
        Flickable {
            id: resultView
            Layout.fillWidth: true
            Layout.preferredHeight: Math.min(fullText.implicitHeight, tokens.controlHeight * 5)
            contentHeight: fullText.implicitHeight
            boundsBehavior: Flickable.StopAtBounds
            clip: true
            ScrollBar.vertical: ScrollBar {}
            Text {
                id: fullText
                objectName: "localVoiceResult"
                width: resultView.width - tokens.spacingLarge
                color: tokens.textPrimary
                font.family: tokens.fontFamily
                font.pixelSize: tokens.fontSizeSection
                textFormat: Text.PlainText
                wrapMode: Text.Wrap
                text: bubble.showResult ? bubble.pending[0].text : ""
            }
        }
        RowLayout {
            Layout.fillWidth: true
            Text {
                Layout.fillWidth: true
                font.family: tokens.fontFamily
                font.pixelSize: tokens.fontSizeBody
                color: tokens.textSecondary
                text: bubble.pending.length > 1 ? qsTr("还有 %1 条").arg(bubble.pending.length - 1) : ""
            }
            CompactButton {
                objectName: "localVoiceCopy"
                tokens: bubble.tokens
                highlighted: true
                text: qsTr("复制全文")
                onClicked: {
                    if (SettingsController.copyVoiceResult(fullText.text))
                        bubble.removeResult()
                    else
                        bubble.copyFailed = true
                }
            }
        }
    }
}
