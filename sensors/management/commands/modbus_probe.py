import json
import time

from django.conf import settings
from django.core.management.base import BaseCommand

from sensors.modbus_probe import default_port, probe, serial_reader


class Command(BaseCommand):
    help = ("Look for the solar charge controller on the USB-RS485 adapter (any common "
            "brand/baud/id) and save everything it says to DATA_DIR/surveys/modbus-*.json "
            "(brought home by onsite-update). On the Pi: greenpi-modbus-probe")

    def add_arguments(self, parser):
        parser.add_argument("--port", help="serial port (default: the USB-RS485 adapter)")
        parser.add_argument("--rounds", type=int, default=3)

    def handle(self, *args, port=None, rounds=3, **opts):
        port = port or default_port()
        if not port:
            self.stderr.write("No USB serial adapter found (is the RS485 dongle plugged in?).")
            return
        self.stdout.write(f"Probing {port} for a Modbus charge controller (about 20 s if nothing answers) ...")
        result = probe(serial_reader(port), rounds=rounds, log=self.stdout.write)
        result.update({"port": port, "when": time.strftime("%Y-%m-%d %H:%M:%S %Z")})

        out_dir = settings.DATA_DIR / "surveys"
        out_dir.mkdir(parents=True, exist_ok=True)
        path = out_dir / time.strftime("modbus-%Y%m%d-%H%M%S.json")
        path.write_text(json.dumps(result, indent=1))

        if result["found"]:
            f = result["found"]
            self.stdout.write(self.style.SUCCESS(f"Found it: {f['baud']} baud, device id {f['slave']}."))
            for k, v in result.get("decoded", {}).items():
                self.stdout.write(f"  {k}: {v}")
            self.stdout.write("Check those against the controller's own display. Raw readings saved to:")
        else:
            self.stdout.write(self.style.WARNING(
                f"No answer after {result['attempts']} tries. Check: controller powered on; "
                "A and B wires (swap them and try again); ground; the RJ45 pinout from its manual."))
            self.stdout.write("Saved the attempt anyway:")
        self.stdout.write(f"  {path}")
