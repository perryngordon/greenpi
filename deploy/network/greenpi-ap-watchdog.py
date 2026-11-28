#!/usr/bin/env python3
"""
Restart the greenhouse hotspot (hostapd + dnsmasq) when its radio gets stuck.

Seen 2026-11-28 with the Linksys AE1200 (Broadcom) on wlap0: hostapd stayed
"active" and kept beaconing, devices could even associate, but nothing the Pi
sent reached them (ARP to the client FAILED, the client never heard the Pi).
A hostapd restart cleared it. On site there's no other way in, so check:

1. Deaf-client check: listen LISTEN_S seconds for ARP "who has 10.42.0.1".
   A client that hears the Pi asks once and caches the answer; the stuck-radio
   laptop asked about once a second. A client asking DEAF_ARPS+ times is
   "deaf"; confirm by ARP-probing it from the Pi (3 tries, since dozing iPhones
   skip some). Confirmed deaf client = strike; STRIKES_TO_RESTART strikes in a
   row -> restart. (Probing every client was tried first: iPhones in power save
   miss whole probe rounds, which would cause false restarts.)
2. Silent check: if no client is "deaf" but every associated client fails
   the probe on SILENT_TO_RESTART checks in a row -> restart. Seen 12:47 the
   same day: an idle laptop stayed associated (so no idle refresh, and it
   wasn't asking, so no deaf check) while the Pi couldn't reach it and new
   phones couldn't join. A dozing phone may occasionally trigger this; it just
   re-joins in seconds.
3. Idle refresh: a stuck radio may refuse new clients, leaving nobody to probe.
   So when no station is associated and the hotspot hasn't been (re)started for
   IDLE_REFRESH_S, restart it anyway - nobody is connected, so nobody notices.

A "restart" is a full one: stop hostapd, reset the adapter on the USB bus
(like unplugging it), wait for wlap0, then greenpi-ap-ip + hostapd + dnsmasq.
At 12:48 a plain hostapd restart was no longer enough; the USB reset was.

At most MAX_RESTARTS_PER_HOUR restarts. Run as root every 2 min by
greenpi-ap-watchdog.timer; logs go to the journal (journalctl -u greenpi-ap-watchdog).
Plain Python 3, no Django, no third-party modules.
"""
import json
import os
import socket
import subprocess
import sys
import time

IFACE = "wlap0"
AP_IP = "10.42.0.1"
STATE = "/run/greenpi-ap-watchdog.json"
LISTEN_S = 10
DEAF_ARPS = 4
STRIKES_TO_RESTART = 2
SILENT_TO_RESTART = 3
LEASES = "/var/lib/misc/dnsmasq.leases"
IDLE_REFRESH_S = 3 * 3600
MAX_RESTARTS_PER_HOUR = 4
OK_NEIGH = {"REACHABLE", "STALE", "DELAY", "PROBE", "PERMANENT"}


def parse_station_dump(text):
    """`iw dev X station dump` -> {mac: inactive_ms}."""
    stations, mac = {}, None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Station "):
            mac = line.split()[1].lower()
            stations[mac] = None
        elif mac and line.startswith("inactive time:"):
            stations[mac] = int(line.split(":")[1].split()[0])
    return stations


def parse_leases(text):
    """dnsmasq leases file -> {mac: ip}."""
    out = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 3:
            out[parts[1].lower()] = parts[2]
    return out


def decide(stations, arp_asks, probe, state, now, leases=None):
    """
    Pure decision step.
    stations: {mac: inactive_ms} associated now; arp_asks: {(mac, sender_ip): count}
    of "who has AP_IP" heard in LISTEN_S; probe(ip) -> bool (True = answered).
    Returns (action, reason, new_state); action is None or "restart".
    """
    state = dict(state)
    state.setdefault("strikes", 0)
    state.setdefault("silent", 0)
    state.setdefault("restarts", [])
    state.setdefault("last_start", now)  # first run after boot: hostapd just started
    state["restarts"] = [t for t in state["restarts"] if now - t < 3600]
    capped = len(state["restarts"]) >= MAX_RESTARTS_PER_HOUR

    suspects = [(mac, ip, n) for (mac, ip), n in arp_asks.items()
                if n >= DEAF_ARPS and mac in stations]
    deaf = [(mac, ip, n) for mac, ip, n in suspects if not probe(ip)]
    action, reason = None, ""
    if deaf:
        state["strikes"] += 1
        reason = ("deaf client(s) " + ", ".join(f"{ip} asked for {AP_IP} {n}x" for _, ip, n in deaf)
                  + f" and missed the Pi's probe (strike {state['strikes']}/{STRIKES_TO_RESTART})")
        if state["strikes"] >= STRIKES_TO_RESTART:
            action = "restart"
    else:
        state["strikes"] = 0
        known = [leases[m] for m in stations if leases and m in leases]
        if known and not any(probe(ip) for ip in known):
            state["silent"] += 1
            reason = (f"none of the {len(known)} connected client(s) {known} answered "
                      f"(silent check {state['silent']}/{SILENT_TO_RESTART})")
            if state["silent"] >= SILENT_TO_RESTART:
                action = "restart"
        else:
            state["silent"] = 0
        if not action and not stations and now - state["last_start"] >= IDLE_REFRESH_S:
            action = "restart"
            reason = f"idle refresh (no clients, {int(now - state['last_start'])} s since last start)"

    if action and capped:
        reason += f"; NOT restarting, already {len(state['restarts'])} restarts in the last hour"
        action = None
    if action:
        state["strikes"] = 0
        state["silent"] = 0
        state["restarts"].append(now)
        state["last_start"] = now
    return action, reason, state


