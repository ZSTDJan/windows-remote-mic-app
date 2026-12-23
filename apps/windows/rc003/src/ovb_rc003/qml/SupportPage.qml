import QtQuick
import QtQuick.Controls
import QtQuick.Dialogs
import QtQuick.Layouts
import OvbRc003Settings 1.0

Item {
    id: root
    property var tokens
    property var backTabTarget
    property var tabTarget
    readonly property var firstFocusItem: exportLink.enabled ? exportLink : locationLink
    readonly property var lastFocusItem: uninstallButton.visible ? uninstallButton : shixuLine
    readonly property Item postLogFocusItem: backupDriverInstall.visible && backupDriverInstall.enabled
        ? backupDriverInstall
        : backupDriverUninstall.visible && backupDriverUninstall.enabled ? backupDriverUninstall : qqValue

    function refreshBackupDriver() {
        if (visible && SettingsController.chromecastEnhancedKeysOption)
            SettingsController.refreshXiaomiButtonDriver()
    }

    onVisibleChanged: refreshBackupDriver()
    Component.onCompleted: refreshBackupDriver()
    Connections {
        target: SettingsController
        function onRemoteSelectionChanged() { root.refreshBackupDriver() }
        function onBridgeConnectedChanged() { root.refreshBackupDriver() }
    }

    component FeedbackRow: InlineSettingsRow {
        tokens: root.tokens
        titleWidth: tokens.buttonWidth2Chars
        alignTextBaseline: true
    }

    component ContactValue: TextInput {
        id: contact
        required property FeedbackRow feedbackRow
        readOnly: true
        selectByMouse: true
        activeFocusOnTab: true
        font.family: root.tokens.fontFamily
        font.pixelSize: root.tokens.fontSizeSmall
        color: root.tokens.textSecondary
        leftPadding: root.tokens.spacingMedium
        rightPadding: leftPadding
        topPadding: root.tokens.spacingTiny
        bottomPadding: topPadding
        Rectangle {
            z: -1
            anchors.fill: parent
            radius: root.tokens.cornerRadiusControl
            color: root.tokens.infoSurface
            border.width: root.tokens.hairlineWidth
            border.color: contact.activeFocus ? root.tokens.accent : root.tokens.border
        }
        transform: Translate { y: contact.feedbackRow.textBaselineShift(contact) }
        onActiveFocusChanged: if (activeFocus) selectAll()
    }

    component FeedbackLink: CompactButton {
        id: link
        required property FeedbackRow feedbackRow
        tokens: root.tokens
        transform: Translate { y: link.feedbackRow.textBaselineShift(link.contentItem) }
    }

    component ProjectLine: UiLabel {
        id: projectLine
        required property url target
        required property string linkTitle
        tokens: root.tokens
        Layout.fillWidth: true
        textFormat: Text.StyledText
        wrapMode: Text.Wrap
        linkColor: tokens.accentForeground
        activeFocusOnTab: true
        Accessible.role: Accessible.Link
        Accessible.name: linkTitle
        Accessible.onPressAction: openProject()
        function openProject() {
            SettingsController.reportSupportProjectOpened(Qt.openUrlExternally(target))
        }
        onLinkActivated: openProject()
        Keys.onReturnPressed: openProject()
        Keys.onEnterPressed: openProject()
        HoverHandler {
            cursorShape: projectLine.hoveredLink ? Qt.PointingHandCursor : Qt.ArrowCursor
        }
        background: Rectangle {
            color: "transparent"
            border.color: root.tokens.accent
            border.width: projectLine.activeFocus ? 1 : 0
            radius: root.tokens.cornerRadiusControl
        }
    }

    component SponsorCode: Rectangle {
        required property url imageSource
        readonly property bool ready: codeImage.status === Image.Ready
        implicitWidth: 76
        implicitHeight: implicitWidth
        color: "white"
        radius: root.tokens.cornerRadiusControl
        border.width: root.tokens.hairlineWidth
        border.color: root.tokens.border
        Accessible.role: Accessible.Graphic
        Image {
            id: codeImage
            anchors.fill: parent
            anchors.margins: 5
            source: parent.imageSource
            fillMode: Image.PreserveAspectFit
            mipmap: true
        }
    }

    FileDialog {
        id: logExportDialog
        objectName: "logExportDialog"
        title: qsTr("导出诊断报告")
        fileMode: FileDialog.SaveFile
        nameFilters: [qsTr("ZIP 压缩文件 (*.zip)")]
        defaultSuffix: "zip"
        function restoreFocus() {
            Qt.callLater(function() {
                if (!root.visible)
                    return
                if (root.Window.window)
                    root.Window.window.requestActivate()
                const target = exportLink.enabled ? exportLink : locationLink
                target.forceActiveFocus()
            })
        }
        onAccepted: {
            SettingsController.exportLogs(selectedFile)
            restoreFocus()
        }
        onRejected: restoreFocus()
    }

    ScrollView {
        id: scroll
        anchors.fill: parent
        clip: true
        contentWidth: availableWidth
        contentHeight: content.implicitHeight + root.tokens.pageVerticalPadding * 2
        ScrollBar.horizontal.policy: ScrollBar.AlwaysOff

        ColumnLayout {
            id: content
            objectName: "supportPageContent"
            width: Math.max(0, scroll.availableWidth - root.tokens.pageHorizontalPadding * 2)
            x: root.tokens.pageHorizontalPadding
            y: root.tokens.pageVerticalPadding
            spacing: root.tokens.spacingMedium

            SectionFrame {
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: 4
                contentSpacing: 0

                RowLayout {
                    Layout.fillWidth: true
                    spacing: root.tokens.spacingMedium

                    SettingsSectionTitle {
                        objectName: "supportFeedbackSectionTitle"
                        tokens: root.tokens
                        Layout.fillWidth: false
                        Layout.alignment: Qt.AlignBaseline
                        text: qsTr("问题反馈")
                    }

                    UiLabel {
                        objectName: "supportLogUsageNotice"
                        tokens: root.tokens
                        kind: warningNoticeKind
                        Layout.fillWidth: true
                        Layout.alignment: Qt.AlignBaseline
                        Layout.rightMargin: root.tokens.rowHorizontalPadding
                        Layout.topMargin: root.tokens.spacingSmall
                        Layout.bottomMargin: root.tokens.spacingSmall
                        wrapMode: Text.Wrap
                        text: qsTr("稳定使用后，可自行关闭日志开关，反馈时需要提前打开记录问题。")
                    }
                }

                FeedbackRow {
                    id: diagnosticRow
                    objectName: "diagnosticTraceRow"
                    titleText: qsTr("诊断日志")
                    descriptionText: qsTr("请描述问题和发生时间，并附上导出的 ZIP 日志。")
                    FeedbackLink {
                        id: exportLink
                        objectName: "supportExportLink"
                        feedbackRow: diagnosticRow
                        text: SettingsController.logExportBusy ? qsTr("导出中…") : qsTr("导出日志")
                        enabled: !SettingsController.logExportBusy
                        KeyNavigation.backtab: root.backTabTarget
                        KeyNavigation.tab: locationLink
                        onClicked: {
                            logExportDialog.selectedFile = SettingsController.logExportDefaultFile()
                            logExportDialog.open()
                        }
                    }
                    FeedbackLink {
                        id: locationLink
                        objectName: "supportLogLocationLink"
                        feedbackRow: diagnosticRow
                        text: qsTr("打开日志位置")
                        KeyNavigation.tab: diagnosticTraceSwitch.enabled
                            ? diagnosticTraceSwitch : root.postLogFocusItem
                        onClicked: SettingsController.openLogLocation()
                    }
                    CompactSwitch {
                        id: diagnosticTraceSwitch
                        objectName: "diagnosticTraceSwitch"
                        tokens: root.tokens
                        checked: SettingsController.diagnosticTraceEnabled
                        enabled: !SettingsController.configurationReadOnly
                        Accessible.name: qsTr("诊断日志")
                        KeyNavigation.tab: root.postLogFocusItem
                        onToggled: {
                            if (checked !== SettingsController.diagnosticTraceEnabled)
                                SettingsController.setDiagnosticTraceEnabled(checked)
                        }
                    }
                }

                SettingsListRow {
                    id: backupDriverRow
                    objectName: "chromecastBackupDriverRow"
                    tokens: root.tokens
                    visible: SettingsController.chromecastEnhancedKeysOption
                    titleText: qsTr("备用按键驱动")
                    descriptionText: qsTr("漏键或无反应时试用。")
                    inlineDescription: true
                    readonly property bool actionAvailable: !SettingsController.xiaomiButtonDriverBusy
                        && !SettingsController.remoteSelectionBusy && !SettingsController.configurationReadOnly
                        && !SettingsController.inputCaptureInUse && !SettingsController.voiceRuntimeBusy
                        && !SettingsController.bridgeLaunchBusy && !SettingsController.bridgeReconnectBusy
                        && !DiagnosticsController.driverActionRunning && !DiagnosticsController.vbCableTestRunning
                        && !SettingsController.voiceHotkeyBusy && !SettingsController.endpointPreflightBusy

                    RowLayout {
                        spacing: root.tokens.spacingSmall
                        CompactButton {
                            id: backupDriverInstall
                            objectName: "chromecastBackupDriverInstall"
                            tokens: root.tokens
                            compactMinimumWidth: root.tokens.buttonWidth4Chars
                            text: qsTr("安装驱动")
                            enabled: backupDriverRow.actionAvailable && SettingsController.xiaomiButtonDriverAvailable
                                && !SettingsController.xiaomiEnhancedKeys
                            KeyNavigation.tab: backupDriverUninstall.enabled ? backupDriverUninstall : qqValue
                            onClicked: SettingsController.setXiaomiEnhancedKeys(true)
                        }
                        CompactButton {
                            id: backupDriverUninstall
                            objectName: "chromecastBackupDriverUninstall"
                            tokens: root.tokens
                            compactMinimumWidth: root.tokens.buttonWidth4Chars
                            text: qsTr("卸载驱动")
                            enabled: backupDriverRow.actionAvailable && (SettingsController.chromecastBackupPackageInstalled
                                || SettingsController.xiaomiEnhancedKeys)
                            KeyNavigation.tab: qqValue
                            onClicked: SettingsController.setXiaomiEnhancedKeys(false)
                        }
                        HoverHandler { id: backupDriverHover }
                        CompactToolTip {
                            tokens: root.tokens
                            active: backupDriverHover.hovered
                                && !backupDriverInstall.enabled && !backupDriverUninstall.enabled
                            text: SettingsController.xiaomiButtonDriverBusy ? qsTr("正在切换按键驱动…")
                                : !SettingsController.xiaomiButtonDriverAvailable
                                ? qsTr("请连接所选遥控器，并确认按键驱动状态")
                                : qsTr("请先结束录音、按键检测或当前设备操作")
                        }
                    }
                }

                FeedbackRow {
                    id: qqRow
                    objectName: "feedbackQqRow"
                    titleText: qsTr("QQ群")
                    editorData: [
                        ContactValue {
                            id: qqValue
                            feedbackRow: qqRow
                            text: "89641716"
                            Accessible.name: qsTr("反馈QQ群") + " " + text
                            KeyNavigation.tab: emailValue
                        },
                        UiLabel {
                            id: qqNote
                            tokens: root.tokens
                            kind: noteKind
                            Layout.fillWidth: true
                            text: qsTr("· 仅用于反馈问题")
                            transform: Translate { y: qqRow.textBaselineShift(qqNote) }
                        }
                    ]
                }

                FeedbackRow {
                    id: emailRow
                    objectName: "feedbackEmailRow"
                    titleText: qsTr("邮箱")
                    showDivider: false
                    editorData: ContactValue {
                        id: emailValue
                        feedbackRow: emailRow
                        Layout.maximumWidth: implicitWidth
                        text: "w.jan@FOXmail.com"
                        Accessible.name: qsTr("反馈邮箱") + " " + text
                        KeyNavigation.tab: starLine
                    }
                }
            }

            SectionFrame {
                tokens: root.tokens
                Layout.fillWidth: true
                horizontalPadding: 0
                verticalPadding: root.tokens.spacingSmall
                contentSpacing: 0
                SettingsSectionTitle {
                    tokens: root.tokens
                    text: qsTr("支持")
                }
                GridLayout {
                    columns: 2
                    Layout.fillWidth: true
                    Layout.margins: root.tokens.rowHorizontalPadding
                    Layout.topMargin: 2
                    columnSpacing: root.tokens.spacingSmall
                    rowSpacing: root.tokens.spacingSmall
                    component NumberLabel: UiLabel {
                        tokens: root.tokens
                        color: tokens.textSecondary
                        Layout.alignment: Qt.AlignTop
                    }
                    NumberLabel { text: "1." }
                    ProjectLine {
                        id: starLine
                        objectName: "starProjectLine"
                        target: "https://github.com/ZSTDJan/windows-remote-mic-app"
                        linkTitle: qsTr("GitHub 为项目点亮免费的★")
                        text: qsTr("本软件完全免费。如果无线麦帮到了你，欢迎在 <a href='%1'>%2</a>，谢谢！").arg(target).arg(linkTitle)
                        KeyNavigation.tab: shixuLine
                    }
                    NumberLabel { text: "2." }
                    ProjectLine {
                        id: shixuLine
                        objectName: "shixuProjectLine"
                        target: "https://github.com/ZSTDJan/shixu"
                        linkTitle: qsTr("「事序」")
                        text: qsTr("也欢迎试试我的新作<a href='%1'>%2</a>，可以用它记待办、也可以跟进复杂项目&amp;事项进展。").arg(target).arg(linkTitle)
                        KeyNavigation.tab: uninstallButton.visible ? uninstallButton : root.tabTarget
                    }
                    NumberLabel { text: "3." }
                    UiLabel {
                        tokens: root.tokens
                        Layout.fillWidth: true
                        objectName: "sponsorDescription"
                        text: qsTr("如果你愿意支持后续开发，可以扫码赞助，金额随意。")
                        wrapMode: Text.Wrap
                    }
                    RowLayout {
                        Layout.row: 3
                        Layout.column: 1
                        spacing: root.tokens.spacingLarge
                        SponsorCode {
                            objectName: "wechatSponsorCode"
                            imageSource: "images/sponsor-wechat.png"
                            Accessible.name: qsTr("微信赞助二维码")
                        }
                        SponsorCode {
                            objectName: "alipaySponsorCode"
                            imageSource: "images/sponsor-alipay.png"
                            Accessible.name: qsTr("支付宝赞助二维码")
                        }
                    }
                }
            }

            CompactButton {
                id: uninstallButton
                objectName: "uninstallStandaloneButton"
                visible: SettingsController.standaloneDistribution
                tokens: root.tokens
                Layout.alignment: Qt.AlignRight
                text: qsTr("卸载无线麦")
                danger: true
                KeyNavigation.tab: root.tabTarget
                onClicked: SettingsController.requestUninstall()
            }
        }
    }
}
