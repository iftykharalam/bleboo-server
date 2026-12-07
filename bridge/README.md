# BleBoo home bridge
Runs at home (Mac, Raspberry Pi, any always-on machine), connects OUT to your BleBoo server — no port forwarding.

    pip install aiohttp            # + bleak for BLE devices
    export BLEBOO_URL=ws://YOUR-SERVER:8103/ws/agent
    export BLEBOO_TOKEN=bb_...      # a user token from your server
    python3 bridge.py

Edit `devices.json` (one entry per device: `id`, `kind`, `name`, `driver`). Drivers (in `drivers.py`): `mock` (prints), `http` (POSTs the command to a URL), `exec` (runs your own script with the command JSON on stdin), `ble` (template — fill in your device's packet format). Write your own by subclassing `Driver`. The bridge reconnects by itself.
