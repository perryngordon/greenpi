from datetime import datetime, timedelta

from django.conf import settings
from django.http import JsonResponse
from django.utils import timezone
import json
from .models import Sensor, SensorReading
from .services import SensorDiscoveryService, read_calibrated, DRIVERS

# Mapping of common I2C addresses to sensor types/metadata
SENSOR_METADATA = {
    '0x74': {
        'type': 'i2c',
        'name': 'SparkFun Spectral UV Sensor (AS7331)',
        'metadata': {'manufacturer': 'SparkFun', 'model': 'AS7331'}
    },
    '0x70': {
        'type': 'i2c',
        'name': 'SparkFun Humidity Sensor (SHTC3)',
        'metadata': {'manufacturer': 'SparkFun', 'model': 'SHTC3'}
    },
    '0x76': {
        'type': 'i2c',
        'name': 'SparkFun BME688 (temperature, humidity, pressure)',
        'metadata': {'manufacturer': 'SparkFun', 'model': 'BME688'}
    },
    '0x77': {
        'type': 'i2c',
        'name': 'SparkFun BME688 (temperature, humidity, pressure)',
        'metadata': {'manufacturer': 'SparkFun', 'model': 'BME688'}
    },
    '0x37': {
        'type': 'i2c',
        'name': 'SparkFun soil moisture (capacitive)',
        'metadata': {'manufacturer': 'SparkFun', 'model': 'SEN-30480'}
    },
    # Add more as needed
}

def get_sensor_list(request):
    db_sensors = Sensor.objects.all()
    sensors = []
    
    for s in db_sensors:
        sensors.append({
            "id": str(s.id),
            "type": s.sensor_type,
            "name": s.name,
            "address": s.address,
            "status": s.status,
            "description": s.description,
            "metadata": s.metadata,
            "sample_interval_seconds": s.sample_interval_seconds,
            "last_sampled_at": s.last_sampled_at.isoformat() if s.last_sampled_at else None,
            "reading_count": s.readings.count(),
        })

    i2c_addresses = SensorDiscoveryService.scan_i2c(bus_number=1)
    for addr in i2c_addresses:
        if not Sensor.objects.filter(address=addr).exists():
            meta = SENSOR_METADATA.get(addr, {'type': 'i2c', 'name': 'Unknown I2C Sensor', 'metadata': {}})
            sensors.append({
                "id": f"discovered_{addr}",
                "type": meta['type'],
                "name": meta['name'],
                "address": addr,
                "status": "unconfigured",
                "description": "",
                "metadata": meta['metadata']
            })

    return JsonResponse({"sensors": sensors})

def mock_sensor_list(request):
    return JsonResponse({"sensors": get_sensor_list(request)})

def configure_sensor(request):
    """
    Admin only. POST {id, name, description?, address?, type?,
    sample_interval_seconds?, show_on_climate?}. id "discovered_0x76" adds a
    sensor found on the bus; a numeric id edits an existing one.
    """
    from config.api import bad_request, staff_only
    denied = staff_only(request)
    if denied:
        return denied
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    try:
        data = json.loads(request.body)
    except ValueError:
        return bad_request("Invalid JSON.")
    sensor_id = str(data.get("id") or "")
    name = (data.get("name") or "").strip()
    if not name:
        return bad_request("Give the sensor a name.")
    try:
        interval = data.get("sample_interval_seconds")
        interval = None if interval in (None, "") else int(interval)
    except (TypeError, ValueError):
        return bad_request("Sampling interval must be a number of seconds.")
    if interval is not None and not 10 <= interval <= 86400:
        return bad_request("Sampling interval must be between 10 seconds and a day.")

    if sensor_id.startswith("discovered_"):
        address = sensor_id[len("discovered_"):]
        if Sensor.objects.filter(address=address).exists():
            return bad_request("That sensor has already been added.")
        meta = SENSOR_METADATA.get(address, {"type": "i2c", "metadata": {}})
        sensor = Sensor(address=address, sensor_type=data.get("type") or meta["type"],
                        metadata=dict(meta["metadata"]))
        message = "Sensor added"
    else:
        sensor = Sensor.objects.filter(id=sensor_id).first()
        if sensor is None:
            return JsonResponse({"error": "No such sensor."}, status=404)
        message = "Sensor updated"
    sensor.name = name[:255]
    sensor.description = (data.get("description") or "").strip()
    sensor.status = "configured"
    if interval is not None:
        sensor.sample_interval_seconds = interval
    if "show_on_climate" in data:
        sensor.metadata = dict(sensor.metadata or {})
        if data["show_on_climate"]:
            sensor.metadata.pop("climate", None)
        else:
            sensor.metadata["climate"] = False
    sensor.save()
    return JsonResponse({"status": "success", "message": message, "id": str(sensor.id)})

