import QtQuick
import Quickshell
import Quickshell.Io
import qs.Commons
import qs.Ui
import "Model.js" as Model

Panel {
  id: root
  moduleName: "io.github.ncr.spacewalk"
  ipcTarget: "io.github.ncr.spacewalk"
  manageIpc: false

  property var anchorItem: null
  property var hostWidget: null
  property var service: null
  property bool openedFromHotkey: false

  readonly property var barIdentity: hostWidget || root
  readonly property int goal: service ? service.dailyGoal : 10000

  // The cell under the cursor swaps the numbers up top to that day; leaving the
  // grid goes back to today. No clicking — peeking at history is a mouse motion,
  // not a choice you would have to undo.
  // The outline and the date keep up with the cursor; the numbers wait for it to
  // settle, or a sweep across the grid would set them rolling many times a second.
  readonly property string selectedDay: hoveredDay ? hoveredDay.key : ""
  readonly property string settledDay: hoverSettle.settled ? hoverSettle.settled.key : ""
  readonly property string todayKey: service && service.today !== "" ? service.today : Model.dayKey(new Date())
  readonly property bool showingToday: settledDay === "" || settledDay === todayKey
  readonly property var selectedRecord: {
    if (showingToday || !service || !service.history) return null
    return service.history[settledDay] || { steps: 0, distance_m: 0, kcal: 0, elapsed_s: 0 }
  }

  readonly property int steps: selectedRecord ? selectedRecord.steps : (service ? service.daySteps : 0)
  readonly property int shownKcal: selectedRecord ? selectedRecord.kcal : (service ? service.dayKcal : 0)
  readonly property int shownElapsed: selectedRecord ? selectedRecord.elapsed_s : (service ? service.dayElapsedS : 0)
  readonly property int shownDistance: selectedRecord ? selectedRecord.distance_m : (service ? service.dayDistanceM : 0)
  readonly property real progress: Model.progress(steps, goal)
  readonly property color fg: bar ? bar.foreground : Color.foreground
  readonly property string family: bar ? bar.fontFamily : Style.font.family

  // Pace from the last minute; with the belt stopped, a forecast for the set speed.
  readonly property real stepsPerMinute: {
    if (!service) return 0
    var live = Model.paceFromSamples(service.paceOld, service.paceNew)
    if (live > 0) return live
    return Model.paceFromSpeed(service.speed > 0 ? service.speed : service.startSpeed,
                               service.strideMeters)
  }

  property var clockNow: new Date()

  // A second-by-second clock for the start's progress and for noticing a
  // silent treadmill; it ticks only while there is a link to watch.
  property real nowMs: Date.now()
  Timer {
    running: root.opened && root.service !== null && root.service.connected
    interval: 1000
    repeat: true
    triggeredOnStart: true
    onTriggered: root.nowMs = Date.now()
  }
  Timer {
    running: root.opened
    interval: 10000
    repeat: true
    triggeredOnStart: true
    onTriggered: root.clockNow = new Date()
  }

  // The same line for today and for the previewed day — hiding it on a grid
  // cell click shortened the panel and everything below it jumped.
  readonly property string caption: barLent
    ? (service && service.spinupActive
       ? (countdownSecondsLeft > 0 ? "belt starts in " + countdownSecondsLeft + " s" : "belt starts any moment")
       : "belt under way")
    : showingToday
      ? Model.goalCaption(steps, goal, stepsPerMinute, clockNow)
      : Model.pastDayCaption(steps, goal)

  // ---- the goal bar, lent to the start
  //
  // After a start the treadmill counts down 3-4 s before the belt moves, the
  // same every time, and the bridge says how long it expects from the last
  // starts. For those seconds the goal bar shows the countdown: the goal fill
  // fades out entirely (a dimmed one left a stub short of the track's end),
  // a second fill runs across in the expected time, notched at each second
  // like the treadmill's own 3-2-1, and when the belt moves it tops out and
  // pours back down into the goal fill. A belt later than expected
  // never shows a full bar: the fill slows to a crawl short of the end.
  property bool barLent: false
  property real countdown: 0            // 0..1 of the bar's width
  property real countdownOpacity: 1
  property real lentGoalOpacity: 1
  property real countdownPeak: 1
  property int countdownSecondsLeft: 0
  // Where the notches go: one between each two numbers of the countdown.
  property var countdownTicks: []
  property int countdownFrom: 3
  // On through the countdown and the hand-back to the goal caption after it.
  property bool captionBeats: false
  Timer { id: captionBeatsOff; interval: 600; onTriggered: root.captionBeats = false }

  function lendBar() {
    if (!service) return
    giveBack.stop()
    var expect = Math.max(500, service.spinupExpectMs)
    var elapsed = Math.max(0, Date.now() - service.spinupAt)
    // Counted down from the moment the belt moves, as the treadmill does:
    // 3.6 s reads 3-2-1, the odd 0.6 s going to the first number.
    countdownFrom = Math.max(1, Math.floor(expect / 1000))
    var ticks = []
    for (var k = 1; k < countdownFrom; k++) ticks.push(0.94 * (expect - k * 1000) / expect)
    countdownTicks = ticks
    countdown = barLent ? countdown : Math.min(0.94, 0.94 * elapsed / expect)
    countdownOpacity = 1
    captionBeatsOff.stop()
    captionBeats = true
    barLent = true
    countUp.firstDuration = Math.max(1, expect - elapsed)
    countUp.restart()
    tickSeconds()
  }

  function returnBar(moved) {
    if (!barLent) return
    countUp.stop()
    countdownPeak = moved ? 1 : countdown
    giveBack.moved = moved
    giveBack.restart()
  }

  function tickSeconds() {
    if (!service || !service.spinupActive) return
    var left = service.spinupExpectMs - (Date.now() - service.spinupAt)
    countdownSecondsLeft = Math.min(countdownFrom, Math.max(0, Math.ceil(left / 1000)))
  }

  Connections {
    target: root.service
    ignoreUnknownSignals: true
    function onSpinupActiveChanged() { if (root.service.spinupActive) root.lendBar() }
    function onSpinupMoved() { root.returnBar(true) }
    function onSpinupCancelled() { root.returnBar(false) }
  }

  Timer {
    running: root.barLent && root.service !== null && root.service.spinupActive
    interval: 100
    repeat: true
    onTriggered: root.tickSeconds()
  }

  // The run across is linear: it stands for time, and the notches pass at
  // even beats. The last stretch is held back for the belt itself.
  SequentialAnimation {
    id: countUp
    property int firstDuration: 3600
    ParallelAnimation {
      NumberAnimation { target: root; property: "lentGoalOpacity"; to: 0; duration: Style.duration(260); easing.type: Easing.OutCubic }
      NumberAnimation { target: root; property: "countdown"; to: 0.94; duration: countUp.firstDuration; easing.type: Easing.Linear }
    }
    NumberAnimation { target: root; property: "countdown"; to: 0.985; duration: 8000; easing.type: Easing.OutCubic }
  }

  // The belt moved: the fill snaps to the end, holds a beat, then settles
  // back to the goal while the goal fill comes up under it. A start that
  // never got there skips the snap.
  SequentialAnimation {
    id: giveBack
    property bool moved: true
    NumberAnimation { target: root; property: "countdown"; to: root.countdownPeak; duration: Style.duration(giveBack.moved ? 200 : 0); easing.type: Easing.OutCubic }
    PauseAnimation { duration: Style.duration(giveBack.moved ? 220 : 0) }
    ParallelAnimation {
      NumberAnimation { target: root; property: "countdown"; to: Math.min(1, root.progress); duration: Style.duration(760); easing.type: Easing.InOutCubic }
      NumberAnimation { target: root; property: "lentGoalOpacity"; to: 1; duration: Style.duration(760); easing.type: Easing.InOutSine }
      SequentialAnimation {
        PauseAnimation { duration: Style.duration(380) }
        NumberAnimation { target: root; property: "countdownOpacity"; to: 0; duration: Style.duration(380); easing.type: Easing.InOutSine }
      }
    }
    ScriptAction { script: { root.barLent = false; root.countdown = 0; captionBeatsOff.restart() } }
  }

  // Trouble is described matter-of-factly; only when all is well does the
  // carousel run in this line (following omaphones).
  //
  // Every state names the device it is about: with a strap there are two
  // links, and a bare "connecting..." said nothing about which one.
  readonly property string problemLabel: {
    if (!service) return "no service"
    if (service.reconnecting) return "restarting the bridge..."
    switch (service.linkState) {
      case "starting": return "starting the bridge..."
      case "releasing": return "dropping a stale treadmill link..."
      case "scanning": return "looking for the treadmill..."
      case "found": return "treadmill found..."
      case "connecting": return "connecting to the treadmill..."
      case "not_found": return "treadmill out of reach — flip its power switch"
      case "disconnected": return "treadmill disconnected"
      case "stopping": return "bridge shutting down..."
      // The strap takes ten seconds or so to connect, and the chart stands
      // still meanwhile. Looking for a strap is not shown here: without one it
      // would come up every minute for good.
      case "connected":
        if (silentLabel !== "") return silentLabel
        if (startLabel !== "") return startLabel
        return service.heartState === "connecting" ? "connecting to the strap..." : ""
      default: return service.linkState
    }
  }

  // The treadmill sends a reading a second, standing or running. Seconds of
  // silence mean the link (or the bridge) is stuck, and whatever the panel
  // shows is that old — on 2026-10-08 gaps of up to 26 s went unnoticed.
  readonly property string silentLabel: {
    if (!service || !service.connected || service.lastDataAt <= 0) return ""
    var seconds = Math.floor((nowMs - service.lastDataAt) / 1000)
    return seconds >= 4 ? "no data from the treadmill for " + seconds + " s" : ""
  }

  // The start, step by step, short enough for the header: which step is
  // under way, where the belt is against the target, and how many seconds the
  // command has taken so far. A resume that crawls at 1 km/h shows it.
  readonly property string startLabel: {
    if (!service) return ""
    var name = service.phaseName
    if (name === "failed") return "the belt did not start"
    if (name === "error") return service.phaseText.replace(/^the /, "")
    if (name === "partial")
      return "stuck at " + Number(service.speed).toFixed(1) + " of " + Number(service.targetSpeed).toFixed(1) + " km/h"
    if (!beltBusy) return ""
    if (service.spinupActive) return "starting the belt"
    var text
    switch (name) {
      case "sending": text = "sending start"; break
      case "waiting": text = "belt slowing down, restarting"; break
      case "control": text = "taking control"; break
      case "starting": text = "start sent, waiting"; break
      case "unconfirmed": text = "no reply, watching the belt"; break
      case "spinup":
      case "setting":
        text = service.phaseText.indexOf("incline") !== -1
          ? "incline " + Math.round(service.incline) + " → " + Math.round(service.targetIncline)
          : Number(service.speed).toFixed(1) + " → " + Number(service.targetSpeed).toFixed(1) + " km/h"
        break
      default: text = service.phaseText
    }
    var since = service.busyPhases.indexOf(name) !== -1 ? service.busySince : service.commandAt
    var seconds = Math.floor((nowMs - since) / 1000)
    return since > 0 && seconds >= 1 ? text + " · " + seconds + " s" : text
  }

  // Header subtitle: trouble is described matter-of-factly, and when all is
  // well a carousel of phrases runs here — one set for a moving belt, another
  // for a standing one. Speed and incline sit below in the tiles anyway.
  readonly property var walkingPhrases: [
    "You are walking",
    "Legs doing the work",
    "The desk sits, you do not",
    "Step by step to 10k",
    "Belt under control",
    "Legs earning the chair"
  ]

  readonly property var pausedPhrases: [
    "Stepped off the belt",
    "The belt is waiting",
    "Counter on hold",
    "Short break, right?"
  ]

  readonly property var idlePhrases: [
    "Treadmill ready",
    "Waiting for the switch",
    "Zero steps will not grow",
    "Incline set, your move"
  ]

  // The header subtitle goes uppercase with letter spacing and elides the
  // overflow, so the phrases have to be measured, not sized by eyeballing
  // character counts: what fits in one theme no longer fits in another.
  TextMetrics {
    id: metaMetrics
    font.family: root.family
    font.pixelSize: Style.font.caption
    font.bold: true
    font.letterSpacing: 1.2
  }

  // How much room the subtitle gets: header width minus the icon, the gaps,
  // and the switch at the right edge.
  readonly property real metaSpace: hero.width - hero.trailingInset - Style.font.display - Style.space(20)

  function fitsInHeader(text) {
    metaMetrics.text = String(text).toUpperCase()
    return metaMetrics.width <= metaSpace
  }

  function fitting(list) {
    var out = []
    for (var i = 0; i < list.length; i++) if (fitsInHeader(list[i])) out.push(list[i])
    return out.length > 0 ? out : [list[0]]
  }

  // Which phrase set is in force. Separate from the list itself, because
  // measuring text mutates a TextMetrics property — in a binding that would loop.
  readonly property string phraseSet: {
    if (!service || problemLabel !== "") return "none"
    if (service.walking) return "walk"
    return service.paused ? "pause" : "idle"
  }

  property var phrases: []

  function refreshPhrases() {
    if (phraseSet === "none") { phrases = []; return }
    if (phraseSet === "walk") phrases = fitting(walkingPhrases)
    else if (phraseSet === "pause") phrases = fitting(pausedPhrases)
    else phrases = fitting(idlePhrases)
    phraseIndex = 0
  }

  onPhraseSetChanged: refreshPhrases()
  onMetaSpaceChanged: refreshPhrases()
  Component.onCompleted: refreshPhrases()

  property int phraseIndex: 0
  readonly property bool rotating: opened && phrases.length > 1
  readonly property string heroMeta: problemLabel !== ""
    ? problemLabel
    : (phrases.length > 0 ? phrases[phraseIndex % phrases.length] : "")

  Timer {
    interval: 2800
    running: root.rotating
    repeat: true
    onTriggered: phraseSwap.restart()
  }

  SequentialAnimation {
    id: phraseSwap
    PropertyAnimation {
      target: hero; property: "metaOpacity"
      to: 0.0; duration: 180; easing.type: Easing.OutQuad
    }
    ScriptAction { script: root.phraseIndex = root.phraseIndex + 1 }
    PropertyAnimation {
      target: hero; property: "metaOpacity"
      to: 1.0; duration: 220; easing.type: Easing.InQuad
    }
  }

  // An animation cut off midway would leave the phrase half faded out.
  onRotatingChanged: if (!rotating) { phraseSwap.stop(); hero.metaOpacity = 1.0 }

  readonly property int gridWeeks: 13
  readonly property var gridModel: service && opened
    ? Model.gridDays(service.history, new Date(), gridWeeks) : []
  readonly property bool hasHistory: service && service.history
    ? Object.keys(service.history).length > 0 : false
  readonly property var dayAverage: service ? Model.averageSteps(service.history)
                                            : ({ steps: 0, days: 0 })

  // The heart rate section shows up with the first reading of the day, or
  // with a strap in reach. Without a strap the panel is what it was before.
  readonly property bool hasHeart: service
    ? service.heartPoints.length > 0
      || service.heartState === "connected" || service.heartState === "connecting"
    : false

  property var hoveredDay: null
  HoverSettle {
    id: hoverSettle
    target: root.hoveredDay
    pitch: Style.space(13) + Style.space(3)
  }
  // Only the day under the cursor. The average sits below the grid and repeating
  // it here showed the same number twice. The header row takes its height from
  // the label on the left, so an empty caption collapses nothing.
  readonly property string hoveredLabel: hoveredDay ? Model.formatDay(hoveredDay.date) : ""

  // Grid colors from the theme: four fill levels derived from the text color,
  // and a day that reached the goal gets the accent, to stand apart from the rest.
  function levelColor(level) {
    var base = bar ? bar.foreground : Color.foreground
    switch (level) {
      case 0: return Util.alpha(base, 0.10)
      case 1: return Util.alpha(base, 0.28)
      case 2: return Util.alpha(base, 0.48)
      case 3: return Util.alpha(base, 0.70)
      default: return Color.accent
    }
  }

  // The switch in the header replaced the button at the bottom: it starts the
  // belt and pauses it, so flipping it back resumes at the set speed and
  // incline instead of ending the workout. A full stop stays on the bar
  // widget's middle click.
  function toggleBelt() {
    if (!service) return
    if (service.walking) service.pause()
    else service.start()
  }

  readonly property bool beltBusy: service
    && (service.commandPending
        || service.busyPhases.indexOf(service.phaseName) !== -1)

  function open() {
    openedFromHotkey = false
    setCenterHoverRevealSuppressed(false)
    root.controller.show()
  }

  function openFromHotkey() {
    openedFromHotkey = true
    root.controller.show()
    Qt.callLater(function() { if (root.opened) setCenterHoverRevealSuppressed(true) })
  }

  function close() {
    setCenterHoverRevealSuppressed(false)
    root.controller.hide()
  }

  function toggle() { root.opened ? root.close() : root.openFromHotkey() }

  function switchPanel(direction) {
    if (root.bar && typeof root.bar.switchPanelFrom === "function")
      root.bar.switchPanelFrom(root.barIdentity, direction)
  }

  function setCenterHoverRevealSuppressed(value) {
    if (root.bar && typeof root.bar.setCenterHoverRevealSuppressed === "function")
      root.bar.setCenterHoverRevealSuppressed(value)
    else if (root.bar && "centerHoverRevealSuppressed" in root.bar)
      root.bar.centerHoverRevealSuppressed = value
  }

  // The tiles show the TARGET value, not the momentary reading. The arrows
  // change exactly that, and the treadmill speeds up and brakes along the way:
  // stepping off the belt you saw 1 km/h mid-braking though the target was 2.5.
  readonly property real shownSpeed: service ? service.targetSpeed : 0
  readonly property real shownIncline: service ? service.targetIncline : 0

  function bumpSpeed(delta) {
    if (!service) return
    // The treadmill supports 1.0–6.0 km/h in 0.1 steps (its own declaration).
    service.setSpeed(Math.max(1.0, Math.min(6.0, shownSpeed + delta)))
  }

  function bumpIncline(delta) {
    if (!service) return
    // Incline 0–9 in steps of 1.
    service.setIncline(Math.max(0, Math.min(9, Math.round(shownIncline + delta))))
  }

  // Where the panel card lies on screen — for tools/hero-set, which crops the
  // screenshots: the panel layer covers the whole screen, so the card rectangle
  // cannot be seen from outside. Published while the panel is open, empty when
  // closed.
  readonly property string panelRectText: panel.open
    ? [Math.round(panel.cardOrigin.x), Math.round(panel.cardOrigin.y),
       Math.round(panel.contentWidth), Math.round(panel.contentHeight)].join(" ")
    : ""
  onPanelRectTextChanged: if (service) service.panelRect = panelRectText

  KeyboardPanel {
    id: panel
    anchorItem: root.anchorItem
    owner: root.barIdentity
    bar: root.bar
    open: root.opened
    centerOnBar: true
    focusTarget: keyCatcher
    contentWidth: panel.fittedContentWidth(Style.space(360))
    contentHeight: panel.fittedContentHeight(column.implicitHeight)

    PanelKeyCatcher {
      id: keyCatcher
      anchors.fill: parent
      // Release fires once even when R is held down; keep modified shortcuts alone.
      Keys.onReleased: function(event) {
        if (event.key === Qt.Key_R && !event.isAutoRepeat
            && (event.modifiers === Qt.NoModifier || event.modifiers === Qt.ShiftModifier)) {
          if (root.service) root.service.reconnect()
          event.accepted = true
        }
      }
      onCloseRequested: root.close()
      onTabRequested: function(direction) { root.switchPanel(direction) }

      Column {
        id: column
        width: parent.width
        spacing: Style.space(14)
        topPadding: Style.space(16)
        bottomPadding: Style.space(16)

        // ---- header: what the treadmill is doing, and the switch that runs it
        Item {
          id: header
          width: parent.width - Style.space(32)
          x: Style.space(16)
          implicitHeight: hero.implicitHeight

          PanelHero {
            id: hero
            width: parent.width
            title: "Spacewalk 3S"
            meta: root.heroMeta
            foreground: root.fg
            fontFamily: root.family
            iconOpacity: root.service && root.service.connected ? 1.0 : 0.5

            iconComponent: Component {
              Text {
                text: "󰖃"
                color: root.fg
                font.family: root.family
                font.pixelSize: Style.font.display
              }
            }

            // Two positions instead of a button at the bottom: the belt runs or stands.
            trailingControl: Component {
              ToggleSwitch {
                id: beltSwitch
                // Optimistic: the moment you press, the knob throws to where
                // the belt is headed, so the press is never in doubt while the
                // treadmill takes its few seconds to react.
                checked: root.service
                         ? (root.service.commandPending ? root.service.intendedWalking : root.service.walking)
                         : false
                busy: root.beltBusy
                interactive: root.service && root.service.connected
                foreground: root.fg
                onToggled: root.toggleBelt()

                // The shared switch draws nothing for `busy`, so the wait shows
                // as a pulse: it starts the instant the command goes out and
                // stops when the belt reaches the new state.
                opacity: 1.0
                SequentialAnimation on opacity {
                  // The goal bar shows the countdown instead.
                  running: root.service && root.service.commandPending && !root.barLent
                  loops: Animation.Infinite
                  alwaysRunToEnd: true
                  NumberAnimation { to: 0.35; duration: 450; easing.type: Easing.InOutSine }
                  NumberAnimation { to: 1.0; duration: 450; easing.type: Easing.InOutSine }
                  onStopped: beltSwitch.opacity = 1.0
                }

                PanelToolTip {
                  visible: beltSwitch.containsMouse
                  text: root.service && root.service.walking
                        ? "pauses the belt; flip again to resume"
                        : (root.service && root.service.paused
                           ? "resumes at the set speed and incline"
                           : "starts at the set speed and incline")
                  fontFamily: root.family
                }
              }
            }
          }
        }

        // ---- steps: the main number
        //
        // Full width with centering inside it: with plain centering the label
        // changed width along with the number and twitched while moving the
        // cursor across the grid — and here it changes with every cell.
        Item {
          width: parent.width
          height: Math.round(52 * 1.25)
          RollText {
            anchors.centerIn: parent
            text: Model.formatSteps(root.steps)
            color: root.fg
            fontFamily: root.family
            fontSize: 52
            bold: true
          }
        }

        // ---- progress bar + when it ends
        Column {
          width: parent.width
          spacing: Style.space(6)

          Rectangle {
            x: Style.space(16)
            width: parent.width - Style.space(32)
            height: Style.space(8)
            radius: height / 2
            // Track from the theme, like the sliders in Omarchy panels.
            color: root.bar ? Style.selectedFillFor(root.bar.foreground, Color.accent)
                            : Style.selectedFill

            Rectangle {
              width: parent.width * root.progress
              height: parent.height
              radius: parent.radius
              color: root.progress >= 1 ? (root.bar ? root.bar.urgent : Color.urgent) : root.fg
              opacity: root.lentGoalOpacity
              // Short: it runs together with the rolling digits whenever the
              // previewed day changes, and a longer one turns into floating.
              Behavior on width { NumberAnimation { duration: 110; easing.type: Easing.OutCubic } }
            }

            // The start's countdown, in place of the goal fill.
            Rectangle {
              visible: root.barLent
              width: parent.width * root.countdown
              height: parent.height
              radius: parent.radius
              color: root.fg
              opacity: root.countdownOpacity
            }

            // A notch at each second, cut in the panel's own colour, so the
            // run reads as 3-2-1. They come and go with the dimming.
            Repeater {
              model: root.barLent ? root.countdownTicks : []
              Rectangle {
                required property var modelData
                x: Math.round(parent.width * modelData) - 1
                width: 2
                height: parent.height
                color: Qt.rgba(Color.popups.background.r, Color.popups.background.g,
                               Color.popups.background.b, 1)
                opacity: 1 - root.lentGoalOpacity
              }
            }
          }

          Text {
            id: captionText
            width: parent.width
            height: Math.round(Style.font.bodySmall * 1.6)
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            text: root.caption
            color: root.fg
            opacity: 0.7
            // The countdown's lines dip out and back in, the numbers too, so
            // each second lands as a beat. Off otherwise: previewing
            // days swaps this line too, and it should keep up with the numbers.
            Behavior on text {
              enabled: root.captionBeats
              SequentialAnimation {
                NumberAnimation { target: captionText; property: "opacity"; to: 0; duration: Style.duration(90); easing.type: Easing.InSine }
                PropertyAction {}
                NumberAnimation { target: captionText; property: "opacity"; to: 0.7; duration: Style.duration(160); easing.type: Easing.OutSine }
              }
            }
            font.family: root.family
            font.pixelSize: Style.font.bodySmall
          }
        }

        // ---- calories, time, distance
        // Three equal columns instead of a content-sized row: otherwise every
        // change in digit count shifts all three sideways.
        Row {
          id: statsRow
          width: parent.width
          spacing: Style.space(28)
          height: Math.round(Style.font.subtitle * 1.5 + Style.font.caption * 1.7)

          readonly property real cellWidth:
            Math.max(0, (width - spacing * 2) / 3)

          Repeater {
            // A fixed model with the values looked up: a model built from the
            // values would rebuild the three cells on every step, and a
            // rebuilt number cannot roll.
            model: ["calories", "time", "distance"]
            Column {
              id: stat
              required property string modelData
              readonly property string value: modelData === "calories" ? root.shownKcal + " kcal"
                : modelData === "time" ? Model.formatDuration(root.shownElapsed)
                : Model.formatDistance(root.shownDistance)
              width: statsRow.cellWidth
              spacing: Style.space(2)
              RollText {
                anchors.horizontalCenter: parent.horizontalCenter
                text: stat.value
                color: root.fg
                fontFamily: root.family
                fontSize: Style.font.subtitle
              }
              Text {
                width: parent.width
                horizontalAlignment: Text.AlignHCenter
                elide: Text.ElideRight
                text: stat.modelData
                color: root.fg
                opacity: 0.55
                font.family: root.family
                font.pixelSize: Style.font.caption
                font.capitalization: Font.AllUppercase
                font.letterSpacing: 0.4
              }
            }
          }
        }


        PanelSeparator { width: parent.width }

        // ---- heart rate: today's chart, with the bridge's notes pinned to it
        Column {
          visible: root.hasHeart
          width: parent.width
          spacing: Style.space(6)

          // One line above the chart: the point under the cursor, otherwise
          // the live rate. Fixed height, as above the grid, so nothing jumps.
          Text {
            width: parent.width
            height: Math.round(Style.font.caption * 1.7)
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            text: heartChart.hoverPoint
                  ? Model.heartCaption(heartChart.hoverPoint)
                  : (root.service ? Model.heartSummary(root.service.heartPoints,
                                                       root.service.heartBpm,
                                                       root.service.heartState,
                                                       root.service.heartDevice) : "")
                    + (heartChart.zoomLabel !== "" ? " · " + heartChart.zoomLabel : "")
            color: root.fg
            opacity: 0.75
            font.family: root.family
            font.pixelSize: Style.font.caption
          }

          HeartChart {
            id: heartChart
            x: Style.space(16)
            width: parent.width - Style.space(32)
            height: implicitHeight
            // Bound only while the panel is open: a point arrives every
            // second, and a closed panel has nobody to redraw for.
            points: root.service && root.opened ? root.service.heartPoints : []
            notes: root.service && root.opened ? root.service.heartNotes : []
            foreground: root.fg
            accent: Color.accent
            urgent: root.bar ? root.bar.urgent : Color.urgent
            fontFamily: root.family
          }
        }

        PanelSeparator { visible: root.hasHeart; width: parent.width }

        // ---- grid of the last 13 weeks
        Column {
          width: parent.width
          spacing: Style.space(6)

          // Above the grid only the date of the day under the cursor, centered.
          // The row keeps its height even when empty, so the grid does not jump.
          Text {
            width: parent.width
            height: Math.round(Style.font.caption * 1.7)
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            text: root.hoveredLabel
            color: root.fg
            opacity: 0.75
            font.family: root.family
            font.pixelSize: Style.font.caption
          }

          Grid {
            id: dayGrid
            anchors.horizontalCenter: parent.horizontalCenter

            // Guard over the whole grid area: when the cursor leaves it, we go
            // back to today. A cell's own "I left" is not enough — on a fast move
            // the event can fail to arrive and the last previewed day sticks.
            HoverHandler {
              id: gridHover
              onHoveredChanged: if (!hovered) root.hoveredDay = null
            }
            rows: 7
            columns: root.gridWeeks
            flow: Grid.TopToBottom
            spacing: Style.space(3)

            Repeater {
              model: root.gridModel

              Rectangle {
                required property var modelData
                width: Style.space(13)
                height: width
                radius: Style.space(3)
                opacity: modelData.future ? 0.25 : 1.0
                color: root.levelColor(Model.dayLevel(modelData.steps, root.goal))
                // The selected day outlined in the text color, today in the
                // urgent color; selection matters more — it governs the numbers.
                border.width: modelData.key === root.selectedDay ? 2
                              : (modelData.key === root.todayKey ? 1 : 0)
                border.color: modelData.key === root.selectedDay
                              ? root.fg
                              : (root.bar ? root.bar.urgent : Color.urgent)

                MouseArea {
                  anchors.fill: parent
                  // Over half the gap on each side, so that crossing from cell to
                  // cell never leaves the grid and flashes today's numbers.
                  anchors.margins: -dayGrid.spacing / 2
                  hoverEnabled: true
                  onEntered: root.hoveredDay = modelData
                  onPositionChanged: function(mouse) {
                    var p = mapToItem(dayGrid, mouse.x, mouse.y)
                    hoverSettle.moved(p.x, p.y)
                  }
                  // Only its own exit: when crossing between cells the signals
                  // interleave, and clearing blindly would wipe the day that just
                  // came under the cursor.
                  onExited: if (root.hoveredDay === modelData) root.hoveredDay = null
                }
              }
            }
          }

          // Average over walking days — one number that sums up the grid.
          Text {
            width: parent.width
            height: Math.round(Style.font.bodySmall * 1.6)
            horizontalAlignment: Text.AlignHCenter
            verticalAlignment: Text.AlignVCenter
            elide: Text.ElideRight
            visible: root.hasHistory
            text: "You average " + Model.formatSteps(root.dayAverage.steps) + " steps a day"
            color: root.fg
            opacity: 0.55
            font.family: root.family
            font.pixelSize: Style.font.bodySmall
          }

          Text {
            anchors.horizontalCenter: parent.horizontalCenter
            visible: !root.hasHistory
            text: "history starts with your first walk"
            color: root.fg
            opacity: 0.5
            font.family: root.family
            font.pixelSize: Style.font.caption
          }
        }

        PanelSeparator { width: parent.width }

        // ---- controls: two tiles, arrows next to the value
        Row {
          anchors.horizontalCenter: parent.horizontalCenter
          spacing: Style.space(10)

          Repeater {
            // Fixed labels: "speed after start" did not fit in the tile and
            // stretched both. That the value is still waiting for a start shows
            // in the dimming and in the tooltip. The model is fixed too, with
            // the values looked up, so the numbers roll and are not rebuilt.
            model: ["speed", "incline"]

            Rectangle {
              id: tile
              required property string modelData
              // The treadmill reports incline in percent (0–9%), so the
              // percent sign belongs to the value, not the label.
              readonly property string value: modelData === "speed" ? root.shownSpeed.toFixed(1) + " km/h"
                                                                    : String(Math.round(root.shownIncline)) + "%"
              width: Math.round((column.width - Style.space(42)) / 2)
              height: tileRow.implicitHeight + Style.space(10)
              radius: Style.space(8)
              color: Util.alpha(root.fg, 0.07)

              Row {
                id: tileRow
                anchors.centerIn: parent
                spacing: Style.space(4)

                PanelActionButton {
                  anchors.verticalCenter: parent.verticalCenter
                  iconText: "−"
                  tooltipText: (tile.modelData === "speed" ? "0.5 km/h slower" : "lower the incline")
                               + (root.service && root.service.walking ? "" : " — set once it starts")
                  foreground: root.fg
                  enabled: root.service !== null
                  onClicked: tile.modelData === "speed" ? root.bumpSpeed(-0.5) : root.bumpIncline(-1)
                }

                Column {
                  anchors.verticalCenter: parent.verticalCenter
                  spacing: Style.space(1)

                  RollText {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: tile.value
                    color: root.fg
                    opacity: root.service && root.service.walking ? 1.0 : 0.7
                    fontFamily: root.family
                    fontSize: Style.font.subtitle
                  }

                  Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: tile.modelData
                    color: root.fg
                    opacity: 0.5
                    font.family: root.family
                    font.pixelSize: Style.font.caption
                    font.capitalization: Font.AllUppercase
                    font.letterSpacing: 0.4
                    elide: Text.ElideRight
                    width: Math.min(implicitWidth, tileRow.parent.width - Style.space(56))
                    horizontalAlignment: Text.AlignHCenter
                  }
                }

                PanelActionButton {
                  anchors.verticalCenter: parent.verticalCenter
                  iconText: "+"
                  tooltipText: (tile.modelData === "speed" ? "0.5 km/h faster" : "raise the incline")
                               + (root.service && root.service.walking ? "" : " — set once it starts")
                  foreground: root.fg
                  enabled: root.service !== null
                  onClicked: tile.modelData === "speed" ? root.bumpSpeed(0.5) : root.bumpIncline(1)
                }
              }
            }
          }
        }

      }
    }
  }
}
