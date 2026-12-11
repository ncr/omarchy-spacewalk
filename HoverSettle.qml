import QtQuick

// Holds back a value that follows the pointer until the pointer means it.
//
// `target` is what lies under the pointer right now, `settled` what it came to
// rest on. While the pointer travels `settled` keeps still; once it stops,
// `settled` catches up after a short wait: the faster the pointer was going, the
// longer, since a fast sweep pauses for a moment on its way, and a slow hand
// going cell by cell has already chosen. A pointer slower than that needs no
// stop at all: each cell lasts long enough for its numbers to arrive.
QtObject {
  id: root

  property var target: null
  property var settled: null
  // The distance from one cell to the next; speed is counted in cells, so the
  // feel does not depend on the interface's scale.
  property real pitch: 16

  readonly property real slowSpeed: 4    // cells a second: reading, one by one
  readonly property real fastSpeed: 30   // cells a second: just passing
  readonly property int shortWait: 50
  readonly property int longWait: 180
  readonly property int smoothingMs: 60

  property real speed: 0
  property real lastX: 0
  property real lastY: 0
  property real lastAt: 0

  function waitFor(cellsPerSecond) {
    var t = (cellsPerSecond - slowSpeed) / (fastSpeed - slowSpeed)
    return Math.round(shortWait + (longWait - shortWait) * Math.max(0, Math.min(1, t)))
  }

  // Every pointer move, in any coordinates that stay put between cells.
  function moved(x, y) {
    var now = Date.now()
    var dt = now - lastAt
    // Two events in one millisecond: let the distance add up for the next.
    if (dt <= 0) return
    if (lastAt > 0) {
      var dx = x - lastX, dy = y - lastY
      var latest = Math.sqrt(dx * dx + dy * dy) / pitch / dt * 1000
      speed += (latest - speed) * (1 - Math.exp(-dt / smoothingMs))
    }
    lastX = x; lastY = y; lastAt = now

    if (!timer.running) return
    // Still travelling: wait again. Slowed down: cut a long wait short, but
    // do not keep pushing it away.
    var wait = waitFor(speed)
    if (speed > slowSpeed || timer.interval > wait) restart(wait)
  }

  function restart(wait) {
    timer.interval = wait
    timer.restart()
  }

  onTargetChanged: {
    // Back on the day already shown: nothing to catch up with.
    if (target === settled) timer.stop()
    else restart(waitFor(speed))
  }

  property Timer timer: Timer { onTriggered: root.settled = root.target }
}
