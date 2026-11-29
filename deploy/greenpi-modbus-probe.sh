#!/bin/sh
# On the Pi (installed as /usr/local/sbin/greenpi-modbus-probe by install.sh):
# look for the solar charge controller on the USB-RS485 adapter and save what
# it says under /srv/greenpi-data/surveys/ (onsite-update brings it home).
#   From the laptop on site:  ssh admin@10.42.0.1 greenpi-modbus-probe
set -e
cd /home/admin/greenpi
set -a
eval "$(sudo cat /etc/greenpi/greenpi.env)"
set +a
exec venv/bin/python manage.py modbus_probe "$@"
