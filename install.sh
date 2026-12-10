#!/bin/sh
# Install / update the AR488 VXI-11 gateway as a systemd service.
#
# Jobs that run scripts need pymeasure; it goes into its own virtualenv in
# /opt/ar488-vxi11/venv. PYMEASURE overrides where it comes from (a pip
# requirement: a git URL, a local checkout, or plain "pymeasure" from PyPI).
# SKIP_VENV=1 leaves an existing virtualenv alone. NO_MDNS=1 doesn't announce
# the gateway by mDNS (and removes an earlier announcement).
set -e
cd "$(dirname "$0")"
PYMEASURE="${PYMEASURE:-pymeasure @ git+https://github.com/pignoniG/pymeasure.git@gpibpi}"
sudo apt-get install -y rpcbind python3-serial python3-venv python3-numpy git
id ar488gw >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin -G dialout ar488gw
sudo mkdir -p /opt/ar488-vxi11
sudo rm -rf /opt/ar488-vxi11/vxi11_server /opt/ar488-vxi11/web /opt/ar488-vxi11/scripts
sudo cp -r ar488_vxi11.py webui.py jobs.py series.py datasets.py jobrunner.py gwjob.py vxi11_server web scripts README.md /opt/ar488-vxi11/
if [ -z "$SKIP_VENV" ] || [ ! -x /opt/ar488-vxi11/venv/bin/python ]; then
    [ -x /opt/ar488-vxi11/venv/bin/python ] || sudo python3 -m venv /opt/ar488-vxi11/venv
    sudo /opt/ar488-vxi11/venv/bin/pip install -q --upgrade pip
    sudo /opt/ar488-vxi11/venv/bin/pip install -q --upgrade "$PYMEASURE" pyvisa-py
fi
[ -f /etc/ar488-vxi11.toml ] || sudo cp ar488-vxi11.toml /etc/ar488-vxi11.toml
# announce the gateway on the LAN (mDNS/DNS-SD); avahi-daemon picks the file up itself
if [ -n "$NO_MDNS" ]; then
    sudo rm -f /etc/avahi/services/ar488-vxi11.service
elif [ -d /etc/avahi/services ]; then
    # complete file first, then one rename: avahi reloads on any change in that folder
    python3 avahi/make_service.py /etc/ar488-vxi11.toml > /tmp/ar488-vxi11.avahi.$$
    sudo install -o root -g root -m 644 /tmp/ar488-vxi11.avahi.$$ /etc/avahi/ar488-vxi11.service.new
    rm -f /tmp/ar488-vxi11.avahi.$$
    sudo mv /etc/avahi/ar488-vxi11.service.new /etc/avahi/services/ar488-vxi11.service
    sudo systemctl reload avahi-daemon 2>/dev/null || true
else
    echo "avahi-daemon isn't installed: the gateway won't be announced by mDNS"
fi
sudo cp ar488-vxi11.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rpcbind.socket rpcbind
sudo systemctl enable ar488-vxi11
sudo systemctl restart ar488-vxi11
sleep 6
systemctl --no-pager status ar488-vxi11 | head -20
rpcinfo -p | grep -E '395183|395184' || echo "WARNING: VXI-11 service not registered with rpcbind"
echo "Web interface: http://$(hostname).local:8080/"