def sensor_action(request, sensor_id):
    """
    Admin only. POST {"action": "pause" | "resume" | "remove", "confirm": true}.
    pause/resume keep name + history (sampler only reads "configured" sensors);
    remove deletes the sensor AND all its readings (needs confirm). A removed
    board that is still plugged in shows up again as a new sensor.
    """
    from config.api import bad_request, staff_only
    denied = staff_only(request)
    if denied:
        return denied
    if request.method != "POST":
        return JsonResponse({"error": "POST only"}, status=405)
    sensor = Sensor.objects.filter(id=sensor_id).first() if str(sensor_id).isdigit() else None
    if sensor is None:
        return JsonResponse({"error": "No such sensor."}, status=404)
    try:
        data = json.loads(request.body or b"{}")
    except ValueError:
        return bad_request("Invalid JSON.")
    action = data.get("action")
    if action == "pause":
        sensor.status = "accepted"
        sensor.save(update_fields=["status"])
        return JsonResponse({"status": "success", "message": "Paused"})
    if action == "resume":
        sensor.status = "configured"
        sensor.save(update_fields=["status"])
        return JsonResponse({"status": "success", "message": "Logging again"})
    if action == "remove":
        if data.get("confirm") is not True:
            return bad_request("Removing deletes the sensor's history; send confirm: true.")
        n = sensor.readings.count()
        sensor.delete()
        return JsonResponse({"status": "success", "message": f"Removed, with {n} readings"})
    return bad_request("action must be pause, resume or remove.")


def get_sensor_readings(request, sensor_id):
    if sensor_id.startswith("discovered_"):
        address = sensor_id[len("discovered_"):]
    else:
        sensor = Sensor.objects.get(id=sensor_id)
        address = sensor.address

    if address not in DRIVERS:
        return JsonResponse({"error": "Sensor driver not implemented"}, status=404)

    # Always return calibrated, human-readable values (with units),
    # whether or not the sensor has been configured yet.
    readings = read_calibrated(address)
    if readings is None:
        return JsonResponse({"error": "Could not read from sensor"}, status=500)
    return JsonResponse({"sensor_id": sensor_id, "readings": readings})

def mock_sensor_readings(request, sensor_id):
    return get_sensor_readings(request, sensor_id)

def get_sensor_history(request, sensor_id):
    """Returns the stored data points for a configured sensor, newest first."""
    try:
        sensor = Sensor.objects.get(id=sensor_id)
    except (Sensor.DoesNotExist, ValueError):
        return JsonResponse({"error": "Sensor not found"}, status=404)

    try:
        limit = min(int(request.GET.get("limit", 500)), 5000)
    except ValueError:
        limit = 500

    readings = sensor.readings.all()[:limit]
    return JsonResponse({
        "sensor_id": str(sensor.id),
        "readings": [
            {"timestamp": r.timestamp.isoformat(), "values": r.values}
            for r in readings
        ],
    })


# Values the climate dashboard charts and summarises, in display order.
CLIMATE_KEYS = ("temperature_f", "humidity_pct", "pressure_hpa")
MAX_CHART_POINTS = 400


def sea_level_hpa(station_hpa, elevation_m):
    """
    Station pressure -> the sea-level figure weather reports (and barometer
    dials) use. NWS altimeter-setting formula: standard atmosphere, so it
    doesn't swing with the air temperature the way a temperature-based
    reduction does at 2,900 m.
    """
    if station_hpa is None or elevation_m is None:
        return None
    p = station_hpa - 0.3
    k = 0.190284
    return round(p * (1 + (1013.25 ** k * 0.0065 / 288) * (elevation_m / p ** k)) ** (1 / k), 1)


