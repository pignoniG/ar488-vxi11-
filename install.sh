#!/bin/sh
# Install / update the AR488 VXI-11 gateway as a systemd service.
#
# Jobs that run scripts need pymeasure; it goes into its own virtualenv in
# /opt/ar488-vxi11/venv. PYMEASURE overrides where it comes from (a pip
# requirement: a git URL, a local checkout, or plain "pymeasure" from PyPI).
# SKIP_VENV=1 leaves an existing virtualenv alone.
set -e
cd "$(dirname "$0")"
PYMEASURE="${PYMEASURE:-pymeasure @ git+https://github.com/pignoniG/pymeasure.git@gpibpi}"
sudo apt-get install -y rpcbind python3-serial python3-venv git
id ar488gw >/dev/null 2>&1 || sudo useradd --system --no-create-home --shell /usr/sbin/nologin -G dialout ar488gw
sudo mkdir -p /opt/ar488-vxi11
sudo rm -rf /opt/ar488-vxi11/vxi11_server /opt/ar488-vxi11/web /opt/ar488-vxi11/scripts
sudo cp -r ar488_vxi11.py webui.py jobs.py jobrunner.py gwjob.py vxi11_server web scripts README.md /opt/ar488-vxi11/
if [ -z "$SKIP_VENV" ] || [ ! -x /opt/ar488-vxi11/venv/bin/python ]; then
    [ -x /opt/ar488-vxi11/venv/bin/python ] || sudo python3 -m venv /opt/ar488-vxi11/venv
    sudo /opt/ar488-vxi11/venv/bin/pip install -q --upgrade pip
    sudo /opt/ar488-vxi11/venv/bin/pip install -q --upgrade "$PYMEASURE" pyvisa-py
fi
[ -f /etc/ar488-vxi11.toml ] || sudo cp ar488-vxi11.toml /etc/ar488-vxi11.toml
sudo cp ar488-vxi11.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now rpcbind.socket rpcbind
sudo systemctl enable ar488-vxi11
sudo systemctl restart ar488-vxi11
sleep 6
systemctl --no-pager status ar488-vxi11 | head -20
rpcinfo -p | grep -E '395183|395184' || echo "WARNING: VXI-11 service not registered with rpcbind"
echo "Web interface: http://$(hostname).local:8080/"
