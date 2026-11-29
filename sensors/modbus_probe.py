"""
Find and record a Modbus RTU device (the solar charge controller) on the
USB-RS485 adapter, without knowing its brand or settings yet.

Sweeps the usual baud rates and device ids, trying each brand's "signature"
register block; once something answers, reads every known block a few times
and returns everything raw (plus a best-guess decode, for a sanity check on
site). The real driver is written later from these raw readings.

Register maps (best effort, from the vendors' published Modbus docs):
  * EPEver / Tracer (LS-B, AN, BN): 115200 8N1, id 1, input registers 0x3100..
  * Renogy Rover/Wanderer, SRNE and their clones: 9600 8N1, id 1 (or 255),
    holding registers 0x0100.., model name at 0x000C.
"""
import glob
import time

BAUDS = (115200, 9600, 19200, 4800)
SLAVES = (1, 255, 2)

# (name, function code, start register, count)
SIGNATURES = (
    ("epever_realtime", 4, 0x3100, 8),
    ("renogy_realtime", 3, 0x0100, 10),
    ("generic_holding_0", 3, 0x0000, 4),
    ("generic_input_0", 4, 0x0000, 4),
)
FULL_READ = SIGNATURES + (
    ("epever_realtime_2", 4, 0x310C, 8),
    ("epever_soc", 4, 0x311A, 1),
    ("epever_status", 4, 0x3200, 3),
    ("epever_rated", 4, 0x3000, 9),
    ("renogy_state", 3, 0x0120, 3),
    ("renogy_model", 3, 0x000C, 8),
    ("renogy_today", 3, 0x010B, 10),
)
EPEVER_CHARGING = {0: "not charging", 1: "float", 2: "boost", 3: "equalize"}
RENOGY_CHARGING = {0: "off", 1: "on", 2: "MPPT", 3: "equalize", 4: "boost", 5: "float", 6: "current limiting"}


def default_port():
    """The CH340 adapter's stable name, or any USB serial port."""
    for pattern in ("/dev/serial/by-id/*1a86*", "/dev/serial/by-id/*", "/dev/ttyUSB*"):
        found = sorted(glob.glob(pattern))
        if found:
            return found[0]
    return None


def serial_reader(port, timeout=0.4):
    """read(baud, slave, fc, addr, count) -> list of register values, over minimalmodbus."""
    import minimalmodbus
    import serial

    cache = {}

    def read(baud, slave, fc, addr, count):
        inst = cache.get(slave)
        if inst is None:
            inst = minimalmodbus.Instrument(port, slave)
            inst.serial.bytesize, inst.serial.parity, inst.serial.stopbits = 8, serial.PARITY_NONE, 1
            inst.serial.timeout = timeout
            inst.clear_buffers_before_each_transaction = True
            inst.close_port_after_each_call = True
            cache[slave] = inst
        inst.serial.baudrate = baud
        return inst.read_registers(addr, count, functioncode=fc)

    return read


def _try(read, baud, slave, block):
    name, fc, addr, count = block
    try:
        return {"block": name, "fc": fc, "addr": f"0x{addr:04X}", "count": count,
                "values": list(read(baud, slave, fc, addr, count))}
    except Exception as e:  # timeouts, CRC errors, Modbus exceptions: all just "no"
        return {"block": name, "fc": fc, "addr": f"0x{addr:04X}", "count": count,
                "error": f"{type(e).__name__}: {e}"[:160]}


def _u32(lo, hi):
    return (hi << 16) | lo


def decode(reads):
    """Best-guess human values from a FULL_READ round. Raw data stays authoritative."""
    ok = {r["block"]: r["values"] for r in reads if "values" in r}
    if "epever_realtime" in ok:
        v = ok["epever_realtime"]
        out = {"brand_guess": "EPEver / Tracer",
               "solar_v": v[0] / 100, "solar_a": v[1] / 100, "solar_w": _u32(v[2], v[3]) / 100,
               "battery_v": v[4] / 100, "charge_a": v[5] / 100, "charge_w": _u32(v[6], v[7]) / 100}
        if "epever_soc" in ok:
            out["battery_soc_pct"] = ok["epever_soc"][0]
        if "epever_status" in ok and len(ok["epever_status"]) > 1:
            out["charging"] = EPEVER_CHARGING.get((ok["epever_status"][1] >> 2) & 3, "?")
        return out
    if "renogy_realtime" in ok:
        v = ok["renogy_realtime"]
        out = {"brand_guess": "Renogy / SRNE family",
               "battery_soc_pct": v[0], "battery_v": v[1] / 10, "charge_a": v[2] / 100,
               "controller_temp_c": _signed_byte(v[3] >> 8), "battery_temp_c": _signed_byte(v[3] & 0xFF),
               "load_v": v[4] / 10, "load_a": v[5] / 100, "load_w": v[6],
               "solar_v": v[7] / 10, "solar_a": v[8] / 100, "solar_w": v[9]}
        if "renogy_model" in ok:
            out["model"] = "".join(chr(b) for w in ok["renogy_model"] for b in (w >> 8, w & 0xFF)
                                   if 32 <= b < 127).strip()
        if "renogy_state" in ok:
            out["charging"] = RENOGY_CHARGING.get(ok["renogy_state"][0] & 0xFF, "?")
        return out
    if ok:
        return {"brand_guess": "unknown (answers Modbus, unfamiliar registers)"}
    return {}


def _signed_byte(b):
    return b - 256 if b & 0x80 else b


def probe(read, rounds=3, pause=2.0, log=print, sleep=time.sleep):
    """Sweep for a responder, then record full reads. Returns a JSON-able dict."""
    started = time.time()
    attempts, found = 0, None
    for baud in BAUDS:
        for slave in SLAVES:
            log(f"  trying {baud} baud, id {slave} ...")
            for block in SIGNATURES:
                attempts += 1
                r = _try(read, baud, slave, block)
                if "values" in r:
                    found = {"baud": baud, "slave": slave, "first_answer": r["block"]}
                    break
            if found:
                break
        if found:
            break
    result = {"found": found, "attempts": attempts, "rounds": []}
    if found:
        log(f"  answer at {found['baud']} baud, id {found['slave']} ({found['first_answer']}); reading ...")
        for i in range(rounds):
            reads = [_try(read, found["baud"], found["slave"], b) for b in FULL_READ]
            result["rounds"].append({"t": round(time.time(), 1), "reads": reads})
            if i < rounds - 1:
                sleep(pause)
        result["decoded"] = decode(result["rounds"][-1]["reads"])
    result["seconds"] = round(time.time() - started, 1)
    return result
