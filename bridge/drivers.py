"""Device drivers for the BleBoo bridge. A command is a dict like {power, brightness(0-100), rgb:[r,g,b], effect, speed}.
apply() performs it and returns the new state (dict); read() returns the current state or None."""
import asyncio, json, urllib.request


class Driver:
    def __init__(self, cfg: dict):
        self.cfg, self.kind, self.name = cfg, cfg.get("kind", "lamp"), cfg.get("name", cfg["id"])
        self.state: dict = {}

    async def read(self):
        return self.state or None

    async def apply(self, cmd: dict) -> dict:
        raise NotImplementedError


class Mock(Driver):
    """Just remembers and prints. Use it to test the cloud path."""
    async def apply(self, cmd):
        self.state.update(cmd)
        print("MOCK", self.cfg["id"], cmd, flush=True)
        return dict(self.state)


class Http(Driver):
    """POST the command as JSON to cfg['url'] (a device or your own LAN script). The JSON answer (if a dict) becomes the state."""
    async def apply(self, cmd):
        def go():
            req = urllib.request.Request(self.cfg["url"], json.dumps(cmd).encode(), {"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=4) as r:
                b = r.read()
            try:
                j = json.loads(b)
                return j if isinstance(j, dict) else {}
            except ValueError:
                return {}
        got = await asyncio.get_running_loop().run_in_executor(None, go)
        self.state.update(cmd)
        self.state.update(got)
        return dict(self.state)


class Exec(Driver):
    """Run cfg['cmd'] (a list) with the command JSON on stdin; stdout JSON (dict) is merged into the state. Use this to call your existing own control script."""
    async def apply(self, cmd):
        p = await asyncio.create_subprocess_exec(*self.cfg["cmd"], stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE)
        out, _ = await p.communicate(json.dumps(cmd).encode())
        if p.returncode:
            raise RuntimeError(f"exit {p.returncode}")
        self.state.update(cmd)
        try:
            j = json.loads(out or b"{}")
            if isinstance(j, dict):
                self.state.update(j)
        except ValueError:
            pass
        return dict(self.state)


class Ble(Driver):
    """A lamp over BLE: fill in write_packet() with your lamp's GATT protocol (uses `bleak`)."""
    def packet(self, cmd: dict) -> bytes:
        raise NotImplementedError("put the lamp BLE packet encoding here")

    async def apply(self, cmd):
        from bleak import BleakClient
        async with BleakClient(self.cfg["address"]) as c:
            await c.write_gatt_char(self.cfg["characteristic"], self.packet(cmd), response=False)
        self.state.update(cmd)
        return dict(self.state)


DRIVERS = {"mock": Mock, "http": Http, "exec": Exec, "ble": Ble}


def make_driver(cfg: dict) -> Driver:
    return DRIVERS[cfg.get("driver", "mock")](cfg)
