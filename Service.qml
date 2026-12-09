import QtQuick
import Quickshell
import Quickshell.Io
import "shared" as Shared

// Keeps the treadmill bridge alive for the whole session, regardless of whether
// the panel is open. The shell mounts this file at startup (shell.qml:_syncServices)
// and exposes it to the widget via shell.serviceFor("io.github.ncr.spacewalk").
Item {
  id: root

  property var shell: null
  property var manifest: null

  // Settings come from the widget's entry in shell.json — the widget injects
  // them here, because it is the one that gets them from the bar.
  property string address: ""
  property int dailyGoal: 10000
  property real startSpeed: 2.5
  property real startIncline: 3
  property real strideMeters: 0
  // Port on which the iPhone shortcut receives transitions. 0 (the default) means
  // the server does not start at all — it is enabled only by a settings entry.
  property int phonePort: 0
  // Heart rate strap: "" takes the first one in reach that advertises the
  // standard Heart Rate service, "off" leaves straps alone.
  property string heartAddress: ""
  // A rate that stays above this gets a note on the chart. 0 turns it off.
  property int heartLimit: 150

  // State read by the widget and the panel.
  // Not "state": that is a built-in Item property and Qt's own state mechanism.
  property string today: ""
  // The treadmill link: starting | releasing | scanning | found | connecting |
  // connected | disconnected | not_found | stopping
  property string linkState: "starting"
  property bool connected: linkState === "connected"
  property real speed: 0
  property real incline: 0
  // What gets requested after start. A standing treadmill reports zeros, so
  // without this the panel would have nothing to show.
  property real targetSpeed: 2.5
  property real targetIncline: 3
  property int daySteps: 0
  property int daySteps0: 0              // day steps at session start — for pace
  property int dayDistanceM: 0
  property int dayKcal: 0
  property int dayElapsedS: 0
  property int sessionElapsedS: 0
  property bool walking: false
  // A command sent to the belt, not yet reflected in its readings. The panel
  // throws the switch knob to `intendedWalking` at once and pulses it until
  // the belt catches up, so a press never looks like it did nothing. The belt
  // takes a few seconds to spin up or coast to a stop, hence the watchdog.
  property bool commandPending: false
  property bool intendedWalking: false
  property string lastError: ""
  // Start progress, shown in the panel. The treadmill starts with a delay and
  // accepts targets only once up to speed, so without this Start looks dead.
  property string phaseName: ""
  property string phaseText: ""
  // When the last start, pause or stop went out, and when the last reading
  // came in (Date.now() ms; 0 = never). The panel counts the start's seconds
  // from the one and notices a silent treadmill from the other: it sends a
  // reading a second, standing or not.
  property real commandAt: 0
  property real lastDataAt: 0
  // The start's steps, and since when one of them has been under way: a
  // resume the bridge kicks off itself, when you step back on the belt, has
  // no command from the panel to count from.
  readonly property var busyPhases: ["sending", "waiting", "control", "starting", "unconfirmed", "spinup", "setting"]
  property real busySince: 0
  // The treadmill's own countdown from a start to a moving belt (3-4 s, the
  // same every time): the bridge announces how long it expects it to take,
  // from the last starts, and says when the belt moved. The panel lends its
  // goal bar to it meanwhile.
  property bool spinupActive: false
  property real spinupAt: 0
  property int spinupExpectMs: 3600
  signal spinupMoved()
  signal spinupCancelled()
  property bool wasBusy: false
  onPhaseNameChanged: {
    var busy = busyPhases.indexOf(phaseName) !== -1
    if (busy && !wasBusy) busySince = Date.now()
    wasBusy = busy
  }
  // running | easing | paused | stopped. Easing means the bridge is slowing the
  // belt down itself (a pause, or nobody walking) and a start or a step brings
  // the set speed back at once. Paused means you stepped off the belt and can
  // resume; stopped, that the treadmill halted on command or via the switch.
  property string beltState: "stopped"
  // Totals from recent days: {"2026-09-01": {steps, distance_m, kcal, elapsed_s}}.
  // The bridge reads the directory once at startup, so the grid does not hit
  // the disk every time the panel opens.
  property var history: ({})
  readonly property bool paused: beltState === "paused"
  // The strap: off | idle | scanning | connecting | connected. heartBpm 0 means
  // no reading.
  property string heartState: "idle"
  property int heartBpm: 0
  property string heartDevice: ""
  property int heartBattery: -1
  // Today's chart. Points are [unix time, bpm, speed, incline, walking], one a
  // second (six hours' worth are kept);
  // notes are {at, kind, text, bpm}. The bridge keeps both on disk and sends
  // them whole on "heart-series", then point by point.
  property var heartPoints: []
  property var heartNotes: []
  readonly property int heartPointsMax: 21600
  // Where the open panel's card sits on screen ("x y w h"), published by
  // Panel.qml for tools/hero-set; empty string when the panel is closed.
  property string panelRect: ""

  Timer {
    id: phaseClear
    interval: 6000
    onTriggered: { root.phaseName = ""; root.phaseText = "" }
  }
  property int linesSeen: 0

  // Two timestamped step samples — pace is computed from the last minute, not
  // the session average, so the forecast reacts right away after a break.
  property var paceOld: null
  property var paceNew: null

  readonly property string scriptPath: {
    var dir = String(Qt.resolvedUrl("."))
    return dir.replace(/^file:\/\//, "") + "spacewalk-service.py"
  }

  function applySettings(settings) {
    if (!settings) return
    var changedTransport = false
    if (settings.address !== undefined && settings.address !== null && settings.address !== address) {
      address = String(settings.address)
      changedTransport = true
    }
    if (settings.strideMeters !== undefined && settings.strideMeters !== null
        && Number(settings.strideMeters) !== strideMeters) {
      strideMeters = Number(settings.strideMeters)
      changedTransport = true
    }
    if (settings.dailyGoal !== undefined && settings.dailyGoal !== null)
      dailyGoal = Math.max(1, Math.round(Number(settings.dailyGoal)))
    if (settings.startSpeed !== undefined && settings.startSpeed !== null)
      startSpeed = Number(settings.startSpeed)
    if (settings.startIncline !== undefined && settings.startIncline !== null)
      startIncline = Number(settings.startIncline)
    if (settings.phonePort !== undefined && settings.phonePort !== null
        && Math.round(Number(settings.phonePort)) !== phonePort) {
      phonePort = Math.round(Number(settings.phonePort))
      changedTransport = true
    }
    if (settings.heartAddress !== undefined && settings.heartAddress !== null
        && String(settings.heartAddress) !== heartAddress) {
      heartAddress = String(settings.heartAddress)
      changedTransport = true
    }
    if (settings.heartLimit !== undefined && settings.heartLimit !== null
        && Math.round(Number(settings.heartLimit)) !== heartLimit) {
      heartLimit = Math.round(Number(settings.heartLimit))
      changedTransport = true
    }
    if (changedTransport && bridge.running) restart()
  }

  Timer {
    id: pendingWatchdog
    interval: 12000
    onTriggered: root.commandPending = false
  }

  function beginCommand(wantWalking) {
    intendedWalking = wantWalking
    commandPending = true
    commandAt = Date.now()
    pendingWatchdog.restart()
  }

  function send(command) {
    if (!bridge.running) {
      lastError = "the bridge is not running"
      return
    }
    bridge.write(command + "\n")
  }

  // The bridge re-sends speed and incline on its own a dozen or so seconds
  // after start — the treadmill ignores targets set before it reaches 1 km/h.
  //
  // We start with what the panel shows (targetSpeed/targetIncline), not the
  // settings values: with the belt stopped, the arrows change the former, and
  // the treadmill is expected to honor them after start.
  function start() {
    phaseText = "sending start..."
    phaseName = "sending"
    beginCommand(true)
    send("start " + Number(targetSpeed).toFixed(1) + " " + Math.round(targetIncline))
  }

  function stop() { phaseText = "stopping..."; beginCommand(false); send("stop") }
  function pause() { phaseText = "pausing..."; beginCommand(false); send("pause") }
  function setSpeed(kmh) {
    targetSpeed = kmh          // immediately in the panel, even when the belt is stopped
    send("speed " + Number(kmh).toFixed(1))
  }

  function setIncline(percent) {
    targetIncline = Math.round(percent)
    send("incline " + Math.round(percent))
  }

  function restart() {
    bridge.running = false
    connectDelay.restart()
  }

  // Restart the persistent Bluetooth backend, not only this UI's socket client.
  // This recovers a scanner stuck after the adapter disappears and returns.
  readonly property bool reconnecting: reconnectProcess.running
  function reconnect() {
    if (reconnecting) return
    lastError = ""
    commandPending = false
    pendingWatchdog.stop()
    phaseName = ""
    phaseText = ""
    reconnectProcess.running = true
  }

  Process {
    id: reconnectProcess
    command: ["systemctl", "--user", "restart", "omarchy-spacewalk.service"]
    stderr: StdioCollector {}
    onExited: function(code) {
      if (code !== 0) root.lastError = "reconnect failed: " + stderr.text.trim()
    }
  }

  function handleLine(line) {
    var text = String(line).trim()
    if (text === "") return
    linesSeen++
    var msg
    try {
      msg = JSON.parse(text)
    } catch (e) {
      lastError = text
      return
    }
    if (msg.t === "status") {
      linkState = msg.state
      if (msg.state !== "connected") {
        walking = false; commandPending = false; pendingWatchdog.stop()
        if (spinupActive) { spinupActive = false; spinupCancelled() }
      }
    } else if (msg.t === "error") {
      lastError = msg.msg || ""
    } else if (msg.t === "phase") {
      phaseName = msg.phase || ""
      phaseText = msg.text || ""
      // A start that never took, or a belt that would not spin up: stop the
      // pulse so the switch does not wait forever.
      if (["failed", "error", "partial"].indexOf(phaseName) !== -1) {
        commandPending = false
        pendingWatchdog.stop()
      }
      // A start that waits for a coasting belt to halt takes up to 10 s before
      // it even goes out: each step the bridge reports keeps the knob thrown.
      else if (commandPending && busyPhases.indexOf(phaseName) !== -1) pendingWatchdog.restart()
      // The belt-is-moving message clears itself — the rest stays, because it describes state.
      if (phaseName === "running") phaseClear.restart()
    } else if (msg.t === "spinup") {
      if (msg.expect_ms !== undefined) {
        spinupExpectMs = msg.expect_ms
        spinupAt = Date.now()
        spinupActive = true
      } else if (spinupActive) {
        spinupActive = false
        if (msg.moved_ms !== undefined) spinupMoved()
        else spinupCancelled()
      }
    } else if (msg.t === "history") {
      history = msg.days || ({})
    } else if (msg.t === "belt") {
      beltState = msg.state || "stopped"
      walking = speed > 0.1 && beltState !== "easing"
    } else if (msg.t === "targets") {
      if (msg.target_speed !== null && msg.target_speed !== undefined) targetSpeed = msg.target_speed
      if (msg.target_incline !== null && msg.target_incline !== undefined) targetIncline = msg.target_incline
    } else if (msg.t === "data") {
      applyData(msg)
    } else if (msg.t === "heart") {
      heartState = msg.state || "idle"
      heartBpm = msg.bpm || 0
      heartDevice = msg.device || ""
      heartBattery = msg.battery === undefined || msg.battery === null ? -1 : msg.battery
    } else if (msg.t === "hr_point") {
      // A point the series reply already carried arrives once more right after it.
      var last = heartPoints.length > 0 ? heartPoints[heartPoints.length - 1][0] : 0
      if (msg.point && msg.point[0] > last)
        heartPoints = heartPoints.concat([msg.point]).slice(-heartPointsMax)
    } else if (msg.t === "hr_note") {
      heartNotes = heartNotes.concat([{ at: msg.at, kind: msg.kind, text: msg.text, bpm: msg.bpm }])
    } else if (msg.t === "hr_series") {
      if (msg.reset) { heartPoints = []; heartNotes = msg.notes || [] }
      if (msg.points) heartPoints = heartPoints.concat(msg.points).slice(-heartPointsMax)
    } else if (msg.t === "lifecycle") {
      // A bridge that has just started holds today's chart from its file; this
      // client may have been attached before it came up.
      if (msg.event === "started") send("heart-series")
    }
  }

  onWalkingChanged: if (commandPending && walking === intendedWalking) {
    commandPending = false
    pendingWatchdog.stop()
  }

  function applyData(msg) {
    lastDataAt = Date.now()
    if (msg.speed !== undefined) {
      speed = msg.speed
      // A belt the bridge eases down still moves, but the walk is over: the
      // switch shows it off, so the next press is a start, not a second pause.
      walking = msg.speed > 0.1 && beltState !== "easing"
    }
    if (msg.incline !== undefined) incline = msg.incline
    if (msg.elapsed_s !== undefined) sessionElapsedS = msg.elapsed_s
    if (msg.day_steps !== undefined) {
      daySteps = msg.day_steps
      var sample = { time: Date.now(), steps: msg.day_steps }
      // Keep a sample from ~60 s ago: the new one becomes the old one only after a minute.
      if (!paceNew) { paceNew = sample; paceOld = sample }
      else if (sample.time - paceNew.time >= 20000) { paceOld = paceNew; paceNew = sample }
      else paceNew = sample
    }
    if (msg.day_distance_m !== undefined) dayDistanceM = msg.day_distance_m
    if (msg.day_kcal !== undefined) dayKcal = msg.day_kcal
    if (msg.day_elapsed_s !== undefined) dayElapsedS = msg.day_elapsed_s

    // The grid draws from history, and today changes every second — we swap it
    // in live instead of waiting for the next directory read.
    if (msg.day !== undefined) {
      var next = ({})
      for (var k in history) next[k] = history[k]
      next[msg.day] = { steps: daySteps, distance_m: dayDistanceM,
                        kcal: dayKcal, elapsed_s: dayElapsedS }
      history = next
      today = msg.day
    }
  }

  // Started only after the object is built: with `running: true` written
  // directly, the process launches before stdout gets its SplitParser, and the
  // first (in practice, all) lines are lost.
  Component.onCompleted: {
    Shared.ServiceRegistry.service = root
    connectDelay.restart()
  }
  Component.onDestruction: {
    if (Shared.ServiceRegistry.service === root) Shared.ServiceRegistry.service = null
  }

  // Let the bar inject settings before attaching; default transport arguments
  // during construction must not reconfigure the persistent BLE service.
  Timer {
    id: connectDelay
    interval: 250
    onTriggered: bridge.running = true
  }

  // State inspection from the terminal: `omarchy-shell spacewalk state`.
  // console.log from a user plugin does not reach the system journal, so this
  // is the only way to look inside the service live.
  IpcHandler {
    target: "spacewalk"

    function dump(): string {
      return JSON.stringify({
        linkState: root.linkState, linesSeen: root.linesSeen, speed: root.speed,
        incline: root.incline, targetSpeed: root.targetSpeed, targetIncline: root.targetIncline,
        beltState: root.beltState, phase: root.phaseName, phaseText: root.phaseText,
        walking: root.walking, daySteps: root.daySteps,
        dayKcal: root.dayKcal, dayElapsedS: root.dayElapsedS,
        dayDistanceM: root.dayDistanceM, lastError: root.lastError,
        heartState: root.heartState, heartBpm: root.heartBpm, heartDevice: root.heartDevice,
        heartBattery: root.heartBattery, heartPoints: root.heartPoints.length,
        heartNotes: root.heartNotes.length
      })
    }

    function start(): string { root.start(); return "ok" }
    function stop(): string { root.stop(); return "ok" }
    function speed(kmh: real): string { root.setSpeed(kmh); return "ok" }
    function incline(percent: real): string { root.setIncline(percent); return "ok" }

    // Panel from the keyboard and for tools/hero-set: via the shell, because the
    // panel lives in the bar and can exist once per monitor — there is one
    // service. panelRect is reported by the panel, empty string means "closed".
    function open(): void { if (root.shell) root.shell.summon("io.github.ncr.spacewalk") }
    function close(): void { if (root.shell) root.shell.hide("io.github.ncr.spacewalk") }
    function toggle(): void { if (root.shell) root.shell.toggle("io.github.ncr.spacewalk") }
    function panelRect(): string { return root.panelRect }

    // The start's countdown in the panel, without the belt: the bar runs as
    // if a start had gone out and the belt moves after `movedMs`. For looking
    // at the animation (tools/countdown-film); the treadmill is not touched.
    function rehearseCountdown(movedMs: int): string {
      if (root.spinupActive) return "a start is under way"
      root.spinupExpectMs = root.spinupExpectMs > 0 ? root.spinupExpectMs : 3600
      root.spinupAt = Date.now()
      root.spinupActive = true
      rehearsal.interval = Math.max(100, movedMs)
      rehearsal.restart()
      return "ok"
    }
  }

  Timer {
    id: rehearsal
    onTriggered: if (root.spinupActive) { root.spinupActive = false; root.spinupMoved() }
  }

  Process {
    id: bridge
    stdinEnabled: true
    command: {
      var argv = ["python3", root.scriptPath]
      if (root.address !== "") argv.push("--address", root.address)
      if (root.strideMeters > 0) argv.push("--stride", String(root.strideMeters))
      argv.push("--speed", String(root.startSpeed), "--incline", String(root.startIncline))
      // Server for the iPhone shortcut. We pass just the port — the bridge binds
      // to the Tailscale address, so it is not visible outside your own devices.
      if (root.phonePort > 0) argv.push("--serve", ":" + root.phonePort)
      if (root.heartAddress !== "") argv.push("--heart-address", root.heartAddress)
      argv.push("--heart-limit", String(root.heartLimit))
      return argv
    }
    // The chart so far. Live points only ever add to it, and a panel reload
    // starts this client with nothing.
    onStarted: root.send("heart-series")
    stdout: SplitParser { onRead: function(line) { root.handleLine(line) } }
    stderr: SplitParser { onRead: function(line) { root.lastError = String(line) } }
    onExited: function(code) {
      root.linkState = "disconnected"
      root.walking = false
      // The bridge should never exit — it reconnects on its own. If it does die
      // (missing python-bleak, a syntax error), we bring it back after a moment, not in a loop.
      bridgeRestart.restart()
    }
  }

  Timer {
    id: bridgeRestart
    interval: 10000
    onTriggered: if (!bridge.running) bridge.running = true
  }
}
