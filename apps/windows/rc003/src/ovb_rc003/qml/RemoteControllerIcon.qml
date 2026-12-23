import QtQuick

Canvas {
    id: root
    required property var tokens
    readonly property bool loaded: available
    readonly property color ink: tokens.textSecondary

    rotation: 180
    antialiasing: true
    onInkChanged: requestPaint()

    // Solar Remote Controller 2 (Linear), 480 Design, CC BY 4.0.
    onPaint: {
        const ctx = getContext("2d")
        ctx.reset()
        ctx.scale(width / 24, height / 24)
        ctx.strokeStyle = ink
        ctx.lineWidth = 1.9
        ctx.beginPath()
        ctx.moveTo(5, 9)
        ctx.bezierCurveTo(5, 6.19, 5, 4.79, 5.67, 3.78)
        ctx.bezierCurveTo(5.97, 3.34, 6.34, 2.97, 6.78, 2.67)
        ctx.bezierCurveTo(7.79, 2, 9.19, 2, 12, 2)
        ctx.bezierCurveTo(14.81, 2, 16.21, 2, 17.22, 2.67)
        ctx.bezierCurveTo(17.66, 2.97, 18.03, 3.34, 18.33, 3.78)
        ctx.bezierCurveTo(19, 4.79, 19, 6.19, 19, 9)
        ctx.lineTo(19, 15)
        ctx.bezierCurveTo(19, 17.81, 19, 19.21, 18.33, 20.22)
        ctx.bezierCurveTo(18.03, 20.66, 17.66, 21.03, 17.22, 21.33)
        ctx.bezierCurveTo(16.21, 22, 14.81, 22, 12, 22)
        ctx.bezierCurveTo(9.19, 22, 7.79, 22, 6.78, 21.33)
        ctx.bezierCurveTo(6.34, 21.03, 5.97, 20.66, 5.67, 20.22)
        ctx.bezierCurveTo(5, 19.21, 5, 17.81, 5, 15)
        ctx.closePath()
        ctx.ellipse(9, 12.5, 6, 6)
        ctx.stroke()

        ctx.fillStyle = ink
        ctx.beginPath()
        ctx.ellipse(9, 8.5, 2, 2)
        ctx.ellipse(13, 8.5, 2, 2)
        ctx.ellipse(9, 5, 2, 2)
        ctx.ellipse(13, 5, 2, 2)
        ctx.fill()
    }
}
