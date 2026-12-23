import QtQuick

QtObject {
    id: tokens

    property SystemPalette palette: SystemPalette {
        colorGroup: SystemPalette.Active
    }
    readonly property bool darkMode:
        palette.window.r * 0.299
        + palette.window.g * 0.587
        + palette.window.b * 0.114 < 0.5

    property color background: darkMode ? "#161a21" : "#f3f5f8"
    property color windowFrame: darkMode ? "#101318" : "#eef0f2"
    property color nativeWindowBorder: darkMode ? "#4a5059" : "#a8adb4"
    property color windowFrameBorder: darkMode ? "#343941" : "#dfe1e4"
    property color surface: darkMode ? "#1e232c" : "#ffffff"
    property color surfaceMuted: darkMode ? "#262c36" : "#f1f3f7"
    property color sidebar: darkMode ? "#13171d" : "#eceff4"
    property color statusBarBackground: darkMode ? "#13171d" : "#eceff4"
    property color statusBarWarningBackground: darkMode ? "#352816" : "#fef4e6"
    property color textPrimary: darkMode ? "#f2f4f8" : "#161920"
    property color textSecondary: darkMode ? "#b0b7c3" : "#5a6270"
    property color disabledText: darkMode ? "#868e9c" : "#7c8492"
    property color border: darkMode ? "#2d3441" : "#e1e5ec"
    property color borderStrong: darkMode ? "#414958" : "#ccd3df"
    property color rowDivider: darkMode ? "#262c37" : "#eaeef4"
    property color cardBorder: border
    property color remotePhotoShadowColor: "#66000000"
    property int remotePhotoShadowRadius: 5
    property int remotePhotoShadowOffset: 2
    property color accent: "#0a74e6"
    property color accentForeground: darkMode ? "#80bfff" : accent
    property color accentText: "#ffffff"
    property color accentSoft: darkMode ? "#183250" : "#e8f2ff"
    property color accentBorder: darkMode ? "#285180" : "#b5d6fb"
    property color fieldBackground: darkMode ? "#181c24" : "#f7f9fc"
    property color buttonBackground: darkMode ? "#252b36" : "#ffffff"
    property color buttonBorder: darkMode ? "#394252" : "#d3dae4"
    property color buttonHover: darkMode ? "#2e3543" : "#f3f5f9"
    property color buttonPressed: darkMode ? "#202630" : "#e7ebf2"
    property color buttonText: textPrimary
    property color segmentedTrack: darkMode ? "#13171e" : "#e5e9f0"
    property color segmentedThumb: darkMode ? "#272e3a" : "#ffffff"
    property color segmentedThumbBorder: darkMode ? "#3d4758" : "#d3dae4"
    property color voiceAccent: darkMode ? "#efb66b" : "#b85d06"
    property color successColor: darkMode ? "#5dd68c" : "#118a47"
    property color successSoft: darkMode ? "#163325" : "#eaf7f0"
    property color successBorder: darkMode ? "#23543b" : "#c2e8d2"
    property color warningSoft: darkMode ? "#362916" : "#fef4e6"
    property color warningBorder: darkMode ? "#594322" : "#f3d5ad"
    property color errorColor: darkMode ? "#ff6b68" : "#c42b1c"
    property color errorBackground: darkMode ? "#3d201e" : "#fdeceb"
    property color errorSoft: errorBackground
    property color errorBorder: darkMode ? "#63302f" : "#f4c2c0"
    property color neutralSoft: darkMode ? "#232934" : "#f0f3f7"
    property color neutralBorder: darkMode ? "#333b49" : "#dfe4ec"

    property string fontFamily: "Microsoft YaHei UI"
    property string fontFamilyMono: "Consolas"
    property real fontSizeTiny: 9.5
    property real fontSizeMapGesture: 9.5
    property real fontSizeSmall: 10.5
    property real fontSizeMappingKey: fontSizeSmall
    property real fontSizeControl: 11
    property int fontSizeBody: 12
    property int fontSizeSection: 14
    property int fontSizeTitle: 15

    property int cornerRadiusControl: 6
    property int cornerRadiusSmall: 7
    property int cornerRadiusLarge: 9
    property int windowClientRadius: 9
    property int windowFrameGap: 3
    property real hairlineWidth: 0.5
    property int structuralDividerWidth: 1
    property int spacingTiny: 3
    property int spacingSmall: 6
    property int spacingMedium: 8
    property int spacingLarge: 10

    property int navigationWidth: 54
    property int navigationItemHeight: 46
    property int iconSize: 16
    property int controlHeight: 28
    property int buttonHeight: controlHeight
    property int buttonWidth2Chars: 48
    property int buttonWidth4Chars: 72
    property int buttonWidth6Chars: 92
    property int buttonWidth9Chars: 120
    property int statusBarMinHeight: 28
    property int pageMaxWidth: 920
    property int pageHorizontalPadding: 12
    property int pageVerticalPadding: 10
    property int rowHorizontalPadding: 14
    property int dialogPadding: 16
    property int dialogHeaderHeight: 44
    property int confirmationWidth: 420
    property int statePillWidth: 104
    property int statePillHeight: 22
    property int stepSize: 20
    property color infoSurface: darkMode ? "#242a35" : "#f7f9fc"
    property color surfaceShadow: darkMode ? "#30000000" : "#0c101828"
    property int sectionVerticalPadding: 10

}