def _run(cmd):
    return subprocess.run(cmd, capture_output=True, text=True, timeout=30)


def probe_arp(ip, attempts=3):
    """Drop the cached neighbour entry, trigger a fresh ARP, see if it resolves.
    iPhones in power save ignore every other ARP burst (seen 2026-11-28: answered,
    ignored, answered...), so try a few times; any answer means the radio works."""
    for i in range(attempts):
        if i:
            time.sleep(2)
        _run(["ip", "neigh", "del", ip, "dev", IFACE])
        _run(["ping", "-c", "3", "-i", "0.5", "-W", "1", "-I", IFACE, ip])  # replies not needed, only ARP
        out = _run(["ip", "neigh", "show", ip, "dev", IFACE]).stdout.split()
        if out and out[-1] in OK_NEIGH:
            return True
    return False


def listen_arp(seconds=LISTEN_S):
    """Count ARP requests for AP_IP per (sender mac, sender ip) on IFACE."""
    want = socket.inet_aton(AP_IP)
    counts = {}
    sock = socket.socket(socket.AF_PACKET, socket.SOCK_RAW, socket.htons(0x0806))
    sock.bind((IFACE, 0))
    sock.settimeout(0.5)
    end = time.time() + seconds
    try:
        while time.time() < end:
            try:
                p = sock.recv(256)
            except socket.timeout:
                continue
            # Ethernet (14) + ARP: op at 20-21, sender mac 22-27, sender ip 28-31, target ip 38-41
            if len(p) >= 42 and p[20:22] == b"\x00\x01" and p[38:42] == want:
                key = (p[22:28].hex(":"), socket.inet_ntoa(p[28:32]))
                counts[key] = counts.get(key, 0) + 1
    finally:
        sock.close()
    return counts


def _usb_device_dir():
    """sysfs dir of the hotspot's USB device (e.g. .../1-1.2.4), or None.
    The netdev's `device` link is the USB interface (1-1.2.4:1.0) for some
    drivers and the device itself (1-1.2.4) for others (brcmfmac): never take
    the parent blindly, that's the hub and resetting it would also drop the
    uplink radio and the data stick."""
    d = os.path.realpath(f"/sys/class/net/{IFACE}/device")
    if ":" in os.path.basename(d):  # interface -> its device
        d = os.path.dirname(d)
    try:
        with open(os.path.join(d, "bDeviceClass")) as f:
            if f.read().strip() == "09":  # USB hub: never
                return None
        with open(os.path.join(d, "idVendor")) as f:
            f.read()
    except OSError:
        return None
    return d


def restart_hotspot():
    _run(["systemctl", "stop", "hostapd"])
    usb = _usb_device_dir()
    if usb and os.path.exists(os.path.join(usb, "authorized")):
        print(f"resetting USB adapter {os.path.basename(usb)}", flush=True)
        for value, pause in (("0", 3), ("1", 0)):
            with open(os.path.join(usb, "authorized"), "w") as f:
                f.write(value)
            time.sleep(pause)
        for _ in range(20):  # driver reload + rename to wlap0 by the .link file
            if os.path.exists(f"/sys/class/net/{IFACE}"):
                break
            time.sleep(1)
    _run(["systemctl", "restart", "greenpi-ap-ip.service"])
    _run(["systemctl", "start", "hostapd"])
    time.sleep(3)
    _run(["systemctl", "restart", "dnsmasq"])


def main():
    if _run(["systemctl", "is-active", "--quiet", "hostapd"]).returncode != 0:
        return 0  # stopped on purpose or failing: systemd's Restart= handles hostapd itself
    try:
        with open(STATE) as f:
            state = json.load(f)
    except (OSError, ValueError):
        state = {}
    stations = parse_station_dump(_run(["iw", "dev", IFACE, "station", "dump"]).stdout)
    asks = listen_arp() if stations else {}
    try:
        with open(LEASES) as f:
            leases = parse_leases(f.read())
    except OSError:
        leases = {}
    action, reason, state = decide(stations, asks, probe_arp, state, time.time(), leases)
    if reason:
        print(reason, flush=True)
    if action == "restart":
        print("restarting the hotspot (USB reset + hostapd + dnsmasq)", flush=True)
        restart_hotspot()
    tmp = STATE + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE)
    return 0


if __name__ == "__main__":
    sys.exit(main())
