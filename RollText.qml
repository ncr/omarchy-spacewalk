import QtQuick
import qs.Commons

// A text whose leading number counts like an odometer: "2 806", "97 kcal",
// "3.0 km/h". At rest it is plain text in the given font. When the number
// changes, only the digits that differ move: up from below when it grows,
// down from above when it falls. Digits sit by place value, counted from the
// right, so the units stay the units when the number gains a digit. Whatever
// follows the number (the unit) is plain text beside it and never moves.
//
// A change that arrives while a digit is still rolling replaces the digit on
// its way in and the roll carries on from where it is: nothing restarts, so
// sweeping the pointer across the day grid stays smooth.
Row {
  id: root

  property string text: ""
  property color color: "white"
  property string fontFamily: Style.font.family
  property real fontSize: Style.font.body
  property bool bold: false
  // Native rendering at rest, as the bar's labels have it.
  property bool nativeText: false
  // How far a changing digit travels, as a share of its height. 1 is the full
  // roll. 0 keeps it in place and the old digit only fades into the new one:
  // for the bar, where a number that ticks all day must not pull the eye.
  property real travel: 1

  readonly property int rollMs: 205
  readonly property int staggerMs: 17
  readonly property int columns: 10

  readonly property var parts: {
    var m = /^([0-9][0-9 .: ]*[0-9]|[0-9])(.*)$/.exec(text)
    return m ? { head: m[1], tail: m[2] } : { head: "", tail: text }
  }
  readonly property string head: parts.head

  property string last: ""
  property int direction: 1
  property int highestChanged: 0
  property int revision: 0

  baselineOffset: metrics.ascent

  function number(s) { return parseFloat(String(s).replace(/[^0-9.]/g, "")) }
  function place(s, k) { var i = s.length - 1 - k; return i >= 0 ? s.charAt(i) : "" }

  Component.onCompleted: last = head
  onHeadChanged: {
    var before = number(last), after = number(head)
    direction = isFinite(before) && isFinite(after) && after < before ? -1 : 1
    var top = 0
    for (var k = 0; k < columns; k++) if (place(head, k) !== place(last, k)) top = k
    highestChanged = top
    last = head
    revision++
  }

  FontMetrics {
    id: metrics
    font.family: root.fontFamily
    font.pixelSize: root.fontSize
    font.bold: root.bold
  }

  Row {
    layoutDirection: Qt.RightToLeft

    Repeater {
      model: root.columns

      Item {
        id: cell
        required property int index
        readonly property int revision: root.revision
        property string current: ""
        property string previous: ""
        property real arrived: 1
        property int direction: 1

        width: current === "" ? 0 : metrics.advanceWidth(current)
        height: Math.ceil(metrics.height)
        clip: arrived < 1 && root.travel > 0
        Behavior on width { NumberAnimation { duration: Style.duration(145); easing.type: Easing.OutCubic } }

        Component.onCompleted: current = root.place(root.head, index)
        onRevisionChanged: {
          var next = root.place(root.head, index)
          if (next === current) return
          if (Style.duration(root.rollMs) <= 0) { roll.stop(); arrived = 1; current = next; return }
          if (roll.running) { current = next; return }
          direction = root.direction
          previous = current
          current = next
          arrived = 0
          wait.duration = Math.max(0, root.highestChanged - index) * root.staggerMs
          roll.restart()
        }

        SequentialAnimation {
          id: roll
          PauseAnimation { id: wait; duration: 0 }
          NumberAnimation { target: cell; property: "arrived"; to: 1; duration: root.rollMs; easing.type: Easing.OutCubic }
        }

        Text {
          visible: cell.arrived < 1
          y: -cell.direction * cell.arrived * cell.height * root.travel
          opacity: 1 - cell.arrived
          textFormat: Text.PlainText
          text: cell.previous
          color: root.color
          font.family: root.fontFamily
          font.pixelSize: root.fontSize
          font.bold: root.bold
        }
        Text {
          y: cell.direction * (1 - cell.arrived) * cell.height * root.travel
          opacity: root.travel < 1 ? cell.arrived : 1
          textFormat: Text.PlainText
          text: cell.current
          color: root.color
          font.family: root.fontFamily
          font.pixelSize: root.fontSize
          font.bold: root.bold
          renderType: root.nativeText && cell.arrived >= 1 ? Text.NativeRendering : Text.QtRendering
        }
      }
    }
  }

  Text {
    textFormat: Text.PlainText
    text: root.parts.tail
    color: root.color
    font.family: root.fontFamily
    font.pixelSize: root.fontSize
    font.bold: root.bold
    renderType: root.nativeText ? Text.NativeRendering : Text.QtRendering
  }
}
