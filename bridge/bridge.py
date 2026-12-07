#!/usr/bin/env python3
"""BleBoo home bridge: connects OUT to the BleBoo cloud, receives commands, drives the devices on your LAN/BLE.
Run it on any always-on machine at home (Mac, Raspberry Pi, server).

  pip install aiohttp          (BLE driver also needs: pip install bleak)
  export BLEBOO_URL=ws://YOUR-SERVER:8103/ws/agent     (wss://... behind HTTPS)
  export BLEBOO_TOKEN=bb_...                            (your user token from the server)
  python3 bridge.py                      # uses devices.json next to this file

devices.json:  [{"id":"lamp1","kind":"lamp","name":"Desk lamp","driver":"mock"}, ...]
Drivers are classes in drivers.py (mock, http, exec, ble stub). Add your own: subclass Driver, implement apply()."""
import asyncio, json, os, sys, time
from pathlib import Path
import aiohttp
from drivers import make_driver

URL = os.environ.get("BLEBOO_URL", "ws://localhost:8103/ws/agent")
TOKEN = os.environ.get("BLEBOO_TOKEN", "")
CFG = Path(os.environ.get("BLEBOO_DEVICES", Path(__file__).with_name("devices.json")))


async def run_once(devs: dict) -> None:
    async with aiohttp.ClientSession() as s:
        async with s.ws_connect(URL, headers={"Authorization": f"Bearer {TOKEN}"}, heartbeat=25, max_msg_size=64 * 1024) as ws:
            print("connected to", URL, flush=True)
            await ws.send_json({"type": "hello", "devices": [{"id": i, "kind": d.kind, "name": d.name} for i, d in devs.items()]})
            for i, d in devs.items():                        # publish what each device currently reports
                st = await d.read()
                if st:
                    await ws.send_json({"type": "state", "id": i, "kind": d.kind, "state": st})
            async for m in ws:
                if m.type != aiohttp.WSMsgType.TEXT:
                    continue
                msg = json.loads(m.data)
                if msg.get("type") != "command":
                    continue
                d = devs.get(msg["id"])
                if not d:
                    await ws.send_json({"type": "ack", "req": msg["req"], "id": msg["id"], "ok": False, "error": "unknown_device"})
                    continue
                try:
                    state = await asyncio.wait_for(d.apply(msg["command"]), 5)
                    await ws.send_json({"type": "ack", "req": msg["req"], "id": msg["id"], "ok": True, "state": state})
                except Exception as e:                       # report, never crash the bridge
                    await ws.send_json({"type": "ack", "req": msg["req"], "id": msg["id"], "ok": False, "error": f"{type(e).__name__}: {e}"[:200]})


async def main() -> None:
    if not TOKEN:
        sys.exit("Set BLEBOO_TOKEN (your user token from the server)")
    devs = {c["id"]: make_driver(c) for c in json.loads(CFG.read_text())}
    delay = 1
    while True:
        t = time.time()
        try:
            await run_once(devs)
        except Exception as e:
            print("disconnected:", e, flush=True)
        delay = 1 if time.time() - t > 60 else min(delay * 2, 30)
        await asyncio.sleep(delay)


if __name__ == "__main__":
    asyncio.run(main())
