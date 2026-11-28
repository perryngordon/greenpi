import importlib.util
from pathlib import Path

from django.test import SimpleTestCase

_spec = importlib.util.spec_from_file_location(
    "greenpi_ap_watchdog",
    Path(__file__).resolve().parent.parent / "deploy" / "network" / "greenpi-ap-watchdog.py")
wd = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(wd)

LAPTOP = "44:e5:17:49:4f:a3"
PHONE = "f2:95:58:ea:30:83"
NOW = 1_000_000.0
STATIONS = {LAPTOP: 1000, PHONE: 17000}
# 2026-11-28 11:41, stuck radio: the laptop asked for 10.42.0.1 nine times in 10 s.
DEAF_LAPTOP = {(LAPTOP, "10.42.0.133"): 9}
HEALTHY = {(PHONE, "10.42.0.184"): 1}


class ParseTests(SimpleTestCase):
    def test_station_dump(self):
        dump = (f"Station {LAPTOP.upper()} (on wlap0)\n\tinactive time:\t1000 ms\n\trx packets:\t4753\n"
                f"Station {PHONE} (on wlap0)\n\tinactive time:\t250000 ms\n")
        self.assertEqual(wd.parse_station_dump(dump), {LAPTOP: 1000, PHONE: 250000})


class DecideTests(SimpleTestCase):
    def run_checks(self, asks, probe, n, stations=STATIONS, state=None):
        state = state or {"last_start": NOW}
        actions = []
        for i in range(n):
            action, _, state = wd.decide(stations, asks, probe, state, NOW + 120 * i)
            actions.append(action)
        return actions, state

    def test_stuck_radio_restarts_on_second_strike(self):
        actions, _ = self.run_checks(DEAF_LAPTOP, lambda ip: False, 2)
        self.assertEqual(actions, [None, "restart"])

    def test_deaf_but_answers_probe_is_not_a_strike(self):
        actions, state = self.run_checks(DEAF_LAPTOP, lambda ip: True, 3)
        self.assertEqual(actions, [None] * 3)
        self.assertEqual(state["strikes"], 0)

    def test_one_good_check_resets_strikes(self):
        _, _, state = wd.decide(STATIONS, DEAF_LAPTOP, lambda ip: False, {"last_start": NOW}, NOW)
        self.assertEqual(state["strikes"], 1)
        _, _, state = wd.decide(STATIONS, HEALTHY, None, state, NOW + 120)
        self.assertEqual(state["strikes"], 0)

    def test_dozing_phone_is_never_probed(self):
        # iPhones miss whole probe rounds in power save; only clients that keep
        # asking for the Pi get probed.
        def probe(ip):
            raise AssertionError("should not probe a client that isn't asking")
        actions, _ = self.run_checks(HEALTHY, probe, 5)
        self.assertEqual(actions, [None] * 5)

    def test_asks_from_a_device_that_left_are_ignored(self):
        actions, _ = self.run_checks(DEAF_LAPTOP, lambda ip: False, 2, stations={PHONE: 500})
        self.assertEqual(actions, [None, None])

    def test_idle_refresh_only_when_nobody_connected(self):
        old = {"last_start": NOW - wd.IDLE_REFRESH_S - 1}
        self.assertEqual(wd.decide({}, {}, None, old, NOW)[0], "restart")
        self.assertIsNone(wd.decide({}, {}, None, {"last_start": NOW - 60}, NOW)[0])
        # Someone connected (even idle): leave them alone.
        self.assertIsNone(wd.decide({PHONE: 250_000}, {}, None, old, NOW)[0])

    def test_first_run_after_boot_does_not_restart(self):
        self.assertIsNone(wd.decide({}, {}, None, {}, NOW)[0])

    def test_restart_cap(self):
        state = {"last_start": NOW, "restarts": [NOW - 60 * i for i in range(1, 5)]}
        actions, state = self.run_checks(DEAF_LAPTOP, lambda ip: False, 2, state=state)
        self.assertEqual(actions, [None, None])
        _, reason, _ = wd.decide(STATIONS, DEAF_LAPTOP, lambda ip: False, state, NOW + 240)
        self.assertIn("NOT restarting", reason)
