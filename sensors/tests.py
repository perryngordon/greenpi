from datetime import timedelta
from unittest import mock

from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from .models import Sensor, SensorReading


class SamplingDueTests(TestCase):
    def test_never_sampled_is_due(self):
        s = Sensor(address='0x70', sample_interval_seconds=60)
        self.assertTrue(s.is_sampling_due(timezone.now()))

    def test_within_interval_is_not_due(self):
        now = timezone.now()
        s = Sensor(address='0x70', sample_interval_seconds=60, last_sampled_at=now - timedelta(seconds=30))
        self.assertFalse(s.is_sampling_due(now))

    def test_past_interval_is_due(self):
        now = timezone.now()
        s = Sensor(address='0x70', sample_interval_seconds=60, last_sampled_at=now - timedelta(seconds=90))
        self.assertTrue(s.is_sampling_due(now))


class SampleSensorsCommandTests(TestCase):
    def test_stores_reading_for_due_configured_sensor(self):
        sensor = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')

        with mock.patch('sensors.management.commands.sample_sensors.read_calibrated',
                        return_value={'temperature_f': 71.2, 'humidity_pct': 44.1}) as reader:
            call_command('sample_sensors')

        reader.assert_called_once_with('0x70')
        self.assertEqual(sensor.readings.count(), 1)
        reading = sensor.readings.get()
        self.assertEqual(reading.values['temperature_f'], 71.2)

        sensor.refresh_from_db()
        self.assertIsNotNone(sensor.last_sampled_at)

    def test_skips_sensor_not_yet_due(self):
        Sensor.objects.create(
            address='0x70', sensor_type='i2c', status='configured',
            sample_interval_seconds=60, last_sampled_at=timezone.now(),
        )
        with mock.patch('sensors.management.commands.sample_sensors.read_calibrated') as reader:
            call_command('sample_sensors')
        reader.assert_not_called()
        self.assertEqual(SensorReading.objects.count(), 0)

    def test_ignores_unconfigured_sensor(self):
        Sensor.objects.create(address='0x70', sensor_type='i2c', status='unconfigured')
        with mock.patch('sensors.management.commands.sample_sensors.read_calibrated') as reader:
            call_command('sample_sensors')
        reader.assert_not_called()

    def test_failed_read_stores_nothing(self):
        Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        with mock.patch('sensors.management.commands.sample_sensors.read_calibrated', return_value=None):
            call_command('sample_sensors')
        self.assertEqual(SensorReading.objects.count(), 0)

    def test_bus_error_on_one_sensor_does_not_stop_the_others(self):
        Sensor.objects.create(address='0x74', sensor_type='i2c', status='configured')
        Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')

        def read(address):
            if address == '0x74':
                raise OSError(5, 'Input/output error')
            return {'temperature_f': 70.0}

        with mock.patch('sensors.management.commands.sample_sensors.read_calibrated', side_effect=read):
            call_command('sample_sensors')
        self.assertEqual(SensorReading.objects.get().sensor.address, '0x70')

    def test_unplugged_uv_sensor_does_not_leak_the_bus(self):
        # 2026-11-28: AS7331 unplugged -> its constructor failed after opening
        # /dev/i2c-1, leaking one file handle per tick until "Too many open files".
        from .drivers import AS7331Driver
        with mock.patch('sensors.drivers.smbus2.SMBus') as smbus:
            smbus.return_value.write_byte_data.side_effect = OSError(121, 'Remote I/O error')
            with self.assertRaises(OSError):
                AS7331Driver(address=0x74)
        smbus.return_value.close.assert_called_once()


class BME688CompensationTests(TestCase):
    # One raw reading captured from the real SparkFun BME688 on the Pi
    # (2026-11-26, indoors, ~8,500 ft); a SHTC3 next to it read 69 F / 16 %.
    RAW = {'pres_adc': 494207, 'temp_adc': 491279, 'hum_adc': 13340,
           'cal_t1': 26267, 'cal_t2': 26647, 'cal_t3': 3, 'cal_p1': 35564, 'cal_p2': -10334,
           'cal_p3': 88, 'cal_p4': 8351, 'cal_p5': -124, 'cal_p6': 30, 'cal_p7': 25,
           'cal_p8': -604, 'cal_p9': -3434, 'cal_p10': 30, 'cal_h1': 652, 'cal_h2': 1033,
           'cal_h3': 0, 'cal_h4': 45, 'cal_h5': 20, 'cal_h6': 120, 'cal_h7': -100}

    def test_real_sample_converts_to_sane_values(self):
        from .drivers import BME688Driver
        with mock.patch('sensors.drivers.smbus2.SMBus'):
            values = BME688Driver(address=0x76).calibrate({k: float(v) for k, v in self.RAW.items()})
        self.assertEqual(values, {'temperature_f': 72.61, 'humidity_pct': 13.22, 'pressure_hpa': 735.6})