def barometer(sensor, latest, now, elevation_m):
    """Latest pressure from `sensor`, its sea-level equivalent and the 3-hour change."""
    p = latest.values.get("pressure_hpa") if latest else None
    if not isinstance(p, (int, float)):
        return None
    then = now - timedelta(hours=3)
    old = None
    for r in (sensor.readings.filter(timestamp__lte=then, timestamp__gte=then - timedelta(minutes=30))
              .order_by("-timestamp")[:20]):
        if isinstance(r.values.get("pressure_hpa"), (int, float)):
            old = r.values["pressure_hpa"]
            break
    return {
        "sensor": sensor.name or sensor.address,
        "timestamp": latest.timestamp.isoformat(),
        "station_hpa": round(p, 1),
        "sea_level_hpa": sea_level_hpa(p, elevation_m),
        # Pressure tendency (WMO: change over 3 h) - the part that forecasts.
        "trend_3h_hpa": round(p - old, 1) if old is not None else None,
    }


def climate(request):
    """
    Climate dashboard data for every configured sensor that reports
    temperature and/or humidity:
      * latest  - most recent stored values
      * series  - bucket-averaged values over the last `hours` (<= ~400 points)
      * daily   - per local day min/max/avg over the last `days`
    """
    try:
        hours = max(1, min(int(request.GET.get("hours", 24)), 24 * 366))
        days = max(1, min(int(request.GET.get("days", 14)), 366))
    except ValueError:
        return JsonResponse({"error": "hours and days must be integers"}, status=400)

    now = timezone.now()
    series_start = now - timedelta(hours=hours)
    local_today = timezone.localdate(now)
    daily_start = timezone.make_aware(
        datetime.combine(local_today - timedelta(days=days - 1), datetime.min.time())
    )
    since = min(series_start, daily_start)
    bucket_s = max(60, int(hours * 3600 / MAX_CHART_POINTS))

    out = []
    baro = None
    for sensor in Sensor.objects.filter(status="configured").order_by("id"):
        # e.g. the AS7331 reports its die temperature, which isn't air climate.
        if (sensor.metadata or {}).get("climate") is False:
            continue
        rows = list(
            sensor.readings.filter(timestamp__gte=since)
            .order_by("timestamp")
            .values_list("timestamp", "values")
        )
        keys = [k for k in CLIMATE_KEYS if any(k in v for _, v in rows)]
        latest = sensor.readings.order_by("-timestamp").first()
        if not keys and not (latest and any(k in latest.values for k in CLIMATE_KEYS)):
            continue

        # Bucketed chart series.
        buckets = {}
        for ts, vals in rows:
            if ts < series_start:
                continue
            b = int(ts.timestamp()) // bucket_s
            acc = buckets.setdefault(b, {})
            for k in keys:
                if isinstance(vals.get(k), (int, float)):
                    acc.setdefault(k, []).append(vals[k])
        series = [
            {"t": (b * bucket_s + bucket_s // 2) * 1000,
             **{k: round(sum(v) / len(v), 2) for k, v in acc.items()}}
            for b, acc in sorted(buckets.items())
        ]

        # Daily min / max / avg by local calendar day.
        per_day = {}
        for ts, vals in rows:
            if ts < daily_start:
                continue
            d = timezone.localtime(ts).date().isoformat()
            for k in keys:
                if isinstance(vals.get(k), (int, float)):
                    per_day.setdefault(d, {}).setdefault(k, []).append(vals[k])
        daily = [
            {"date": d, **{
                k: {"min": round(min(v), 1), "max": round(max(v), 1),
                    "avg": round(sum(v) / len(v), 1), "n": len(v)}
                for k, v in ks.items()}}
            for d, ks in sorted(per_day.items(), reverse=True)
        ]

        if baro is None:
            baro = barometer(sensor, latest, now, settings.GREENPI_ELEVATION_M)
        out.append({
            "id": sensor.id,
            "name": sensor.name or sensor.address,
            "description": sensor.description or "",
            "keys": keys,
            "latest": ({"timestamp": latest.timestamp.isoformat(), "values": latest.values}
                       if latest else None),
            "series": series,
            "daily": daily,
        })

    return JsonResponse({
        "now": now.isoformat(),
        "timezone": timezone.get_current_timezone_name(),
        "hours": hours,
        "bucket_seconds": bucket_s,
        "elevation_m": settings.GREENPI_ELEVATION_M,
        "barometer": baro,
        "sensors": out,
    })
