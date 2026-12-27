import QtQuick
import QtQuick.Controls
import QtQuick.Layouts

Window {
    id: root
    objectName: "tutorialWindow"
    required property var tokens
    required property var deviceNames
    title: qsTr("无线麦 · 使用教程")
    transientParent: null
    modality: Qt.NonModal
    color: tokens.background
    minimumWidth: 360
    minimumHeight: 320
    width: 580
    height: 700
    signal openPageRequested(int index)

    component Chapter: SectionFrame {
        id: chapter
        required property string ordinal
        required property string caption
        tokens: root.tokens
        Layout.fillWidth: true
        horizontalPadding: tokens.rowHorizontalPadding
        contentSpacing: 0

        UiLabel {
            objectName: chapter.objectName + "Title"
            tokens: chapter.tokens
            Layout.fillWidth: true
            kind: sectionTitleKind
            font.weight: Font.Bold
            text: chapter.ordinal + "、" + chapter.caption
        }
    }

    component Step: Item {
        id: step
        required property string number
        property string heading: ""
        required property string body
        property string detail: ""
        property bool showDivider: true
        property bool boldEndpoints: false
        property string destination: ""
        property int page: -1
        property Item previous: null
        property Item next: null
        property alias action: go
        property alias extraContent: lines.data
        readonly property real textIndent: marker.width + root.tokens.spacingSmall
        Layout.fillWidth: true
        implicitHeight: lines.implicitHeight + root.tokens.spacingMedium * (showDivider ? 2 : 1)

        ColumnLayout {
            id: lines
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            anchors.topMargin: root.tokens.spacingMedium
            spacing: root.tokens.spacingTiny

            RowLayout {
                Layout.fillWidth: true
                spacing: root.tokens.spacingSmall
                UiLabel {
                    id: marker
                    objectName: step.objectName + "Number"
                    tokens: root.tokens
                    Layout.minimumWidth: tokens.stepSize
                    Layout.alignment: Qt.AlignBaseline
                    text: step.number
                    color: tokens.accent
                    font.weight: Font.Bold
                }
                UiLabel {
                    objectName: step.objectName + (step.heading ? "Heading" : "Body")
                    tokens: root.tokens
                    Layout.fillWidth: true
                    Layout.minimumWidth: 0
                    Layout.alignment: Qt.AlignBaseline
                    text: step.heading || step.body
                    wrapMode: Text.Wrap
                    font.weight: step.heading ? Font.Bold : Font.Normal
                }
                CompactButton {
                    id: go
                    visible: step.page >= 0
                    objectName: step.objectName + "Action"
                    tokens: root.tokens
                    compactMinimumWidth: tokens.buttonWidth4Chars
                    text: step.destination
                    KeyNavigation.backtab: step.previous
                    KeyNavigation.tab: step.next
                    onClicked: root.openPageRequested(step.page)
                    onActiveFocusChanged: {
                        if (!activeFocus)
                            return
                        const viewport = scroll.contentItem
                        const top = step.mapToItem(content, 0, 0).y
                        if (top < viewport.contentY)
                            viewport.contentY = Math.max(0, top)
                        else if (top + step.height > viewport.contentY + viewport.height)
                            viewport.contentY = Math.min(root.scrollLimit,
                                top + step.height + root.tokens.pageVerticalPadding - viewport.height)
                    }
                }
            }
            UiLabel {
                objectName: step.heading ? step.objectName + "Body" : ""
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                Layout.leftMargin: step.textIndent
                visible: step.heading.length > 0
                text: step.heading ? step.body : ""
                textFormat: step.boldEndpoints ? Text.StyledText : Text.PlainText
                wrapMode: Text.Wrap
            }
            UiLabel {
                objectName: step.objectName + "Detail"
                tokens: root.tokens
                Layout.fillWidth: true
                Layout.minimumWidth: 0
                Layout.leftMargin: step.textIndent
                visible: text.length > 0
                text: step.detail
                textFormat: step.boldEndpoints ? Text.StyledText : Text.PlainText
                wrapMode: Text.Wrap
            }
        }

        SettingsRowDivider {
            objectName: step.objectName + "_divider"
            tokens: root.tokens
            visible: step.showDivider
        }
    }

    // These shortcuts only scroll the guide. The page buttons below are the
    // only actions that can change the main window.
    readonly property var sections: [requirements, voice, trial, limits]
    readonly property real scrollLimit: Math.max(0, scroll.contentHeight - scroll.availableHeight)
    readonly property int currentSection: {
        const y = scroll.contentItem.contentY
        if (y <= 0)
            return 0
        if (y >= scrollLimit - 1)
            return sections.length - 1
        for (let i = sections.length - 1; i > 0; --i) {
            if (y >= sections[i].y - 1)
                return i
        }
        return 0
    }

    function showSection(index) {
        scroll.contentItem.cancelFlick()
        scroll.contentItem.contentY = Math.min(scrollLimit, sections[index].y)
    }

    SectionFrame {
        id: contents
        objectName: "tutorialContents"
        tokens: root.tokens
        fillColor: tokens.segmentedTrack
        anchors.top: parent.top
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.topMargin: tokens.pageVerticalPadding
        anchors.leftMargin: tokens.pageHorizontalPadding
        anchors.rightMargin: tokens.pageHorizontalPadding
        horizontalPadding: tokens.spacingTiny
        verticalPadding: tokens.spacingTiny
        radius: tokens.cornerRadiusSmall

        RowLayout {
            Layout.fillWidth: true
            spacing: root.tokens.spacingTiny
            Repeater {
                id: shortcuts
                model: root.sections
                CompactButton {
                    required property int index
                    required property var modelData
                    objectName: "tutorialShortcut" + index
                    tokens: root.tokens
                    Layout.fillWidth: true
                    Layout.preferredWidth: 1
                    text: modelData.caption
                    segmentedItem: true
                    highlighted: root.currentSection === index
                    subduedText: !highlighted
                    Accessible.checkable: true
                    Accessible.checked: highlighted
                    onClicked: root.showSection(index)
                }
            }
        }
    }

    ScrollView {
        id: scroll
        objectName: "tutorialScroll"
        anchors.top: contents.bottom
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        clip: true
        contentWidth: availableWidth
        // Wait for wrapping to settle before aligning the last section on tall screens.
        Binding on contentHeight {
            delayed: true
            value: Math.max(content.implicitHeight + root.tokens.pageVerticalPadding * 2,
                            limits.y + scroll.availableHeight)
        }
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

        ColumnLayout {
            id: content
            objectName: "tutorialPageContent"
            width: Math.max(0, scroll.availableWidth - root.tokens.pageHorizontalPadding * 2)
            x: root.tokens.pageHorizontalPadding
            y: root.tokens.pageVerticalPadding
            spacing: root.tokens.spacingMedium

            Chapter {
                id: requirements
                objectName: "tutorialChapterA"
                ordinal: qsTr("一")
                caption: qsTr("连遥控器")

                Step {
                    id: supportedDevices
                    objectName: "tutorialRequirements"
                    number: "A1"
                    heading: qsTr("支持的设备")
                    body: qsTr("%1（语音有 60s 限制，仅支持按住型说话）").arg(root.deviceNames[0])
                    detail: qsTr("%1（见下图）\n请核对电池仓型号。不同版本的语音模式和时长有差异，部分版本仅支持按住说话，单次约 15 秒。").arg(root.deviceNames[1])
                    extraContent: Image {
                        objectName: "tutorialBatteryPhoto"
                        source: "images/chromecast-battery-compartments.jpg"
                        Layout.leftMargin: supportedDevices.textIndent
                        Layout.topMargin: root.tokens.spacingTiny
                        Layout.fillWidth: true
                        Layout.maximumWidth: 240
                        Layout.preferredHeight: Math.round(width * sourceSize.height / Math.max(1, sourceSize.width))
                        fillMode: Image.PreserveAspectFit
                        mipmap: true
                        Accessible.role: Accessible.Graphic
                        Accessible.name: qsTr("谷歌遥控器电池仓对照")
                    }
                }
                Step {
                    id: devices
                    objectName: "tutorialDevice"
                    number: "A2"
                    heading: qsTr("遥控连电脑")
                    body: qsTr("打开电脑「蓝牙设置」连接对应遥控。")
                    detail: qsTr("小米长按「主页键 + 菜单键」重置，谷歌长按「返回键 + 主页」重置。")
                    destination: qsTr("打开设备")
                    page: 0
                    previous: shortcuts.itemAt(3)
                    next: buttons.action
                }
                Step {
                    objectName: "tutorialConnection"
                    number: "A3"
                    heading: qsTr("遥控连接软件")
                    body: qsTr("无线麦的「设备页」，点「选择设备」，选中刚配对的遥控器。")
                    detail: qsTr("点「使用此设备」，再点「连接遥控」。如提示开启蓝牙详细事件，请允许。")
                }
                Step {
                    id: buttons
                    objectName: "tutorialButtons"
                    number: "A4"
                    heading: qsTr("测试按键")
                    body: qsTr("在无线麦的「按键页」，点「测试遥控器按键」，测试各按键。")
                    destination: qsTr("打开按键")
                    page: 1
                    previous: devices.action
                    next: voiceEntry.action
                    showDivider: false
                }
            }

            Chapter {
                id: voice
                objectName: "tutorialChapterB"
                ordinal: qsTr("二")
                caption: qsTr("语音转文字")

                Step {
                    id: voiceEntry
                    objectName: "tutorialVoice"
                    number: "B1"
                    heading: qsTr("方式 1：输入法自带的语音功能转写（支持润色总结）")
                    body: qsTr("目前支持 4 种。此方式需安装额外的虚拟声卡，详见第 3 步。")
                    destination: qsTr("打开语音")
                    page: 2
                    previous: buttons.action
                    next: help.action
                }
                Step {
                    objectName: "tutorialLocal"
                    number: "B2"
                    heading: qsTr("方式 2：模型转写（无需输入法或虚拟声卡）")
                    body: qsTr("在语音页选「模型转写」。本地模型点「下载组件」（默认 Qwen 模型，约 870 M），下载后可离线转写。在线识别需配置密钥。润色可单独开启。")
                }
                Step {
                    objectName: "tutorialCable"
                    number: "B3"
                    heading: qsTr("虚拟声卡")
                    boldEndpoints: true
                    body: qsTr("1. 点「安装音频」，首次安装后重启电脑。然后点「选推荐端点」，选择 <b>CABLE&nbsp;Input</b>。")
                    detail: qsTr("2. 在所用的输入法界面中找到“麦克风”设置，选择 <b>CABLE&nbsp;Output</b>。")
                }
                Step {
                    objectName: "tutorialIme"
                    number: "B4"
                    heading: qsTr("输入法设置")
                    body: qsTr("确保输入法界面中的“语音唤起快捷键”与无线麦界面中的快捷键一致。")
                    detail: qsTr("Chatterfly 不用设快捷键。")
                }
                Step {
                    objectName: "tutorialApps"
                    number: "B5"
                    heading: qsTr("其他语音方式：调用软件内的自带语音")
                    body: qsTr("选按住型，在「应用自带语音」里打开对应软件开关。")
                    detail: qsTr("目前支持豆包、WorkBuddy 和 Codex（具体模式以原生软件为准）。")
                    showDivider: false
                }
            }

            Chapter {
                id: trial
                objectName: "tutorialChapterC"
                ordinal: qsTr("三")
                caption: qsTr("常见问题")

                Step {
                    objectName: "tutorialTrial"
                    number: "C1"
                    heading: qsTr("试话筒收音")
                    body: qsTr("在设备页找到「话筒测试」，点「开始测试」，按住话筒键说一句。")
                    detail: qsTr("没通过先检查连接。通过后，打开记事本试试能不能打出字。")
                }
                Step {
                    objectName: "tutorialTroubleshooting"
                    number: "C2"
                    heading: qsTr("说话没出字")
                    body: qsTr("核对麦克风权限和两处端点，点「检查虚拟声卡」。")
                    detail: qsTr("本地模型点「检查修复」。气泡里有字可点「复制全文」。")
                }
                Step {
                    objectName: "tutorialBluetooth"
                    number: "C3"
                    heading: qsTr("连不上")
                    body: qsTr("按方向键唤醒遥控器。列表里找不到时，点「刷新」。")
                    detail: qsTr("部分 pdd 的低价蓝牙适配器可能断连。")
                }
                Step {
                    objectName: "tutorialKeysHelp"
                    number: "C4"
                    heading: qsTr("谷歌按键没反应或提示「按键数据不完整」")
                    body: qsTr("保持连接，先结束录音和按键测试。到「支持」页，在「备用按键驱动」一栏点「安装驱动」。")
                    detail: qsTr("按系统提示操作后，到「按键」页点「测试遥控器按键」。")
                }
                Step {
                    objectName: "tutorialRestart"
                    number: "C5"
                    heading: qsTr("重启电脑")
                    body: qsTr("装好 VB-CABLE 要重启。换驱动看系统提示。")
                    detail: qsTr("只提示重启服务时，在设备页点「重新连接」，无需重启电脑。")
                }
                Step {
                    id: help
                    objectName: "tutorialSupport"
                    number: "C6"
                    heading: qsTr("反馈问题")
                    body: qsTr("在支持页打开「诊断日志」，再试一次，点「导出日志」。")
                    detail: qsTr("反馈时附上 ZIP、出错时间和操作步骤。")
                    destination: qsTr("打开支持")
                    page: 3
                    previous: voiceEntry.action
                    next: shortcuts.itemAt(0)
                    showDivider: false
                }
            }

            Chapter {
                id: limits
                objectName: "tutorialChapterD"
                ordinal: qsTr("四")
                caption: qsTr("使用须知")

                Step {
                    objectName: "tutorialSystem"
                    number: "D1"
                    body: qsTr("电脑系统 64 位 Win10（1809 起）或 Win11。")
                }
                Step {
                    objectName: "tutorialPermission"
                    number: "D2"
                    body: qsTr("无线麦需要管理员权限，提示时选「是」。")
                }
                Step {
                    objectName: "tutorialSecurity"
                    number: "D3"
                    body: qsTr("安全软件可能会误杀，打不开时查安全软件的拦截和隔离记录。")
                }
                Step {
                    objectName: "tutorialManaged"
                    number: "D4"
                    body: qsTr("网安软件可能拦截驱动安装，请找管理员。")
                }
                Step {
                    objectName: "tutorialGames"
                    number: "D5"
                    body: qsTr("游戏反作弊软件可能会误杀导致封号。")
                    showDivider: false
                }
            }
        }
    }
}