class SoilCapacitiveDriverTests(TestCase):
    class FakeMBR3:
        """Mimics the CY8CMBR3102: NAKs every 3rd access (wake-up), DEBUG_SENSOR_ID follows SENSOR_ID."""
        def __init__(self, *args):
            self.calls, self.sensor_id = 0, 0
            self.regs = {0x8F: 0x9A, 0xDD: 7, 0xE2: 1116}

        def _maybe_nak(self):
            self.calls += 1
            if self.calls % 3 == 1:
                raise OSError(5, 'Input/output error')

        def read_byte_data(self, addr, reg):
            self._maybe_nak()
            return self.sensor_id if reg == 0xDC else self.regs[reg]

        def read_word_data(self, addr, reg):
            self._maybe_nak()
            return self.regs[reg]

        def write_byte_data(self, addr, reg, value):
            self._maybe_nak()
            if reg == 0x82:
                self.sensor_id = value

        def close(self):
            pass

    def test_reads_capacitance_through_wakeup_naks(self):
        from .drivers import SoilCapacitiveDriver
        with mock.patch('sensors.drivers.smbus2.SMBus', self.FakeMBR3):
            d = SoilCapacitiveDriver(address=0x37)
            raw = d.read_raw_data()
        self.assertEqual(d.calibrate(raw), {'capacitance_pf': 7, 'raw_count': 1116})

    def test_wrong_chip_returns_none(self):
        from .drivers import SoilCapacitiveDriver
        with mock.patch('sensors.drivers.smbus2.SMBus', self.FakeMBR3):
            d = SoilCapacitiveDriver(address=0x37)
            d.bus.regs[0x8F] = 0x12
            self.assertIsNone(d.read_raw_data())


class PruneReadingsCommandTests(TestCase):
    def _reading(self, sensor, age_days):
        r = SensorReading.objects.create(sensor=sensor, values={'v': age_days})
        # auto_now_add ignores an explicit timestamp, so backdate after creation.
        SensorReading.objects.filter(pk=r.pk).update(
            timestamp=timezone.now() - timedelta(days=age_days)
        )
        return r

    def test_requires_exactly_one_strategy(self):
        with self.assertRaises(Exception):
            call_command('prune_readings')
        with self.assertRaises(Exception):
            call_command('prune_readings', '--older-than-days', '1', '--keep-per-sensor', '1')

    def test_older_than_days_deletes_old(self):
        sensor = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        self._reading(sensor, age_days=10)
        self._reading(sensor, age_days=1)
        call_command('prune_readings', '--older-than-days', '7')
        self.assertEqual(sensor.readings.count(), 1)

    def test_older_than_days_dry_run_deletes_nothing(self):
        sensor = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        self._reading(sensor, age_days=10)
        call_command('prune_readings', '--older-than-days', '7', '--dry-run')
        self.assertEqual(sensor.readings.count(), 1)

    def test_keep_per_sensor_keeps_newest(self):
        sensor = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        for age in (5, 4, 3, 2, 1):
            self._reading(sensor, age_days=age)
        call_command('prune_readings', '--keep-per-sensor', '2')
        remaining = list(sensor.readings.values_list('values', flat=True))
        # Newest two are age 1 and 2 (ordering is -timestamp).
        self.assertEqual(remaining, [{'v': 1}, {'v': 2}])

    def test_keep_per_sensor_is_per_sensor(self):
        a = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        b = Sensor.objects.create(address='0x74', sensor_type='i2c', status='configured')
        for age in (3, 2, 1):
            self._reading(a, age_days=age)
            self._reading(b, age_days=age)
        call_command('prune_readings', '--keep-per-sensor', '1')
        self.assertEqual(a.readings.count(), 1)
        self.assertEqual(b.readings.count(), 1)


class HistoryEndpointTests(TestCase):
    def test_returns_stored_readings_newest_first(self):
        sensor = Sensor.objects.create(address='0x70', sensor_type='i2c', status='configured')
        SensorReading.objects.create(sensor=sensor, values={'temperature_f': 70})
        SensorReading.objects.create(sensor=sensor, values={'temperature_f': 72})

        resp = self.client.get(f'/api/sensors/{sensor.id}/history/')
        self.assertEqual(resp.status_code, 200)
        readings = resp.json()['readings']
        self.assertEqual(len(readings), 2)
        self.assertEqual(readings[0]['values']['temperature_f'], 72)

    def test_missing_sensor_returns_404(self):
        resp = self.client.get('/api/sensors/999999/history/')
        self.assertEqual(resp.status_code, 404)


