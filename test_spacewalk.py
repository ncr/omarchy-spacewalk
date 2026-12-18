import asyncio
import contextlib
import importlib.util
import io
import json
import math
import os
import signal
import sys
from pathlib import Path
import tempfile
import time
import unittest
from unittest import mock


def module(name, filename):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(filename))
    obj = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(obj)
    return obj


bridge = module("bridge", "spacewalk-bridge.py")
service = module("service", "spacewalk-service.py")
# CounterTests swaps bridge.emit for a stub; the log tests need the real one.
real_emit = bridge.emit


async def settle():
    """Lets every queued disk write land and its follow-up run on the loop."""
    await asyncio.wrap_future(bridge.DISK.submit(lambda: None))
    await asyncio.sleep(0)


class CounterTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bridge.STATE_DIR = Path(self.temp.name)
        bridge.OPEN_SESSION_PATH = bridge.STATE_DIR / "session-open.json"
        bridge.SESSIONS_PATH = bridge.STATE_DIR / "sessions.jsonl"
        bridge.TARGETS_PATH = bridge.STATE_DIR / "targets.json"
        bridge.emit = lambda obj: None

    def test_reconnect_credits_offline_steps_once(self):
        day = bridge.DayTotals()
        day.update({"steps": 0})
        day.update({"steps": 481})
        day.save()
        bridge.disk_idle()
        for value in [525, 525, 525, 526]:
            day = bridge.DayTotals()
            day.update({"steps": value})
            day.save()
            bridge.disk_idle()
            self.assertEqual(day.totals["steps"], value)

    def test_reset_zero_is_persisted_without_new_steps(self):
        day = bridge.DayTotals()
        day.update({"steps": 0})
        day.update({"steps": 525})
        day.save()
        day.update({"steps": 0})
        day.save()
        bridge.disk_idle()
        day = bridge.DayTotals()
        self.assertEqual(day.session["steps"], 0)
        day.update({"steps": 600})
        self.assertEqual(day.totals["steps"], 1125)

    def test_each_displayed_gain_is_already_on_disk(self):
        b = bridge.Bridge(None, None, 0)
        b.adopt_targets = lambda sample: None
        values = iter([0, 481, 525, 0, 1])
        old_parse = bridge.parse_treadmill_data
        bridge.parse_treadmill_data = lambda data: {"steps": next(values)}
        self.addCleanup(setattr, bridge, "parse_treadmill_data", old_parse)
        observed = []
        def check(event):
            if event.get("t") == "data":
                saved = json.loads(b.day.path.read_text())
                self.assertEqual(saved["steps"], event["day_steps"])
                self.assertEqual(saved["session_ref"]["steps"], event["steps"])
                observed.append(event["day_steps"])
        bridge.emit = check
        async def feed():
            for _ in range(5):
                b.on_treadmill_data(None, b"dummy")
                await settle()
        asyncio.run(feed())
        self.assertEqual(observed, [0, 481, 525, 525, 526])

    def test_readings_do_not_wait_for_a_slow_disk(self):
        b = bridge.Bridge(None, None, 0)
        b.adopt_targets = lambda sample: None
        values = iter(range(0, 1000, 10))
        old_parse, old_write = bridge.parse_treadmill_data, bridge.write_state
        bridge.parse_treadmill_data = lambda data: {"steps": next(values)}
        self.addCleanup(setattr, bridge, "parse_treadmill_data", old_parse)
        self.addCleanup(setattr, bridge, "write_state", old_write)
        writes = []
        def slow_write(path, text):
            time.sleep(0.3)             # an fsync under a disk-heavy test suite
            writes.append(path)
            old_write(path, text)
        bridge.write_state = slow_write
        events = []
        bridge.emit = lambda obj, log=True: events.append(obj)
        async def feed():
            started = time.monotonic()
            for _ in range(10):
                b.on_treadmill_data(None, b"dummy")
            handed_over = time.monotonic() - started
            await settle()
            return handed_over
        handed_over = asyncio.run(feed())
        self.assertLess(handed_over, 0.1)
        # Ten readings during one slow write: the queue keeps the newest text
        # only, and only the newest reading goes out.
        self.assertLessEqual(writes.count(b.day.path), 2)
        data = [e for e in events if e.get("t") == "data"]
        self.assertEqual(data[-1]["day_steps"], 90)
        self.assertEqual(json.loads(b.day.path.read_text())["steps"], 90)
        self.assertLessEqual(len(data), 2)

    def test_empty_belt_does_not_add_distance(self):
        day = bridge.DayTotals()
        day.update({"steps": 0, "distance_m": 0})
        day.update({"steps": 0, "distance_m": 100})
        day.update({"steps": 1, "distance_m": 110})
        self.assertEqual(day.totals["distance_m"], 10)

    def test_failed_disk_write_does_not_publish_uncommitted_total(self):
        b = bridge.Bridge(None, None, 0)
        b.adopt_targets = lambda sample: None
        b.day.update({"steps": 0})
        old_parse, old_write = bridge.parse_treadmill_data, bridge.write_state
        bridge.parse_treadmill_data = lambda data: {"steps": 44}
        def failed_write(*args):
            raise OSError("disk unavailable")
        bridge.write_state = failed_write
        self.addCleanup(setattr, bridge, "parse_treadmill_data", old_parse)
        self.addCleanup(setattr, bridge, "write_state", old_write)
        events = []
        bridge.emit = events.append
        async def feed():
            b.on_treadmill_data(None, b"dummy")
            await settle()
            self.assertFalse(any(e.get("t") == "data" for e in events))
            self.assertFalse(b.day.path.exists())
            bridge.write_state = old_write
            b.on_treadmill_data(None, b"dummy")
            await settle()
        asyncio.run(feed())
        self.assertEqual([e for e in events if e.get("t") == "data"][-1]["day_steps"], 44)
        self.assertEqual(json.loads(b.day.path.read_text())["steps"], 44)


class HeartPacketTests(unittest.TestCase):
    def test_magene_packet(self):
        # As received from the strap: 8-bit rate, contact sensed, RR present.
        self.assertEqual(bridge.parse_heart_rate(bytes.fromhex("16607102")),
                         {"bpm": 96, "contact": True})

    def test_wide_rate_and_no_contact_sensor(self):
        self.assertEqual(bridge.parse_heart_rate(bytes([0x01, 0x2C, 0x01])),
                         {"bpm": 300, "contact": None})

    def test_contact_lost(self):
        self.assertEqual(bridge.parse_heart_rate(bytes([0x04, 0])), {"bpm": 0, "contact": False})

    def test_truncated(self):
        self.assertEqual(bridge.parse_heart_rate(b"\x01\x60"), {})
        self.assertEqual(bridge.parse_heart_rate(b""), {})


class HeartNotesTests(unittest.TestCase):
    def run_stream(self, notes, stream, start=0.0):
        """stream: (seconds, bpm, speed, incline) stretches, fed at 2 readings/s."""
        out, now = [], start
        for seconds, bpm, speed, incline in stream:
            for _ in range(int(seconds * 2)):
                value = bpm(now) if callable(bpm) else bpm
                for note in notes.feed(now, round(value), speed, incline):
                    out.append((now, note))
                now += 0.5
        return out, now

    def kinds(self, found):
        return [note["kind"] for _, note in found]

    def test_jump_at_steady_load(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [(200, 100, 2.5, 3), (30, 125, 2.5, 3)])
        self.assertEqual(self.kinds(found), ["jump"])
        at, note = found[0]
        # Reported once the new rate has held, not at its first reading.
        self.assertAlmostEqual(at, 200 + bridge.HeartNotes.JUMP_HOLD, delta=1.0)
        self.assertEqual(note["text"], "Jumped from 100 to 125 bpm within 20 s at a steady 2.5 km/h, 3%")

    def test_short_spike_is_not_a_jump(self):
        found, _ = self.run_stream(bridge.HeartNotes(),
                                   [(200, 100, 2.5, 3), (2, 190, 2.5, 3), (60, 100, 2.5, 3)])
        self.assertEqual(found, [])

    def test_dropout_is_not_a_jump(self):
        found, _ = self.run_stream(bridge.HeartNotes(),
                                   [(200, 100, 2.5, 3), (3, 45, 2.5, 3), (60, 100, 2.5, 3)])
        self.assertEqual(found, [])

    def test_rise_after_a_faster_belt_is_only_a_load_marker(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [(200, 100, 2.5, 3), (60, 125, 4.0, 3)])
        self.assertEqual(self.kinds(found), ["load"])
        self.assertEqual(found[0][1]["text"], "Now 4.0 km/h, 3% (was 2.5 km/h, 3%)")

    def test_belt_ramp_gives_one_marker(self):
        ramp = [(1, 90, speed / 10, 0) for speed in range(10, 26)]
        found, _ = self.run_stream(bridge.HeartNotes(), [(30, 90, 0, 0)] + ramp + [(30, 95, 2.5, 0)])
        self.assertEqual([(note["kind"], note["text"]) for _, note in found],
                         [("belt", "Belt started: 2.5 km/h, 0%")])

    def test_fall(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [(200, 130, 2.5, 3), (30, 100, 2.5, 3)])
        self.assertEqual(self.kinds(found), ["fall"])

    def test_recovery_after_a_long_walk(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [
            (400, 112, 3.0, 3),
            (70, lambda now: max(90, 112 - (now - 400) * 0.4), 0, 0)])
        self.assertEqual(self.kinds(found), ["belt", "recovery"])
        self.assertEqual(found[1][1]["text"], "Recovery: 112 to 90 bpm in the minute after stopping")

    def test_no_recovery_after_a_short_walk(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [(100, 112, 3.0, 3), (70, 95, 0, 0)])
        self.assertNotIn("recovery", self.kinds(found))

    def test_high_notes_once_until_the_rate_comes_down(self):
        found, _ = self.run_stream(bridge.HeartNotes(limit=150), [
            (120, lambda now: min(155, 120 + now * 0.5), 3.0, 3), (120, 155, 3.0, 3),
            (120, lambda now: max(140, 155 - (now - 240) * 0.5), 3.0, 3),
            (120, lambda now: min(155, 140 + (now - 360) * 0.5), 3.0, 3), (60, 155, 3.0, 3)])
        self.assertEqual(self.kinds(found), ["high", "high"])

    def test_limit_off(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [(300, 170, 3.0, 3)])
        self.assertEqual(found, [])

    def test_drift(self):
        found, _ = self.run_stream(bridge.HeartNotes(), [
            (1500, lambda now: 100 + now / 60, 3.0, 3)])
        self.assertEqual(self.kinds(found), ["drift"])
        self.assertIn("at a steady 3.0 km/h, 3%", found[0][1]["text"])

    def test_silence_starts_the_windows_over(self):
        notes = bridge.HeartNotes()
        _, now = self.run_stream(notes, [(200, 100, 2.5, 3)])
        found, _ = self.run_stream(notes, [(200, 130, 2.5, 3)], start=now + 60)
        self.assertEqual(found, [])


class HeartDayTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        bridge.STATE_DIR = Path(self.temp.name)
        bridge.emit = lambda obj, log=True: None

    def test_restart_keeps_the_chart(self):
        import time
        now = int(time.time())
        day = bridge.HeartDay()
        for i in range(1200):
            day.add("p", [now + i * 5, 100 + i % 7, 2.5, 3], now)
        day.add("n", {"at": now + 50, "kind": "jump", "text": "x", "bpm": 120}, now)
        bridge.disk_idle()
        with day.path.open("a") as fh:
            fh.write("not json\n{\"p\":[1,2]}\n")
        again = bridge.HeartDay()
        self.assertEqual(again.points, day.points)
        self.assertEqual(again.notes, day.notes)
        messages = list(again.messages())
        self.assertTrue(messages[0]["reset"])
        self.assertEqual(len(messages[0]["notes"]), 1)
        self.assertEqual(sum((m["points"] for m in messages[1:]), []), day.points)
        # The service host reads lines with a 64 KB limit.
        self.assertLess(max(len(json.dumps(m)) for m in messages), 32768)

    def test_bridge_buckets_packets_into_points(self):
        import time
        b = bridge.Bridge(None, None, 0)
        events = []
        bridge.emit = lambda obj, log=True: events.append(obj)
        clock = [1_800_000_000.0]
        old_time = time.time
        time.time = lambda: clock[0]
        self.addCleanup(setattr, time, "time", old_time)
        # Two packets a second, one point a second: the mean of its packets.
        for bpm in [100, 104, 110, 110, 0, 0, 0, 0, 120, 121]:
            flags = 0x16 if bpm else 0x14          # rate 0: contact lost
            b.on_heart(None, bytearray([flags, bpm, 0, 0]))
            clock[0] += 0.5
        b.flush_heart_point()
        points = [e["point"] for e in events if e["t"] == "hr_point"]
        self.assertEqual([p[1] for p in points], [102, 110, 120])
        self.assertEqual([p[0] for p in points], [1_800_000_001, 1_800_000_002, 1_800_000_005])
        bridge.disk_idle()
        self.assertEqual(bridge.HeartDay().points, points)

    def test_point_tells_a_walker_from_an_empty_running_belt(self):
        b = bridge.Bridge(None, None, 0)
        bridge.emit = lambda obj, log=True: None

        class Link:
            is_connected = True
        b.client = Link()
        b.latest = {"speed": 2.5, "incline": 3}

        def point():
            b.heart_slot, b.heart_bucket = int(time.time() // bridge.HEART_POINT_SECONDS), [100]
            b.flush_heart_point()
            return b.heart.points[-1]

        b.session_last_move = time.monotonic()            # a step just now
        self.assertEqual(point()[2:], [2.5, 3, 1])
        b.session_last_move = time.monotonic() - 30       # the belt runs on, nobody on it
        self.assertEqual(point()[2:], [2.5, 3, 0])
        b.latest = {"speed": 0, "incline": 3}
        self.assertEqual(point()[2:], [0.0, 3, 0])
        # Points saved before the flag existed still load.
        bridge.disk_idle()
        with b.heart.path.open("a") as fh:
            fh.write('{"p":[5,90,2.5,3]}\n')
        self.assertEqual(bridge.HeartDay().points[-1], [5, 90, 2.5, 3])


class FakeScanner:
    running = 0
    started = 0
    callbacks = []
    modes = []
    passive_fails = False

    def __init__(self, detection_callback, scanning_mode="active", bluez=None):
        self.callback = detection_callback
        self.mode = scanning_mode
        if scanning_mode == "passive":
            assert bluez["or_patterns"]

    async def start(self):
        if FakeScanner.running:
            raise RuntimeError("Operation already in progress")
        if self.mode == "passive" and FakeScanner.passive_fails:
            raise bridge.BleakError("passive scanning on Linux requires BlueZ >= 5.56")
        FakeScanner.running += 1
        FakeScanner.started += 1
        FakeScanner.modes.append(self.mode)
        FakeScanner.callbacks.append(self.callback)

    async def stop(self):
        FakeScanner.running -= 1
        FakeScanner.callbacks.remove(self.callback)

    @classmethod
    def advertise(cls, name):
        for callback in list(cls.callbacks):
            callback(name, None)


class RadioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        FakeScanner.running = FakeScanner.started = 0
        FakeScanner.callbacks = []
        FakeScanner.modes = []
        FakeScanner.passive_fails = False
        old = bridge.BleakScanner
        bridge.BleakScanner = FakeScanner
        self.addCleanup(setattr, bridge, "BleakScanner", old)

    async def test_two_waiters_share_one_scan(self):
        radio = bridge.Radio()
        treadmill = asyncio.create_task(radio.wait_for(lambda d, a: d == "treadmill", 1))
        strap = asyncio.create_task(radio.wait_for(lambda d, a: d == "strap", 1))
        await asyncio.sleep(0.01)
        self.assertEqual(FakeScanner.started, 1)
        FakeScanner.advertise("strap")
        self.assertEqual(await strap, ("strap", None))
        self.assertEqual(FakeScanner.running, 1)      # the treadmill is still being looked for
        FakeScanner.advertise("treadmill")
        self.assertEqual(await treadmill, ("treadmill", None))
        self.assertEqual(FakeScanner.running, 0)

    async def test_listener_does_not_scan_by_itself(self):
        radio = bridge.Radio()
        strap = asyncio.create_task(radio.wait_for(lambda d, a: d == "strap", 1, drives=False))
        await asyncio.sleep(0.01)
        self.assertEqual(FakeScanner.started, 0)
        treadmill = asyncio.create_task(radio.wait_for(lambda d, a: d == "treadmill", 0.05))
        await asyncio.sleep(0.01)
        FakeScanner.advertise("strap")
        self.assertEqual(await strap, ("strap", None))
        self.assertIsNone(await treadmill)
        self.assertEqual(FakeScanner.running, 0)

    async def test_passive_watch_scans_passively(self):
        radio = bridge.Radio()
        watch = asyncio.create_task(radio.wait_for(lambda d, a: d == "treadmill", 1,
                                                   drives="passive"))
        strap = asyncio.create_task(radio.wait_for(lambda d, a: d == "strap", 1, drives=False))
        await asyncio.sleep(0.01)
        self.assertEqual(FakeScanner.modes, ["passive"])
        FakeScanner.advertise("strap")                 # the strap listens in on it
        self.assertEqual(await strap, ("strap", None))
        FakeScanner.advertise("treadmill")
        self.assertEqual(await watch, ("treadmill", None))
        self.assertEqual(FakeScanner.running, 0)

    async def test_active_waiter_takes_over_from_a_passive_one(self):
        radio = bridge.Radio()
        watch = asyncio.create_task(radio.wait_for(lambda d, a: d == "treadmill", 1,
                                                   drives="passive"))
        await asyncio.sleep(0.01)
        strap = asyncio.create_task(radio.wait_for(lambda d, a: d == "strap", 1))
        await asyncio.sleep(0.01)
        self.assertEqual(FakeScanner.modes, ["passive", "active"])
        self.assertEqual(FakeScanner.running, 1)       # never two scans at once
        FakeScanner.advertise("treadmill")             # the active scan serves the watch too
        self.assertEqual(await watch, ("treadmill", None))
        FakeScanner.advertise("strap")
        await strap
        self.assertEqual(FakeScanner.running, 0)

    async def test_passive_watch_resumes_after_the_active_scan(self):
        radio = bridge.Radio()
        watch = asyncio.create_task(radio.wait_for(lambda d, a: d == "treadmill", 1,
                                                   drives="passive"))
        await asyncio.sleep(0.01)
        self.assertIsNone(await radio.wait_for(lambda d, a: False, 0.02))
        self.assertEqual(FakeScanner.modes, ["passive", "active", "passive"])
        FakeScanner.advertise("treadmill")
        self.assertEqual(await watch, ("treadmill", None))

    async def test_failed_passive_scan_reaches_the_waiter(self):
        FakeScanner.passive_fails = True
        radio = bridge.Radio()
        with self.assertRaises(bridge.BleakError):
            await radio.wait_for(lambda d, a: True, 1, drives="passive")
        self.assertEqual(radio.waiters, [])
        self.assertIsNone(radio.scanner)

    def test_passive_patterns_match_the_spacewalk(self):
        # Service data of URTM024 as BlueZ saw it: 16 26 18 01 01 00.
        self.assertIn((0, bridge.AdvertisementDataType.SERVICE_DATA_UUID16, b"\x26\x18"),
                      bridge.PASSIVE_PATTERNS)
        self.assertIn((0, bridge.AdvertisementDataType.COMPLETE_LIST_SERVICE_UUID16, b"\x0d\x18"),
                      bridge.PASSIVE_PATTERNS)

    def test_passive_patterns_stay_few(self):
        # bluetoothd 5.87 crashed registering 8 patterns, 4 worked.
        self.assertLessEqual(len(bridge.PASSIVE_PATTERNS), 4)
        self.assertTrue(all(len(p[2]) <= 2 for p in bridge.PASSIVE_PATTERNS))

    async def test_cancelled_waiter_stops_the_scan(self):
        radio = bridge.Radio()
        task = asyncio.create_task(radio.wait_for(lambda d, a: False, 30))
        await asyncio.sleep(0.01)
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        self.assertEqual(FakeScanner.running, 0)
        self.assertEqual(radio.waiters, [])


class ServiceTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        service.STATE = Path(self.temp.name)
        service.BRIDGE = service.STATE / "fake-bridge.py"
        service.BRIDGE.write_text('''import json, os, sys, time
print(json.dumps({"t":"status","state":"connected"}), flush=True)
print(json.dumps({"t":"data","day":"2026-09-08","day_steps":10042,"pid":os.getpid()}), flush=True)
for line in sys.stdin:
 print(json.dumps({"t":"echo","command":line.strip(),"pid":os.getpid()}), flush=True)
''')
        self.host = service.Host()
        self.sock = str(service.STATE / "test.sock")
        self.server = await asyncio.start_unix_server(self.host.serve_client, path=self.sock)

    async def asyncTearDown(self):
        self.host.stopping = True
        await self.host.stop_bridge()
        if self.host.supervisor:
            self.host.supervisor.cancel()
            await asyncio.gather(self.host.supervisor, return_exceptions=True)
        self.server.close()
        await self.server.wait_closed()

    async def connect(self):
        r, w = await asyncio.open_unix_connection(self.sock)
        w.write(b'{"args":[]}\n')
        await w.drain()
        while True:
            event = json.loads(await asyncio.wait_for(r.readline(), 2))
            if event["t"] == "data":
                return r, w, event

    async def test_twenty_panel_reloads_keep_same_bridge_and_total(self):
        pid = None
        for _ in range(20):
            r, w, event = await self.connect()
            if pid is None:
                pid = event["pid"]
            self.assertEqual(event["pid"], pid)
            self.assertEqual(event["day_steps"], 10042)
            w.write(b"ping\n")
            await w.drain()
            while True:
                reply = json.loads(await asyncio.wait_for(r.readline(), 2))
                if reply["t"] == "echo":
                    break
            self.assertEqual(reply["command"], "ping")
            w.close()
            await w.wait_closed()
        self.assertIsNone(self.host.process.returncode)

    async def test_host_restart_with_connected_and_idle_widgets(self):
        # Exercise Host.run's real SIGTERM/server lifecycle, not just stop_bridge.
        runtime = service.STATE / "runtime"
        sock = runtime / "bridge.sock"
        runner = service.STATE / "host-runner.py"
        runner.write_text("\n".join([
            "import asyncio, importlib.util",
            "from pathlib import Path",
            f"spec = importlib.util.spec_from_file_location('host', {str(Path(service.__file__))!r})",
            "host = importlib.util.module_from_spec(spec)",
            "spec.loader.exec_module(host)",
            f"host.RUNTIME = Path({str(runtime)!r})",
            f"host.SOCKET = Path({str(sock)!r})",
            f"host.STATE = Path({str(service.STATE)!r})",
            f"host.BRIDGE = Path({str(service.BRIDGE)!r})",
            "asyncio.run(host.Host().run())",
        ]))
        for cycle in range(2):
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(runner), start_new_session=True,
                stderr=asyncio.subprocess.PIPE)
            writers = []
            try:
                async with asyncio.timeout(3):
                    while True:
                        try:
                            reader, writer = await asyncio.open_unix_connection(str(sock))
                            break
                        except (FileNotFoundError, ConnectionRefusedError):
                            await asyncio.sleep(.01)
                    writers.append(writer)
                    writer.write(b'{"args":[]}\n')
                    await writer.drain()
                    while True:
                        event = json.loads(await reader.readline())
                        if event["t"] == "data":
                            break
                    self.assertEqual(event["day_steps"], 10042)
                    idle_reader, idle_writer = await asyncio.open_unix_connection(str(sock))
                    writers.append(idle_writer)
                    # Allow the idle client to be accepted, but send no handshake.
                    await asyncio.sleep(.03)
                started = time.monotonic()
                proc.terminate()
                await asyncio.wait_for(proc.wait(), 2)
                self.assertEqual(proc.returncode, 0, (await proc.stderr.read()).decode())
                self.assertLess(time.monotonic() - started, 2)
                self.assertEqual(await asyncio.wait_for(reader.read(), 1), b"")
                self.assertEqual(await asyncio.wait_for(idle_reader.read(), 1), b"")
                self.assertFalse(sock.exists())
            finally:
                for writer in writers:
                    writer.close()
                    await writer.wait_closed()
                # Includes the fake child if a regression strands it behind Host.run.
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()

    async def test_restart_brings_a_new_bridge_without_an_error(self):
        events = []
        self.host.listeners.append(events.append)
        self.assertFalse(await self.host.restart())      # nothing configured yet
        r, w, event = await self.connect()
        pid = event["pid"]
        w.close()
        await w.wait_closed()
        self.assertTrue(await self.host.restart())
        for _ in range(50):
            await asyncio.sleep(0.02)
            if self.host.cache.get("data", {}).get("pid") not in (None, pid):
                break
        self.assertNotEqual(self.host.cache["data"]["pid"], pid)
        self.assertEqual(self.host.args, [])
        self.assertEqual([e for e in events if e["t"] == "error"], [])
        # The old bridge's last "disconnected" is never read: the host has to
        # say the link is down before the new bridge speaks, or clients keep
        # showing the old link as connected.
        statuses = [e["state"] for e in events if e["t"] == "status"]
        self.assertEqual(statuses[-2:], ["starting", "connected"])

    async def test_send_reaches_the_bridge_and_listeners_see_the_reply(self):
        events = []
        self.host.listeners.append(events.append)
        self.assertFalse(await self.host.send(b"ping"))  # no bridge yet
        await self.host.configure([])
        self.assertTrue(await self.host.send(b"ping"))
        for _ in range(50):
            await asyncio.sleep(0.02)
            if any(e["t"] == "echo" for e in events):
                break
        self.assertIn("ping", [e.get("command") for e in events if e["t"] == "echo"])

    async def test_backend_crash_restarts_without_panel(self):
        r, w, event = await self.connect()
        pid = event["pid"]
        w.close()
        await w.wait_closed()
        self.host.process.kill()
        await self.host.process.wait()
        for _ in range(70):
            await asyncio.sleep(0.1)
            if self.host.cache.get("data", {}).get("pid") != pid:
                break
        self.assertNotEqual(self.host.cache["data"]["pid"], pid)
        self.assertEqual(self.host.cache["data"]["day_steps"], 10042)


