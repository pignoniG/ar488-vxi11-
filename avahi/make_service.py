"""Fill avahi/ar488-vxi11.service.in from the gateway's config: web port (or no
web services when the page is off), version and host name. Prints the result.

    python3 avahi/make_service.py /etc/ar488-vxi11.toml > ar488-vxi11.service
"""
import os
import re
import sys
import tomllib
from xml.sax.saxutils import escape

HERE = os.path.dirname(os.path.abspath(__file__))
cfg_path = sys.argv[1] if len(sys.argv) > 1 else "/etc/ar488-vxi11.toml"
try:
    with open(cfg_path, "rb") as f:
        web = tomllib.load(f).get("web", {})
except (OSError, tomllib.TOMLDecodeError):
    web = {}
with open(os.path.join(os.path.dirname(HERE), "ar488_vxi11.py")) as f:
    version = re.search(r'^VERSION = "([^"]+)"', f.read(), re.M).group(1)
host = escape(os.uname().nodename)
web_xml = ""
if web.get("enabled", True):
    port = int(web.get("port", 8080))
    web_xml = f"""  <service>
    <type>_lxi._tcp</type>
    <port>{port}</port>
    <txt-record>Manufacturer=AR488-VXI11</txt-record>
    <txt-record>Model=GPIB gateway</txt-record>
    <txt-record>SerialNumber={host}</txt-record>
    <txt-record>FirmwareVersion={escape(version)}</txt-record>
  </service>
  <service>
    <type>_http._tcp</type>
    <port>{port}</port>
    <txt-record>path=/</txt-record>
  </service>
"""
with open(os.path.join(HERE, "ar488-vxi11.service.in")) as f:
    sys.stdout.write(f.read().replace("@WEB@", web_xml))