class StagingTests(TestCase):
    """Staging copy: simulated sensors, safe network views, guarded snapshot loader."""

    def test_simulated_climate_is_plausible(self):
        from datetime import datetime
        from zoneinfo import ZoneInfo
        from .simulated import climate_at
        tz = ZoneInfo("America/Denver")
        night = climate_at(datetime(2027, 1, 20, 4, 0, tzinfo=tz))
        noon = climate_at(datetime(2027, 1, 20, 13, 0, tzinfo=tz))
        self.assertLess(night["temperature_f"], noon["temperature_f"])
        self.assertTrue(0 < night["temperature_f"] < 40, night)
        self.assertTrue(8 <= noon["humidity_pct"] <= 99)

    def test_simulated_drivers_match_real_fields(self):
        from .simulated import SimulatedAS7331, SimulatedSHTC3
        sht = SimulatedSHTC3()
        self.assertEqual(set(sht.calibrate(sht.read_raw_data())), {"temperature_f", "humidity_pct"})
        uv = SimulatedAS7331()
        self.assertEqual(set(uv.calibrate(uv.read_raw_data())),
                         {"uva_uw_cm2", "uvb_uw_cm2", "uvc_uw_cm2", "temperature_f"})

    def test_load_snapshot_refuses_on_real_device(self):
        from django.core.management.base import CommandError
        from django.test import override_settings
        with override_settings(GREENPI_STAGING=False):
            with self.assertRaises(CommandError):
                call_command("load_snapshot", "/nonexistent.sqlite3")

    def test_staging_network_saves_without_applying(self):
        import json
        import tempfile
        from pathlib import Path
        from django.contrib.auth import get_user_model
        from django.test import override_settings
        from network import views as net
        get_user_model().objects.create_superuser("admin", "", "pw")
        self.client.login(username="admin", password="pw")
        with tempfile.TemporaryDirectory() as tmp, \
                override_settings(GREENPI_STAGING=True, DATA_DIR=Path(tmp)), \
                mock.patch.object(net, "apply_ap") as ap, mock.patch.object(net, "apply_client") as cl:
            r = self.client.post("/api/network/", json.dumps({"ssid": "X", "wifi_client_ssid": "Y"}),
                                 content_type="application/json")
            self.assertEqual(r.status_code, 200)
            self.assertIn("Staging", r.json()["message"])
            ap.assert_not_called()
            cl.assert_not_called()
            s = self.client.get("/api/network/survey/").json()
            self.assertEqual(s["networks"], [])
            self.assertIn("Staging", s["note"])
            # A survey copied from the Pi is shown instead of a live scan.
            (Path(tmp) / "surveys").mkdir()
            (Path(tmp) / "surveys" / "survey-20261118-120000.json").write_text(json.dumps(
                {"interface": "wlsta0", "scanned_at": "2026-11-18T12:00:00-07:00",
                 "networks": [{"ssid": "NeighbourWiFi"}]}))
            s = self.client.get("/api/network/survey/").json()
            self.assertEqual(s["networks"][0]["ssid"], "NeighbourWiFi")
            self.assertIsNotNone(self.client.get("/api/me/").json()["staging"])
        with override_settings(GREENPI_STAGING=False):   # also when run on a dev laptop in staging mode
            self.assertIsNone(self.client.get("/api/me/").json()["staging"])


