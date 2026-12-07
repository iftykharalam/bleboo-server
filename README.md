# BleBoo Server

A small, self-hosted server for [BleBoo](https://github.com/iftykharalam/bleboo-open): control your smart-home gear (lamps, LED strips, lights, anything) from your phone **even when you're away from home**, and keep your device library in sync across iPhone, iPad and Mac.

Your devices stay on your home network. A tiny **bridge** at home connects *out* to your server (no port forwarding), receives commands, and talks to the devices over LAN / BLE / HTTP. You run the server yourself; nobody else's server is involved.

```
BleBoo app  ──HTTPS/WS──>  BleBoo Server  <──WS (outbound)──  Bridge at home ──> your devices
```

## Plug and play

```bash
git clone https://github.com/iftykharalam/bleboo-server && cd bleboo-server
docker compose up -d
docker compose logs bleboo      # prints your admin token once: bb_...
```

That's it: the database, the encryption key and an `admin` user are created on first start. Server on `http://YOUR-SERVER:8103`. Put it behind HTTPS (Caddy, nginx, Cloudflare Tunnel, Tailscale...) before using it away from home.

Add more people (each gets their own devices and sync data):

```bash
docker compose exec bleboo python /app/app.py adduser alice     # prints alice's token
```
Tokens are shown once; only their hash is stored.

## Run the bridge at home

```bash
cd bridge && pip install aiohttp
export BLEBOO_URL=ws://YOUR-SERVER:8103/ws/agent   # wss:// behind HTTPS
export BLEBOO_TOKEN=bb_...
python3 bridge.py
```
Edit `bridge/devices.json` and pick a driver per device (`mock`, `http`, `exec`, `ble` template, or write your own, see `bridge/drivers.py`).

## API (all need `Authorization: Bearer <token>`, except `/health`)

| | |
|---|---|
| `GET /health` | status |
| `GET /api/whoami` | `{user, online}` (online = your bridge is connected) |
| `GET /api/devices` | your devices with state |
| `PUT /api/devices/{id}` | `{kind, name}` register/rename |
| `GET /api/{kind}/{id}/state` | `{state, online, updated, pending}` |
| `POST /api/{kind}/{id}/command` | any JSON object, relayed to the bridge as is (e.g. `{"power":true,"brightness":60,"rgb":[255,120,0]}`; optional `"fields":{str:str}`, max 16 keys). `200` ack, `202` queued while the bridge is offline (replayed on reconnect), `502`/`504` errors. `?wait=0` = fire and forget |
| `GET /api/sync`, `PUT /api/sync` | one JSON document per user (max 512 KB), encrypted at rest with AES-256-GCM. `PUT {base_rev, data}`; `409` + the current doc on conflict |
| `WS /ws/app` | live `{"type":"state"}` and `{"type":"sync","rev"}` pushes (auth header, or first frame `{"auth":"Bearer ..."}`) |
| `WS /ws/agent` | the bridge: sends `hello`, `state`, `ack`; receives `command` |

`kind` is any word (`lamp`, `strip`, `light`, `tuya`, ...). Rate limiting and failed-login throttling are built in; plain `http` via a proxy that sets `X-Forwarded-Proto: http` is refused.

## Security notes
- Run it behind HTTPS if it is reachable from the internet. Anyone with a token controls that user's devices.
- The sync document can contain device keys: it is encrypted at rest, but whoever has the data volume *and* `sync.key` can read it. Back both up together, keep them private.

## License
MIT. See [LICENSE](LICENSE).