class InstallationTests(unittest.IsolatedAsyncioTestCase):
    async def test_removal_stops_service(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "manifest.json"
            manifest.write_text("{}")
            stop = asyncio.Event()
            watcher = asyncio.create_task(service.watch_installation(stop, manifest, .01, .04))
            await asyncio.sleep(.03)
            self.assertFalse(stop.is_set())
            manifest.unlink()
            await asyncio.wait_for(watcher, .3)
            self.assertTrue(stop.is_set())

    async def test_brief_update_does_not_stop_service(self):
        with tempfile.TemporaryDirectory() as folder:
            manifest = Path(folder) / "manifest.json"
            manifest.write_text("{}")
            stop = asyncio.Event()
            watcher = asyncio.create_task(service.watch_installation(stop, manifest, .01, .08))
            try:
                manifest.unlink()
                await asyncio.sleep(.03)
                manifest.write_text("{}")
                await asyncio.sleep(.1)
                self.assertFalse(stop.is_set())
            finally:
                watcher.cancel()
                await asyncio.gather(watcher, return_exceptions=True)


class StateDirTestCase(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.dir = Path(self.temp.name)
        for name, value in [("STATE_DIR", self.dir),
                            ("LOG_PATH", self.dir / "bridge.log"),
                            ("OPEN_SESSION_PATH", self.dir / "session-open.json"),
                            ("SESSIONS_PATH", self.dir / "sessions.jsonl"),
                            ("TARGETS_PATH", self.dir / "targets.json"),
                            ("log_bytes", None)]:
            self.addCleanup(setattr, bridge, name, getattr(bridge, name))
            setattr(bridge, name, value)



class LoopErrorTests(StateDirTestCase, unittest.IsolatedAsyncioTestCase):
    """dbus-fast raises a bare EOFError, outside bleak's exceptions, when
    BlueZ has already dropped the link. The loops must outlive it."""

    def setUp(self):
        super().setUp()
        self.events = []
        self.addCleanup(setattr, bridge, "emit", bridge.emit)
        bridge.emit = lambda obj, log=True: self.events.append(obj)
        self.bridge = bridge.Bridge(None, None, 0)

    async def run_briefly(self, coroutine):
        """Runs a loop for a moment and returns it, still running."""
        task = asyncio.create_task(coroutine)
        self.addCleanup(task.cancel)
        await asyncio.sleep(0.05)
        return task

    def errors(self):
        return [e["msg"] for e in self.events if e["t"] == "error"]

    async def test_unexpected_error_does_not_end_the_connection_loop(self):
        async def session():
            raise EOFError()
        self.bridge.session = session
        task = await self.run_briefly(self.bridge.connection_loop())
        self.assertFalse(task.done())
        self.assertTrue(any("EOFError" in msg for msg in self.errors()), self.errors())

    async def idle_loop(self, passive_fails=False):
        """Runs connection_loop against a treadmill that is never on the air,
        and records how the radio is asked to look for it."""
        calls = []
        real_sleep = asyncio.sleep

        async def session():
            calls.append("scan")
            return False

        async def wait_for(match, patience, drives=True):
            calls.append(drives)
            if passive_fails:
                raise bridge.BleakError("no advertisement monitor")
            await real_sleep(0.01)
            return None

        async def sleep(delay):
            calls.append(delay)
            await real_sleep(0.01)
        self.addCleanup(setattr, bridge.asyncio, "sleep", real_sleep)
        bridge.asyncio.sleep = sleep
        self.bridge.session = session
        self.bridge.radio.wait_for = wait_for
        task = asyncio.create_task(self.bridge.connection_loop())
        self.addCleanup(task.cancel)
        await real_sleep(0.1)
        task.cancel()
        bridge.asyncio.sleep = real_sleep
        return calls

    async def test_idle_treadmill_is_watched_without_a_break(self):
        calls = await self.idle_loop()
        # An active scan, then a passive watch straight away, and over again:
        # no sleep in which the treadmill could power on unheard.
        self.assertEqual(calls[:6], ["scan", "passive", "scan", "passive", "scan", "passive"])
        self.assertFalse([c for c in calls if isinstance(c, float)], calls)

    async def test_no_passive_scanning_falls_back_to_breaks(self):
        calls = await self.idle_loop(passive_fails=True)
        self.assertEqual(calls[:4], ["scan", "passive", 10.0, "scan"])
        self.assertEqual(calls.count("passive"), 1)    # asked once, then left alone
        self.assertTrue(any("passive" in msg for msg in self.errors()), self.errors())

    async def test_unexpected_error_does_not_end_the_strap_loop(self):
        async def nothing():
            pass

        async def wait_for(match, patience, drives=True):
            return "strap", None

        async def heart_session(device, adv):
            raise EOFError()
        self.bridge.release_stale_strap = nothing
        self.bridge.radio.wait_for = wait_for
        self.bridge.heart_session = heart_session
        task = await self.run_briefly(self.bridge.heart_loop())
        self.assertFalse(task.done())
        self.assertTrue(any("EOFError" in msg for msg in self.errors()), self.errors())

class ControlClient:
    """A connected treadmill that answers every control-point write with
    success, the way the Spacewalk does once the belt has halted."""
    is_connected = True

    def __init__(self, owner):
        self.owner = owner
        self.writes = []

    async def write_gatt_char(self, uuid, data, response=True):
        self.writes.append(bytes(data))
        self.owner.on_control_reply(None, bytearray(
            [bridge.RESPONSE_CODE, data[0], bridge.RESULT_SUCCESS]))

    def opcodes(self):
        return [w[0] for w in self.writes]


class ControlTestCase(StateDirTestCase, unittest.IsolatedAsyncioTestCase):
    """A bridge connected to a ControlClient, its target loop stubbed out."""

    def setUp(self):
        super().setUp()
        self.events = []
        self.addCleanup(setattr, bridge, "emit", bridge.emit)
        bridge.emit = lambda obj, log=True: self.events.append(obj)
        self.bridge = bridge.Bridge(None, None, 0)
        self.client = ControlClient(self.bridge)
        self.bridge.client = self.client
        self.resumes = []

        async def apply_targets(resume=False):
            self.resumes.append(resume)
        self.bridge.apply_targets = apply_targets

    async def asyncTearDown(self):
        if self.bridge.start_task:
            self.bridge.start_task.cancel()
        self.bridge.cancel_ease_task(hard=True)
        await settle()   # the targets file lands before the directory goes

    def reading(self, kmh):
        speed = round(kmh * 100).to_bytes(2, "little")
        self.bridge.on_treadmill_data(None, bytearray(b"\x00\x00" + speed))

    def phases(self):
        return [e["phase"] for e in self.events if e["t"] == "phase"]

    async def settle(self):
        for _ in range(5):
            await asyncio.sleep(0)
        await settle()



class RestartWhileSlowingTests(ControlTestCase):
    """The treadmill reports zero speed as soon as it starts slowing down and
    drops a start sent before it reports the halt 7-8 s later. A start in
    that window waits for the halt and goes out the moment it comes."""

    async def coasting(self):
        self.reading(2.5)
        self.reading(0.0)
        self.assertTrue(self.bridge.belt_slowing())

    async def test_start_while_coasting_goes_out_on_the_halt(self):
        await self.coasting()
        await self.bridge.handle_line("start 3.0 2")
        await self.settle()
        self.assertNotIn(bridge.OP_START, self.client.opcodes())
        self.assertEqual(self.phases()[-1], "waiting")
        self.assertEqual((self.bridge.target_speed, self.bridge.target_incline), (3.0, 2.0))

        self.bridge.on_machine_status(None, bytearray(b"\x02\x02"))
        await self.settle()
        self.assertIn(bridge.OP_START, self.client.opcodes())
        self.assertEqual(self.resumes, [True])   # the fast resume rhythm
        self.assertNotIn("paused", self.phases())

    async def test_pause_at_the_floor_then_start_at_once(self):
        self.reading(1.0)   # nothing to ease: the treadmill's own pause
        await self.bridge.handle_line("pause")
        self.assertIn(bridge.OP_STOP, self.client.opcodes())
        self.reading(0.0)
        await self.bridge.handle_line("start")
        await self.settle()
        self.assertEqual(self.client.opcodes().count(bridge.OP_START), 0)
        self.bridge.on_machine_status(None, bytearray(b"\x02\x02"))
        await self.settle()
        self.assertEqual(self.client.opcodes().count(bridge.OP_START), 1)

    async def test_second_start_while_waiting_sends_one_start(self):
        await self.coasting()
        await self.bridge.handle_line("start 2.5 0")
        await self.bridge.handle_line("start 2.8 0")
        self.bridge.on_machine_status(None, bytearray(b"\x02\x02"))
        await self.settle()
        self.assertEqual(self.client.opcodes().count(bridge.OP_START), 1)
        self.assertEqual(self.bridge.target_speed, 2.8)

    async def test_start_goes_out_when_no_halt_is_reported(self):
        self.addCleanup(setattr, bridge, "SLOWDOWN_SECONDS", bridge.SLOWDOWN_SECONDS)
        bridge.SLOWDOWN_SECONDS = 0.05
        await self.coasting()
        await self.bridge.handle_line("start")
        await asyncio.sleep(0.1)
        await self.settle()
        self.assertIn(bridge.OP_START, self.client.opcodes())

    async def test_safety_key_cancels_the_waiting_start(self):
        await self.coasting()
        await self.bridge.handle_line("start")
        self.bridge.on_machine_status(None, bytearray(b"\x03"))
        await self.settle()
        self.assertNotIn(bridge.OP_START, self.client.opcodes())
        self.assertEqual(self.phases()[-1], "stopped")

    async def test_stop_cancels_the_waiting_start(self):
        await self.coasting()
        await self.bridge.handle_line("start")
        await self.bridge.handle_line("stop")
        self.bridge.on_machine_status(None, bytearray(b"\x02\x01"))
        await self.settle()
        self.assertNotIn(bridge.OP_START, self.client.opcodes())

    async def test_start_on_a_halted_belt_goes_out_at_once(self):
        self.reading(0.0)
        await self.bridge.handle_line("start")
        self.assertIn(bridge.OP_START, self.client.opcodes())
        self.assertNotIn("waiting", self.phases())

    async def test_belt_moving_again_ends_the_slowdown(self):
        await self.coasting()
        self.reading(1.0)
        self.assertFalse(self.bridge.belt_slowing())


class CountdownTests(unittest.TestCase):
    """The treadmill's countdown from a start to a moving belt, measured."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        patcher = mock.patch.object(bridge, "SPINUP_PATH", Path(self.tmp.name) / "spinup.json")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.events = []
        emit = mock.patch.object(bridge, "emit", self.events.append)
        emit.start()
        self.addCleanup(emit.stop)
        writes = mock.patch.object(bridge, "LATEST")
        self.latest = writes.start()
        self.addCleanup(writes.stop)

    def test_expects_the_default_before_any_start(self):
        spin = bridge.SpinUp()
        spin.begin()
        self.assertEqual(self.events, [{"t": "spinup", "expect_ms": bridge.SPINUP_DEFAULT_MS}])

    def test_expects_the_median_of_recent_starts(self):
        bridge.SPINUP_PATH.write_text(json.dumps({"recent": [3400, 3900, 3500]}))
        spin = bridge.SpinUp()
        spin.begin()
        self.assertEqual(self.events[-1]["expect_ms"], 3500)

    def test_a_moved_belt_is_measured_once(self):
        spin = bridge.SpinUp()
        with mock.patch.object(bridge.time, "monotonic", side_effect=[100.0, 103.25]):
            spin.begin()
            spin.moved()
            spin.moved()                # the reading after the status
        self.assertEqual(self.events[1:], [{"t": "spinup", "moved_ms": 3250}])
        self.assertEqual(spin.recent, [3250])
        self.latest.put.assert_called_once_with(bridge.SPINUP_PATH, '{"recent": [3250]}')

    def test_a_held_up_start_is_not_learned(self):
        spin = bridge.SpinUp()
        with mock.patch.object(bridge.time, "monotonic", side_effect=[100.0, 112.0]):
            spin.begin()
            spin.moved()
        self.assertEqual(spin.recent, [])

    def test_a_cancelled_start_measures_nothing(self):
        spin = bridge.SpinUp()
        spin.begin()
        spin.cancel()
        spin.moved()
        self.assertEqual([e for e in self.events if "moved_ms" in e], [])
        self.assertEqual(self.events[-1], {"t": "spinup", "cancelled": True})


class SpinUpTests(ControlTestCase):
    """The set speed goes out on the first reading of a moving belt."""

    async def asyncSetUp(self):
        self.bridge.target_speed, self.bridge.target_incline = 2.5, 0.0
        self.bridge.has_control = True

    async def run_targets(self):
        task = asyncio.create_task(bridge.Bridge.apply_targets(self.bridge))
        self.addCleanup(task.cancel)
        return task

    def speed_writes(self):
        return [w for w in self.client.writes if w[0] == bridge.OP_SET_SPEED]

    async def test_target_goes_out_as_soon_as_the_belt_moves(self):
        self.reading(0.0)
        task = await self.run_targets()
        await asyncio.sleep(0.5)                 # the countdown
        self.assertEqual(self.speed_writes(), [])
        self.reading(1.0)
        await asyncio.sleep(0.25)
        self.assertEqual(self.speed_writes(), [bytes([bridge.OP_SET_SPEED, 0xfa, 0x00])])
        self.reading(2.5)
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.phases()[-1], "running")

    async def test_a_belt_that_never_moves_fails(self):
        self.addCleanup(setattr, bridge, "SPINUP_SECONDS", bridge.SPINUP_SECONDS)
        bridge.SPINUP_SECONDS = 0.3
        self.reading(0.0)
        task = await self.run_targets()
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.phases()[-1], "failed")
        self.assertEqual(self.speed_writes(), [])


class EaseTests(ControlTestCase):
    """The bridge slows the belt down itself, so a start, or a step, while it
    does brings the set speed straight back."""

    def fast_ramp(self):
        for name, value in [("EASE_SECONDS", 0.2), ("EASE_HOLD", 0.0)]:
            self.addCleanup(setattr, bridge, name, getattr(bridge, name))
            setattr(bridge, name, value)

    def speeds_sent(self):
        return [int.from_bytes(w[1:3], "little") / 100
                for w in self.client.writes if w[0] == bridge.OP_SET_SPEED]

    def belt_states(self):
        return [e["state"] for e in self.events if e["t"] == "belt"]

    async def asyncSetUp(self):
        self.bridge.target_speed, self.bridge.target_incline = 2.5, 0.0

    async def test_pause_eases_down_then_pauses(self):
        self.fast_ramp()
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        self.assertEqual(self.belt_states()[-1], "easing")
        await asyncio.sleep(0.4)
        speeds = self.speeds_sent()
        self.assertEqual(speeds, sorted(speeds, reverse=True))
        self.assertEqual(speeds, [round(2.4 - 0.1 * i, 1) for i in range(15)])  # by 0.1
        self.assertEqual(speeds[-1], bridge.EASE_FLOOR)
        self.assertEqual(self.client.writes[-1], bytes([bridge.OP_STOP, 0x02]))

    async def test_a_second_pause_does_not_cut_the_ramp_short(self):
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        await self.bridge.handle_line("pause")
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())
        self.assertEqual(self.bridge.easing, "pause")

    async def test_start_while_easing_goes_straight_back(self):
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        await asyncio.sleep(0.6)                      # a step or two down
        await self.bridge.handle_line("start")
        await self.settle()
        self.assertEqual(self.speeds_sent()[-1], 2.5)
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())
        self.assertNotIn(bridge.OP_START, self.client.opcodes())
        self.assertIsNone(self.bridge.easing)
        self.assertEqual(self.belt_states()[-1], "running")

    async def test_nobody_walking_eases_down_and_a_step_brings_it_back(self):
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - bridge.EASE_AFTER_SILENCE - 1
        self.bridge.watch_walker({})
        self.assertEqual(self.bridge.easing, "auto")
        await asyncio.sleep(1.5)                      # part of the 4 s ramp
        self.assertLess(self.speeds_sent()[-1], 2.5)

        self.reading(1.8)
        self.bridge.watch_walker({"steps": 1})
        await self.settle()
        self.assertIsNone(self.bridge.easing)
        self.assertEqual(self.speeds_sent()[-1], 2.5)
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())

    async def test_nobody_walking_pauses_like_the_switch(self):
        self.fast_ramp()
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - bridge.EASE_AFTER_SILENCE - 1
        self.bridge.watch_walker({})
        await asyncio.sleep(0.5)
        self.assertEqual(self.speeds_sent()[-1], bridge.EASE_FLOOR)
        self.assertEqual(self.client.writes[-1], bytes([bridge.OP_STOP, 0x02]))
        self.assertEqual(self.phases()[-1], "stopped")

    async def test_nobody_walking_waits_at_the_floor_before_the_pause(self):
        self.fast_ramp()
        bridge.EASE_HOLD = 0.6
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - bridge.EASE_AFTER_SILENCE - 1
        self.bridge.watch_walker({})
        await asyncio.sleep(0.4)
        self.assertEqual(self.speeds_sent()[-1], bridge.EASE_FLOOR)
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())
        self.assertEqual(self.bridge.easing, "auto")
        await asyncio.sleep(0.8)
        self.assertEqual(self.client.writes[-1], bytes([bridge.OP_STOP, 0x02]))

    async def test_a_step_at_the_floor_brings_the_set_speed_back(self):
        self.fast_ramp()
        bridge.EASE_HOLD = 5.0
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - bridge.EASE_AFTER_SILENCE - 1
        self.bridge.watch_walker({})
        await asyncio.sleep(0.4)
        self.assertEqual(self.speeds_sent()[-1], bridge.EASE_FLOOR)

        self.reading(1.0)
        self.bridge.watch_walker({"steps": 1})
        await self.settle()
        self.assertIsNone(self.bridge.easing)
        self.assertEqual(self.speeds_sent()[-1], 2.5)
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())

    async def test_a_pause_of_your_own_does_not_wait_at_the_floor(self):
        self.fast_ramp()
        bridge.EASE_HOLD = 5.0
        self.reading(2.5)
        self.bridge.has_control = True
        self.bridge.begin_ease("pause")
        await asyncio.sleep(0.5)
        self.assertEqual(self.client.writes[-1], bytes([bridge.OP_STOP, 0x02]))

    async def test_a_short_break_keeps_the_set_speed(self):
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - 20
        self.bridge.watch_walker({})
        self.assertIsNone(self.bridge.easing)

    async def test_ease_after_a_reconnect_takes_control_first(self):
        self.fast_ramp()
        self.reading(2.5)
        self.bridge.has_control = False
        self.bridge.begin_ease("pause")
        await asyncio.sleep(0.4)
        self.assertEqual(self.client.opcodes()[0], bridge.OP_REQUEST_CONTROL)
        self.assertIn(bridge.OP_SET_SPEED, self.client.opcodes())

    async def test_a_belt_nobody_stepped_on_is_left_alone(self):
        self.reading(2.5)
        self.bridge.session_last_move = time.monotonic() - 60
        self.bridge.watch_walker({})
        self.assertIsNone(self.bridge.easing)

    async def test_the_treadmills_own_stop_takes_over(self):
        self.fast_ramp()
        self.reading(2.5)
        self.bridge.watch_walker({"steps": 1})
        self.bridge.session_last_move = time.monotonic() - 10
        self.bridge.watch_walker({})
        self.reading(0.0)
        self.assertIsNone(self.bridge.easing)
        self.assertTrue(self.bridge.belt_slowing())
        await self.bridge.handle_line("start")
        self.assertEqual(self.phases()[-1], "waiting")

    async def test_a_lost_reply_does_not_make_the_next_step_bigger(self):
        self.fast_ramp()
        answer = self.client.write_gatt_char
        lost = []

        async def flaky(uuid, data, response=True):
            if data[0] == bridge.OP_SET_SPEED and not lost:
                lost.append(data)
                self.client.writes.append(bytes(data))
                return  # no reply
            await answer(uuid, data, response)
        self.client.write_gatt_char = flaky
        self.addCleanup(setattr, bridge, "EASE_SECONDS", 0.2)
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        await asyncio.sleep(1.6)
        speeds = self.speeds_sent()
        # The lost step goes out once more, then the ramp carries on by 0.1.
        self.assertEqual([round(a - b, 1) for a, b in zip(speeds, speeds[1:])],
                         [0.0] + [0.1] * (len(speeds) - 2))

    async def test_a_late_ramp_moves_back_instead_of_catching_up(self):
        for name, value in [("EASE_SECONDS", 1.5), ("REPLY_TIMEOUT", 0.3)]:
            self.addCleanup(setattr, bridge, name, getattr(bridge, name))
            setattr(bridge, name, value)
        answer = self.client.write_gatt_char
        sent = []

        async def lose_third(uuid, data, response=True):
            if data[0] == bridge.OP_SET_SPEED:
                sent.append((time.monotonic(), int.from_bytes(data[1:3], "little")))
                if len(sent) == 3:
                    self.client.writes.append(bytes(data))
                    return  # no reply: 0.3 s lost, then a resend
            await answer(uuid, data, response)
        self.client.write_gatt_char = lose_third
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        await asyncio.sleep(2.5)
        steps = [t for i, (t, v) in enumerate(sent) if i == 0 or v != sent[i - 1][1]]
        gaps = [b - a for a, b in zip(steps, steps[1:])]
        self.assertEqual(len(steps), 15)
        self.assertGreater(min(gaps), 0.03)   # no burst after the lost one

    async def test_a_lost_set_speed_on_resume_is_sent_again(self):
        answer = self.client.write_gatt_char
        dropped = []

        async def drop_first_resume(uuid, data, response=True):
            if bytes(data) == bytes([bridge.OP_SET_SPEED, 0xfa, 0x00]) and not dropped:
                dropped.append(data)
                self.client.writes.append(bytes(data))
                return  # no reply
            await answer(uuid, data, response)
        self.client.write_gatt_char = drop_first_resume
        self.reading(2.5)
        await self.bridge.handle_line("pause")
        await self.bridge.handle_line("start")
        self.assertEqual(self.speeds_sent()[-2:], [2.5, 2.5])
        self.assertFalse([e for e in self.events if e["t"] == "error"])

    async def test_a_step_on_its_way_finishes_before_the_resume(self):
        self.fast_ramp()
        self.reading(2.5)
        answer = self.client.write_gatt_char
        order = []

        async def slow(uuid, data, response=True):
            order.append(("start", bytes(data)))
            await asyncio.sleep(0.05)
            await answer(uuid, data, response)
            order.append(("end", bytes(data)))
        self.client.write_gatt_char = slow
        await self.bridge.handle_line("pause")
        await asyncio.sleep(0.06)           # a ramp step is on its way
        await self.bridge.handle_line("start")
        await asyncio.sleep(0.3)
        starts = [d for kind, d in order if kind == "start"]
        ends = [d for kind, d in order if kind == "end"]
        self.assertEqual(starts, ends)       # nothing was cut off mid-write
        self.assertEqual(self.speeds_sent()[-1], 2.5)
        self.assertNotIn(bridge.OP_STOP, self.client.opcodes())

    async def test_a_dropped_pause_at_the_floor_goes_out_again(self):
        # 2026-12-18 14:40:51: the pause after the ramp got no reply and the
        # belt crawled on at the floor.
        self.fast_ramp()
        self.addCleanup(setattr, bridge, "HALT_TIMEOUT", bridge.HALT_TIMEOUT)
        bridge.HALT_TIMEOUT = 0.05
        answer = self.client.write_gatt_char
        dropped = []

        async def drops_first_halt(uuid, data, response=True):
            if data[0] == bridge.OP_STOP and not dropped:
                dropped.append(bytes(data))
                self.client.writes.append(bytes(data))
                return
            await answer(uuid, data, response)
        self.client.write_gatt_char = drops_first_halt
        self.reading(2.5)
        self.bridge.has_control = True
        self.bridge.begin_ease("pause")
        await asyncio.sleep(0.6)
        self.assertEqual(self.client.opcodes().count(bridge.OP_STOP), 2)
        self.assertEqual(self.phases()[-1], "stopped")

    async def test_a_pause_never_taken_says_so(self):
        self.fast_ramp()
        self.addCleanup(setattr, bridge, "HALT_TIMEOUT", bridge.HALT_TIMEOUT)
        bridge.HALT_TIMEOUT = 0.02
        answer = self.client.write_gatt_char

        async def ignores_halts(uuid, data, response=True):
            if data[0] == bridge.OP_STOP:
                self.client.writes.append(bytes(data))
                return
            await answer(uuid, data, response)
        self.client.write_gatt_char = ignores_halts
        self.reading(2.5)
        self.bridge.has_control = True
        self.bridge.begin_ease("pause")
        await asyncio.sleep(0.6)
        self.assertEqual(self.client.opcodes().count(bridge.OP_STOP), bridge.HALT_RETRIES + 1)
        self.assertEqual(self.phases()[-1], "error")

    async def test_ramp_steps_without_reply_stay_out_of_the_panel(self):
        self.fast_ramp()

        async def silent(uuid, data, response=True):
            self.client.writes.append(bytes(data))
        self.client.write_gatt_char = silent
        self.reading(2.5)
        self.bridge.has_control = True
        self.bridge.begin_ease("auto")
        await asyncio.sleep(0.1)
        self.bridge.cancel_ease_task(hard=True)
        self.assertFalse([e for e in self.events if e["t"] == "error"])


class LogCapTests(StateDirTestCase):
    def setUp(self):
        super().setUp()
        self.addCleanup(setattr, bridge, "LOG_MAX_BYTES", bridge.LOG_MAX_BYTES)
        bridge.LOG_MAX_BYTES = 100
        self.log = self.dir / "bridge.log"
        self.old = self.dir / "bridge.log.1"

    def test_rotates_at_the_cap_and_keeps_one_old_file(self):
        line = "x" * 39 + "\n"
        bridge.append_log(line)
        bridge.append_log(line)
        self.assertEqual(self.log.stat().st_size, 80)
        self.assertFalse(self.old.exists())
        bridge.append_log("second\n")  # 80 + 7 still fits
        bridge.append_log(line)        # 87 + 40 does not
        self.assertEqual(self.old.read_text(), line * 2 + "second\n")
        self.assertEqual(self.log.read_text(), line)
        bridge.append_log(line)
        bridge.append_log("third\n" * 4)
        # The second rotation replaces bridge.log.1 instead of piling up files.
        self.assertEqual(self.old.read_text(), line * 2)
        self.assertEqual(self.log.read_text(), "third\n" * 4)
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()),
                         ["bridge.log", "bridge.log.1"])

    def test_counts_what_an_earlier_bridge_left(self):
        self.log.write_text("o" * 5000)
        bridge.append_log("new\n")
        self.assertEqual(self.old.read_text(), "o" * 5000)
        self.assertEqual(self.log.read_text(), "new\n")

    def test_one_oversized_line_does_not_rotate_an_empty_log(self):
        bridge.append_log("y" * 500 + "\n")
        self.assertFalse(self.old.exists())
        self.assertEqual(self.log.stat().st_size, 501)

    def test_does_not_stat_on_every_line(self):
        bridge.append_log("first\n")
        old_lstat = bridge.os.lstat
        self.addCleanup(setattr, bridge.os, "lstat", old_lstat)
        def no_stat(*args, **kwargs):
            raise AssertionError("stat on a later line")
        bridge.os.lstat = no_stat
        bridge.append_log("later\n")
        self.assertEqual(self.log.read_text(), "first\nlater\n")

    def test_recovers_when_the_log_is_removed_under_it(self):
        bridge.append_log("z" * 90 + "\n")
        self.log.unlink()
        with self.assertRaises(OSError):
            bridge.append_log("z" * 90 + "\n")  # nothing to rotate any more
        bridge.append_log("after\n")
        self.assertEqual(self.log.read_text(), "after\n")

    def test_emit_survives_a_failing_log(self):
        def full_disk(text):
            raise OSError("no space left on device")
        self.addCleanup(setattr, bridge, "append_log", bridge.append_log)
        bridge.append_log = full_disk
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            real_emit({"t": "data", "steps": 1})
        self.assertEqual(json.loads(out.getvalue()), {"t": "data", "steps": 1})

    def test_emit_goes_through_the_cap(self):
        with contextlib.redirect_stdout(io.StringIO()):
            for n in range(10):
                real_emit({"t": "data", "steps": n})
        bridge.disk_idle()
        self.assertLessEqual(self.log.stat().st_size, 100)
        self.assertLessEqual(self.old.stat().st_size, 100)
        self.assertIn('"steps":9', self.log.read_text())


class StaleTempTests(StateDirTestCase):
    def make(self, name, age_s=2 * 3600, text="{}"):
        path = self.dir / name
        path.write_text(text)
        then = time.time() - age_s
        os.utime(path, (then, then), follow_symlinks=False)
        return path

    def test_removes_only_old_write_state_leftovers(self):
        stale = [self.make("targets.json.abcd1234.tmp"),
                 self.make("sessions.jsonl.k_2xq9zp.tmp"),
                 self.make("session-open.json.0a1b2c3d.tmp"),
                 self.make("2026-09-08.json.qwertyui.tmp")]
        keep = [self.make("targets.json"),
                self.make("targets.json.fresh123.tmp", age_s=60),
                self.make("2026-09-08.json"),
                self.make("sessions.jsonl"),
                self.make("sessions.jsonl.bak"),
                self.make("sessions.jsonl.bak-recovery"),
                self.make("heart-2026-09-08.jsonl"),
                self.make("recovery-2026-09-08-1242.json"),
                self.make("service-args.json"),
                self.make("bridge.lock"),
                self.make("bridge.log"),
                # Not names write_state() makes: an unknown target, no random
                # part, a date that is not one.
                self.make("notes.txt.abcd1234.tmp"),
                self.make("targets.json.tmp"),
                self.make(".tmp"),
                self.make("2026-13-40.json.abcd1234.tmp"),
                self.make("heart-2026-09-08.jsonl.abcd1234.tmp")]
        backups = self.dir / "backups"
        backups.mkdir()
        nested = backups / "targets.json.abcd1234.tmp"
        nested.write_text("{}")
        os.utime(nested, (0, 0))
        self.assertEqual(bridge.remove_stale_temp_files(), len(stale))
        for path in stale:
            self.assertFalse(path.exists(), path.name)
        for path in keep + [nested]:
            self.assertTrue(path.exists(), path.name)

    def test_leaves_symlinks_and_directories_alone(self):
        outside = tempfile.NamedTemporaryFile(delete=False)
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        os.utime(outside.name, (0, 0))
        link = self.dir / "targets.json.linklink.tmp"
        link.symlink_to(outside.name)
        folder = self.dir / "targets.json.dirdirdi.tmp"
        folder.mkdir()
        os.utime(folder, (0, 0))
        self.assertEqual(bridge.remove_stale_temp_files(), 0)
        self.assertTrue(link.is_symlink())
        self.assertTrue(Path(outside.name).exists())
        self.assertTrue(folder.is_dir())

    def test_leaves_files_of_another_owner_alone(self):
        path = self.make("targets.json.abcd1234.tmp")
        old_getuid = bridge.os.getuid
        self.addCleanup(setattr, bridge.os, "getuid", old_getuid)
        bridge.os.getuid = lambda: old_getuid() + 1
        self.assertEqual(bridge.remove_stale_temp_files(), 0)
        self.assertTrue(path.exists())

    def test_missing_state_dir_is_not_an_error(self):
        bridge.STATE_DIR = self.dir / "absent"
        self.assertEqual(bridge.remove_stale_temp_files(), 0)

    def test_a_killed_write_is_cleaned_up_on_the_next_start(self):
        # What a bridge killed inside write_state() leaves: the temp file made
        # by mkstemp, never renamed.
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix="targets.json.", suffix=".tmp")
        os.close(fd)
        os.utime(tmp, (0, 0))
        self.assertTrue(bridge.is_state_temp_name(os.path.basename(tmp)))
        self.assertEqual(bridge.remove_stale_temp_files(), 1)
        self.assertEqual(list(self.dir.iterdir()), [])


class FakeClient:
    """BleakClient stand-in. When BlueZ aborts a connection attempt
    ("le-connection-abort-by-local"), bleak retries it and calls
    disconnected_callback once per aborted attempt — before it hands over the
    connection. `retries` such attempts precede each connect."""
    retries = 0
    last = None

    def __init__(self, device, timeout=None, disconnected_callback=None):
        self.callback = disconnected_callback
        self.is_connected = False
        self.notified = []
        FakeClient.last = self

    async def connect(self):
        for _ in range(FakeClient.retries):
            self.callback(self)
        self.is_connected = True

    async def disconnect(self):
        self.is_connected = False
        if FakeClient.disconnect_error:
            raise FakeClient.disconnect_error

    async def __aenter__(self):
        await self.connect()
        return self

    async def __aexit__(self, *exc):
        await self.disconnect()

    async def start_notify(self, uuid, handler):
        self.notified.append(uuid)

    async def read_gatt_char(self, uuid):
        return bytearray([90])

    def drop(self):
        """The established link goes down."""
        self.is_connected = False
        self.callback(self)


class Device:
    address = "54:50:00:0D:E6:5A"
    name = "URTM024"
    local_name = "URTM024"


class LinkTests(StateDirTestCase, unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        super().setUp()
        self.events = []
        self.addCleanup(setattr, bridge, "emit", bridge.emit)
        bridge.emit = lambda obj, log=True: self.events.append(obj)
        self.addCleanup(setattr, bridge, "BleakClient", bridge.BleakClient)
        bridge.BleakClient = FakeClient
        FakeClient.retries = 2
        FakeClient.disconnect_error = None
        self.bridge = bridge.Bridge(None, None, 0)

        async def find_device(patience=60.0):
            return Device()
        self.bridge.find_device = find_device

    async def test_retried_connect_does_not_end_the_session(self):
        task = asyncio.create_task(self.bridge.session())
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        self.assertIn(bridge.TREADMILL_DATA, FakeClient.last.notified)
        FakeClient.last.drop()
        self.assertTrue(await asyncio.wait_for(task, 1))
        self.assertEqual(self.events[-1], {"t": "status", "state": "disconnected"})

    async def test_retried_connect_does_not_end_the_strap_session(self):
        task = asyncio.create_task(self.bridge.heart_session(Device(), Device()))
        await asyncio.sleep(0.05)
        self.assertFalse(task.done())
        self.assertEqual(self.bridge.heart_status["state"], "connected")
        FakeClient.last.drop()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.bridge.heart_status["state"], "idle")

    async def test_failed_disconnect_of_a_dropped_link_is_not_an_error(self):
        FakeClient.disconnect_error = EOFError()
        task = asyncio.create_task(self.bridge.session())
        await asyncio.sleep(0.05)
        FakeClient.last.drop()
        self.assertTrue(await asyncio.wait_for(task, 1))
        self.assertEqual(self.errors(), [])
        self.assertIn({"t": "status", "state": "disconnected"}, self.events)
        self.assertIn({"t": "lifecycle", "event": "unclean-disconnect", "error": "EOFError()"},
                      self.events)

    async def test_failed_disconnect_of_a_dropped_strap_is_not_an_error(self):
        FakeClient.disconnect_error = EOFError()
        task = asyncio.create_task(self.bridge.heart_session(Device(), Device()))
        await asyncio.sleep(0.05)
        FakeClient.last.drop()
        await asyncio.wait_for(task, 1)
        self.assertEqual(self.bridge.heart_status["state"], "idle")

    def errors(self):
        return [e["msg"] for e in self.events if e["t"] == "error"]


FAKE_BRIDGE = '''import json, os, sys
def say(**event):
    print(json.dumps(event), flush=True)
say(t="lifecycle", event="started", pid=os.getpid())
say(t="history", days={"2026-10-07": {"steps": 5000, "distance_m": 3500, "kcal": 200, "elapsed_s": 3600}})
say(t="targets", target_speed=None, target_incline=None)
say(t="status", state="connected", device="URTM024", address="54:50:00:0D:E6:5A")
say(t="data", day="2026-10-08", day_steps=10042, day_distance_m=7000, day_kcal=300,
    day_elapsed_s=5000, pid=os.getpid())
for line in sys.stdin:
    command = line.split()
    # Also on disk: what a bridge received just before it was replaced never
    # reaches the host as an echo.
    with open(os.path.join(os.path.dirname(__file__), "commands.log"), "a") as log:
        log.write(line)
    say(t="echo", command=line.strip(), pid=os.getpid())
    if command[0] == "heart-series":
        say(t="hr_series", reset=True, notes=[{"at": 100, "kind": "jump", "text": "x", "bpm": 130}])
        say(t="hr_series", points=[[100, 120, 2.5, 3, 1], [101, 121, 2.5, 3, 1]])
    elif command[0] == "speed":
        say(t="targets", target_speed=float(command[1]), target_incline=3.0)
    elif command[0] == "walk":         # test only: a reading from a moving belt
        say(t="data", speed=2.5, incline=3.0, elapsed_s=60, day="2026-10-08", day_steps=10100,
            day_distance_m=7040, day_kcal=303, day_elapsed_s=5060, pid=os.getpid())
    elif command[0] == "beat":         # test only: a heart rate point at a given time
        say(t="hr_point", point=[int(command[1]), 125, 2.5, 3, 1])
    elif command[0] == "rest":         # test only: the belt stands again
        say(t="data", speed=0.0, incline=3.0, elapsed_s=60, day="2026-10-08", day_steps=10100,
            day_distance_m=7040, day_kcal=303, day_elapsed_s=5060, pid=os.getpid())
'''

BUS_CONFIG = '''<!DOCTYPE busconfig PUBLIC "-//freedesktop//DTD D-Bus Bus Configuration 1.0//EN"
 "http://www.freedesktop.org/standards/dbus/1.0/busconfig.dtd">
<busconfig>
  <type>session</type>
  <listen>unix:dir={dir}</listen>
  <auth>EXTERNAL</auth>
  <policy context="default">
    <allow send_destination="*" eavesdrop="true"/>
    <allow eavesdrop="true"/>
    <allow own="*"/>
  </policy>
</busconfig>
'''


async def until(predicate, timeout=3.0):
    """Waits for predicate() — sync or async — to hold."""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if asyncio.iscoroutine(value):
            value = await value
        if value:
            return value
        if time.monotonic() > deadline:
            raise AssertionError("condition not met in time")
        await asyncio.sleep(0.02)


class DBusTests(unittest.IsolatedAsyncioTestCase):
    """The D-Bus face against a private bus and a fake bridge."""

    async def asyncSetUp(self):
        from dbus_fast.aio import MessageBus
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        folder = Path(self.temp.name)
        config = folder / "bus.conf"
        config.write_text(BUS_CONFIG.format(dir=folder))
        self.daemon = await asyncio.create_subprocess_exec(
            "dbus-daemon", "--config-file", str(config), "--nofork", "--print-address=1",
            stdout=asyncio.subprocess.PIPE)
        self.address = (await asyncio.wait_for(self.daemon.stdout.readline(), 5)).decode().strip()

        self.dbus = service.load_dbus()
        service.STATE = folder
        service.BRIDGE = folder / "fake-bridge.py"
        service.BRIDGE.write_text(FAKE_BRIDGE)
        self.host = service.Host()
        self.events = []
        self.host.listeners.append(self.events.append)
        self.bus = await self.dbus.serve(self.host, self.address)
        await self.host.configure([])

        self.client = await MessageBus(bus_address=self.address).connect()
        node = await self.client.introspect(self.dbus.BUS_NAME, self.dbus.OBJECT_PATH)
        proxy = self.client.get_proxy_object(self.dbus.BUS_NAME, self.dbus.OBJECT_PATH, node)
        self.iface = proxy.get_interface(self.dbus.INTERFACE)
        self.props = proxy.get_interface("org.freedesktop.DBus.Properties")
        await until(lambda: self.iface.get_day_steps())

    async def asyncTearDown(self):
        self.host.stopping = True
        await self.host.stop_bridge()
        if self.host.supervisor:
            self.host.supervisor.cancel()
            await asyncio.gather(self.host.supervisor, return_exceptions=True)
        self.client.disconnect()
        if self.bus.connected:
            self.bus.disconnect()
        self.daemon.terminate()
        await self.daemon.wait()

    def echoed(self):
        return [e["command"] for e in self.events if e["t"] == "echo"]

    async def test_properties_follow_the_bridge(self):
        self.assertEqual(await self.iface.get_day_steps(), 10042)
        self.assertEqual(await self.iface.get_day_distance_m(), 7000)
        self.assertEqual(await self.iface.get_day(), "2026-10-08")
        self.assertEqual(await self.iface.get_link_state(), "connected")
        self.assertEqual(await self.iface.get_device(), "URTM024")
        self.assertEqual(json.loads(await self.iface.get_history())["2026-10-07"]["steps"], 5000)
        # The bridge knows no targets yet: NaN, not a made-up number.
        self.assertTrue(math.isnan(await self.iface.get_target_speed()))
        self.assertEqual(await self.iface.get_heart_battery(), -1)

    async def test_changes_are_announced_once(self):
        changes = []
        self.props.on_properties_changed(lambda iface, changed, gone: changes.append(
            {k: v.value for k, v in changed.items()}))
        await self.host.send(b"walk")
        await until(lambda: any("DaySteps" in c for c in changes))
        merged = {k: v for c in changes for k, v in c.items()}
        self.assertEqual(merged["DaySteps"], 10100)
        self.assertEqual(merged["Speed"], 2.5)
        self.assertEqual(merged["SessionElapsedS"], 60)
        self.assertNotIn("Day", merged)               # unchanged values stay quiet

    async def test_commands_reach_the_bridge(self):
        await self.iface.call_start()
        await self.iface.call_stop()
        await self.iface.call_pause()
        await self.iface.call_set_speed(2.5)
        await self.iface.call_set_incline(3.0)
        await until(lambda: "incline 3" in self.echoed())
        self.assertEqual([c for c in self.echoed() if c != "heart-series"],
                         ["start", "stop", "pause", "speed 2.5", "incline 3"])
        self.assertEqual(await until(lambda: self.iface.get_target_speed()), 2.5)

    async def test_bad_arguments_are_refused(self):
        from dbus_fast import DBusError
        for call in (self.iface.call_set_speed(math.nan), self.iface.call_set_speed(-1.0),
                     self.iface.call_set_incline(math.inf),
                     self.iface.call_configure(["--no-such-option"])):
            with self.assertRaises(DBusError) as caught:
                await call
            self.assertEqual(caught.exception.type, "org.freedesktop.DBus.Error.InvalidArgs")
        self.assertEqual(self.host.args, [])
        self.assertEqual([c for c in self.echoed() if c != "heart-series"], [])

    async def test_commands_without_a_bridge_are_refused(self):
        from dbus_fast import DBusError
        self.host.supervisor.cancel()
        await self.host.stop_bridge()
        with self.assertRaises(DBusError) as caught:
            await self.iface.call_start()
        self.assertEqual(caught.exception.type, self.dbus.NOT_RUNNING)

    async def test_heart_chart(self):
        # A started bridge is asked for the day's chart without anyone calling.
        await until(lambda: "heart-series" in self.echoed())
        series = json.loads(await until(self.chart_with_points))
        self.assertEqual([p[0] for p in series["points"]], [100, 101])
        self.assertEqual(series["notes"][0]["kind"], "jump")
        points = []
        self.iface.on_heart_point(lambda point: points.append(json.loads(point)))
        await self.host.send(b"beat 101")       # already in the series: no repeat
        await self.host.send(b"beat 102")
        await until(lambda: points)
        await asyncio.sleep(0.1)
        self.assertEqual([p[0] for p in points], [102])
        series = json.loads(await self.iface.call_get_heart_series())
        self.assertEqual([p[0] for p in series["points"]], [100, 101, 102])

    async def chart_with_points(self):
        chart = await self.iface.call_get_heart_series()
        return chart if json.loads(chart)["points"] else None

    def bridge_pid(self):
        return self.host.cache.get("data", {}).get("pid")

    async def test_reconnect_restarts_the_bridge_quietly(self):
        pid = self.bridge_pid()
        await self.iface.call_reconnect()
        await until(lambda: self.bridge_pid() not in (None, pid))
        self.assertEqual(await self.iface.get_last_error(), "")
        # Neither starts nor stops the belt: no command but the chart request.
        await asyncio.sleep(0.1)
        received = (Path(self.temp.name) / "commands.log").read_text().split()
        self.assertEqual([c for c in received if c != "heart-series"], [])

    async def test_configure_restarts_only_on_a_change(self):
        pid = self.bridge_pid()
        await self.iface.call_configure(["--address", "54:50:00:0D:E6:5A"])
        self.assertEqual(self.host.args, ["--address", "54:50:00:0D:E6:5A"])
        new_pid = await until(lambda: self.bridge_pid() not in (None, pid) and self.bridge_pid())
        await self.iface.call_configure(["--address", "54:50:00:0D:E6:5A"])
        await asyncio.sleep(0.2)
        self.assertEqual(self.bridge_pid(), new_pid)

    async def test_second_owner_is_refused(self):
        with self.assertRaises(RuntimeError):
            await self.dbus.serve(service.Host(), self.address)

    async def test_host_runs_on_the_bus_until_terminated(self):
        """Host.run(dbus=True) as systemd runs it: takes the name, starts a
        bridge with default settings, and gives the name back on SIGTERM."""
        folder = Path(self.temp.name) / "run"
        folder.mkdir()
        runner = folder / "host-runner.py"
        runner.write_text("\n".join([
            "import asyncio, importlib.util",
            "from pathlib import Path",
            f"spec = importlib.util.spec_from_file_location('host', {str(Path(service.__file__))!r})",
            "host = importlib.util.module_from_spec(spec)",
            "spec.loader.exec_module(host)",
            f"host.RUNTIME = Path({str(folder)!r})",
            f"host.SOCKET = Path({str(folder / 'bridge.sock')!r})",
            f"host.STATE = Path({str(folder)!r})",
            f"host.BRIDGE = Path({str(service.BRIDGE)!r})",
            "asyncio.run(host.Host().run(dbus=True))",
        ]))
        # This test's own host holds the name; give it up for the runner.
        self.bus.disconnect()
        env = {**os.environ, "DBUS_SESSION_BUS_ADDRESS": self.address}
        proc = await asyncio.create_subprocess_exec(
            sys.executable, str(runner), env=env, start_new_session=True,
            stderr=asyncio.subprocess.PIPE)
        try:
            from dbus_fast import Message
            async def owner():
                reply = await self.client.call(Message(
                    destination="org.freedesktop.DBus", path="/org/freedesktop/DBus",
                    interface="org.freedesktop.DBus", member="NameHasOwner",
                    signature="s", body=[self.dbus.BUS_NAME]))
                return reply.body[0]
            await until(owner, 5)
            self.assertEqual(await until(lambda: self.iface.get_day_steps(), 5), 10042)
            proc.terminate()
            await asyncio.wait_for(proc.wait(), 5)
            self.assertEqual(proc.returncode, 0, (await proc.stderr.read()).decode())
            self.assertFalse(await owner())
        finally:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGKILL)
            await proc.wait()


if __name__ == "__main__":
    unittest.main()