class ConfigureSensorTests(TestCase):
    URL = '/api/sensors/configure/'

    def setUp(self):
        from django.contrib.auth import get_user_model
        self.admin = get_user_model().objects.create_user('boss', password='x', is_staff=True)
        self.client.force_login(self.admin)

    def post(self, body):
        import json
        return self.client.post(self.URL, json.dumps(body), content_type='application/json')

    def test_add_discovered_sensor(self):
        r = self.post({'id': 'discovered_0x76', 'name': 'Outside', 'description': 'north wall',
                       'sample_interval_seconds': 300, 'show_on_climate': True})
        self.assertEqual(r.status_code, 200)
        s = Sensor.objects.get(address='0x76')
        self.assertEqual((s.name, s.description, s.status, s.sample_interval_seconds),
                         ('Outside', 'north wall', 'configured', 300))
        self.assertEqual(s.metadata.get('model'), 'BME688')
        self.assertEqual(self.post({'id': 'discovered_0x76', 'name': 'Again'}).status_code, 400)

    def test_rename_and_hide_from_climate(self):
        s = Sensor.objects.create(address='0x70', sensor_type='i2c', name='Air temp & humidity (SHTC3)',
                                  status='configured')
        r = self.post({'id': str(s.id), 'name': 'Inside', 'show_on_climate': False})
        self.assertEqual(r.status_code, 200)
        s.refresh_from_db()
        self.assertEqual(s.name, 'Inside')
        self.assertIs(s.metadata['climate'], False)
        self.post({'id': str(s.id), 'name': 'Inside', 'show_on_climate': True})
        s.refresh_from_db()
        self.assertNotIn('climate', s.metadata)

    def test_validation(self):
        self.assertEqual(self.post({'id': 'discovered_0x37', 'name': '  '}).status_code, 400)
        self.assertEqual(self.post({'id': 'discovered_0x37', 'name': 'Soil',
                                    'sample_interval_seconds': 2}).status_code, 400)
        self.assertEqual(self.post({'id': '999', 'name': 'Ghost'}).status_code, 404)

    def test_gardener_cannot_configure(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user('gardener', password='x'))
        self.assertEqual(self.post({'id': 'discovered_0x37', 'name': 'Soil'}).status_code, 403)
        self.assertFalse(Sensor.objects.filter(address='0x37').exists())


class SensorActionTests(TestCase):
    def setUp(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user('boss', password='x', is_staff=True))
        self.s = Sensor.objects.create(address='0x76', sensor_type='i2c', name='Outside', status='configured')
        SensorReading.objects.create(sensor=self.s, values={'temperature_f': 20.0})

    def act(self, body, sid=None):
        import json
        return self.client.post(f'/api/sensors/{sid or self.s.id}/action/', json.dumps(body),
                                content_type='application/json')

    def test_pause_and_resume_keep_history(self):
        self.assertEqual(self.act({'action': 'pause'}).status_code, 200)
        self.s.refresh_from_db()
        self.assertEqual(self.s.status, 'accepted')
        self.act({'action': 'resume'})
        self.s.refresh_from_db()
        self.assertEqual(self.s.status, 'configured')
        self.assertEqual(self.s.readings.count(), 1)

    def test_remove_needs_confirm_and_deletes_history(self):
        self.assertEqual(self.act({'action': 'remove'}).status_code, 400)
        self.assertTrue(Sensor.objects.filter(id=self.s.id).exists())
        self.assertEqual(self.act({'action': 'remove', 'confirm': True}).status_code, 200)
        self.assertFalse(Sensor.objects.filter(id=self.s.id).exists())
        self.assertEqual(SensorReading.objects.count(), 0)

    def test_bad_input(self):
        self.assertEqual(self.act({'action': 'explode'}).status_code, 400)
        self.assertEqual(self.act({'action': 'pause'}, sid='999').status_code, 404)
        self.assertEqual(self.act({'action': 'pause'}, sid='discovered_0x37').status_code, 404)

    def test_gardener_cannot(self):
        from django.contrib.auth import get_user_model
        self.client.force_login(get_user_model().objects.create_user('g', password='x'))
        self.assertEqual(self.act({'action': 'remove', 'confirm': True}).status_code, 403)
        self.assertTrue(Sensor.objects.filter(id=self.s.id).exists())

    def test_list_reports_reading_count(self):
        with self.settings(GREENPI_STAGING=True):
            data = self.client.get('/api/sensors/').json()
        row = next(x for x in data['sensors'] if x['address'] == '0x76')
        self.assertEqual(row['reading_count'], 1)


class BarometerTests(TestCase):
    def test_sea_level_matches_nws_altimeter_setting(self):
        from .views import sea_level_hpa
        self.assertAlmostEqual(sea_level_hpa(1013.25, 0), 1013.0, delta=0.5)
        # ~726 hPa at Ward (2,880 m) is a high-pressure (fair) day, ~1032 hPa.
        self.assertAlmostEqual(sea_level_hpa(726.1, 2880), 1032, delta=1.5)
        self.assertIsNone(sea_level_hpa(726.1, None))

    def test_climate_reports_pressure_and_3h_trend(self):
        now = timezone.now()
        s = Sensor.objects.create(address='0x76', sensor_type='i2c', name='Outside', status='configured')
        for minutes_ago, p in ((185, 727.0), (60, 725.0), (1, 723.5)):
            r = SensorReading.objects.create(sensor=s, values={'temperature_f': 30.0, 'pressure_hpa': p})
            SensorReading.objects.filter(id=r.id).update(timestamp=now - timedelta(minutes=minutes_ago))
        with self.settings(GREENPI_ELEVATION_M=2880):
            data = self.client.get('/api/climate/').json()
        b = data['barometer']
        self.assertEqual(b['sensor'], 'Outside')
        self.assertEqual(b['station_hpa'], 723.5)
        self.assertEqual(b['trend_3h_hpa'], -3.5)
        self.assertGreater(b['sea_level_hpa'], 1000)
        self.assertIn('pressure_hpa', data['sensors'][0]['keys'])

    def test_no_trend_until_three_hours_of_readings(self):
        s = Sensor.objects.create(address='0x76', sensor_type='i2c', name='Outside', status='configured')
        SensorReading.objects.create(sensor=s, values={'temperature_f': 30.0, 'pressure_hpa': 723.5})
        b = self.client.get('/api/climate/').json()['barometer']
        self.assertIsNone(b['trend_3h_hpa'])


class SeedDefaultsTests(TestCase):
    def test_fresh_install_gets_the_known_sensors(self):
        call_command('seed_defaults', verbosity=0)
        self.assertEqual(set(Sensor.objects.values_list('address', flat=True)), {'0x70', '0x74'})

    def test_removed_sensor_is_not_brought_back(self):
        Sensor.objects.create(address='0x70', sensor_type='i2c', name='Inside', status='configured')
        call_command('seed_defaults', verbosity=0)   # e.g. an installer run after UV was removed
        self.assertFalse(Sensor.objects.filter(address='0x74').exists())
        self.assertEqual(Sensor.objects.get(address='0x70').name, 'Inside')


class ModbusProbeTests(TestCase):
    """The probe's sweep + decode, against fake controllers (no serial port needed)."""

    @staticmethod
    def fake(answers, baud_ok, slave_ok):
        def read(baud, slave, fc, addr, count):
            if baud != baud_ok or slave != slave_ok or (fc, addr) not in answers:
                raise IOError("No communication with the instrument (no answer)")
            return answers[(fc, addr)][:count]
        return read

    def run_probe(self, read):
        from .modbus_probe import probe
        return probe(read, rounds=2, log=lambda *a: None, sleep=lambda s: None)

    def test_finds_and_decodes_an_epever(self):
        answers = {(4, 0x3100): [1850, 120, 22200, 0, 1312, 160, 20992, 0],
                   (4, 0x311A): [87], (4, 0x3200): [0, 0b1000, 0]}
        r = self.run_probe(self.fake(answers, 115200, 1))
        self.assertEqual(r['found'], {'baud': 115200, 'slave': 1, 'first_answer': 'epever_realtime'})
        self.assertEqual(len(r['rounds']), 2)
        d = r['decoded']
        self.assertEqual(d['brand_guess'], 'EPEver / Tracer')
        self.assertEqual((d['solar_v'], d['battery_v'], d['charge_w']), (18.5, 13.12, 209.92))
        self.assertEqual((d['battery_soc_pct'], d['charging']), (87, 'boost'))

    def test_finds_a_renogy_at_id_255_with_its_model(self):
        model = [0x5252, 0x4E47, 0x2D43, 0x5452, 0x4C2D, 0x3230, 0x2020, 0x2020]  # "RRNG-CTRL-20"
        answers = {(3, 0x0100): [76, 128, 350, (25 << 8) | 0xFE, 0, 0, 0, 191, 240, 45],
                   (3, 0x000C): model, (3, 0x0120): [2, 0, 0]}
        r = self.run_probe(self.fake(answers, 9600, 255))
        self.assertEqual((r['found']['baud'], r['found']['slave']), (9600, 255))
        d = r['decoded']
        self.assertEqual(d['brand_guess'], 'Renogy / SRNE family')
        self.assertEqual((d['battery_v'], d['solar_v'], d['solar_w']), (12.8, 19.1, 45))
        self.assertEqual((d['controller_temp_c'], d['battery_temp_c']), (25, -2))
        self.assertEqual((d['model'], d['charging']), ('RRNG-CTRL-20', 'MPPT'))

    def test_silence_is_reported_not_raised(self):
        from .modbus_probe import BAUDS, SIGNATURES, SLAVES
        r = self.run_probe(self.fake({}, 0, 0))
        self.assertIsNone(r['found'])
        self.assertEqual(r['attempts'], len(BAUDS) * len(SLAVES) * len(SIGNATURES))
        self.assertEqual(r['rounds'], [])
