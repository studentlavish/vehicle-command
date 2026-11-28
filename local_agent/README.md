# Vashu Local Camera Agent (Windows)

Runs on the showroom PC. Reads local cameras (USB / HTTP MJPEG / RTSP / MediaMTX)
and pushes JPEG frames outbound over a secure WebSocket to the Vashu cloud
backend so cameras on private IPs (10.x, 192.168.x, 172.16.x) can be viewed on
the deployed dashboard.

```
Camera → Local Agent → outbound WSS → Vashu Cloud → CameraManager → CameraGrid
```

## Install (Windows 10 / 11)

Needs **64-bit Python 3.10–3.13** (3.12 recommended, from python.org — tick
*Add python.exe to PATH*) and about 2 GB of free disk space.

```bat
install_agent.bat
```

The installer creates `.venv`, installs the agent packages, copies
`.env.example` → `.env` if missing, and then runs `install_ocr.bat`, which
installs the offline plate-recognition models (a large download; re-running
either script is safe).

Edit `.env` and set at minimum:

```
VASHU_AGENT_WS_URL=wss://<your dashboard domain>/api/agent/ws
VASHU_AGENT_ID=showroom-pc-01
VASHU_AGENT_SECRET=<the secret shown when you registered the agent>
ENABLE_LOCAL_DETECTION=true
```

Cameras are not set in `.env`. Add them on the portal's **Cameras** page
(Add camera → the camera's address on the showroom network), then switch on
**Use for records** and pick this agent. The server can't reach showroom
cameras, so it never opens them itself: this agent connects to the camera,
reports every few seconds whether it works, reads plates, and sends the live
view while someone watches it. It stops when the switch is turned off.

## Start

```bat
start_agent.bat
```

## Self-test

```bat
start_agent.bat --test
```

Runs 7 checks: camera open, frame capture, JPEG encode, cloud WSS, auth, heartbeat, frame transmit.

## Camera source formats

| Type            | Example                                                            |
|-----------------|--------------------------------------------------------------------|
| USB webcam      | `0` / `1` / `usb:0`                                                |
| HTTP MJPEG      | `http://10.94.184.228:8080/video` (Android IP Webcam)              |
| RTSP camera     | `rtsp://user:pass@192.168.1.10:554/Streaming/Channels/101`         |
| RTSP NVR/DVR    | same as RTSP                                                       |
| MediaMTX RTSP   | `rtsp://127.0.0.1:8554/phone`                                      |

RTSP credentials stay only in `.env` on this PC — never sent to the frontend.

## Run as a Windows service (recommended for production)

Download [NSSM](https://nssm.cc), put `nssm.exe` next to this file, then from an
**Administrator** command prompt:

```bat
install_service.bat           :: install + start "VashuCameraAgent"
install_service.bat remove    :: stop + uninstall
```

The service starts at boot and restarts itself 10 s after any crash. Put the PC
on a UPS and wired Ethernet.

## Agent ID and secret

Register the agent in the dashboard (**Cameras → Camera agents → Register
agent**). Copy the ID and the secret shown once into `.env`
(`VASHU_AGENT_ID`, `VASHU_AGENT_SECRET`). Unregistered IDs or a wrong secret are
rejected (WS close code 4401). The credentials are sent in request headers,
never in the URL.

## No detection is lost

Every plate detection is written to `data/outbox.sqlite3` first and removed
only when the server confirms it. If the internet or the server is down, the
agent keeps the detections and sends them, oldest first, when it reconnects —
with the time the car was actually seen. The server ignores re-sends it has
already processed, so a car is never recorded twice. The outbox depth is sent in
every heartbeat (dashboard → Camera agents).

## Detection speed

Detection reads the same frames as the live stream (no second camera
connection) at up to `DETECTION_FPS` (default 5) frames per second per camera.
The models run in a background thread, so streaming never stalls; on a slow PC
the rate drops on its own. While the gate is empty and nothing moves, the models
are skipped (`MOTION_THRESHOLD`, checked at least every `IDLE_CHECK_SECONDS`).
Every plate in view is tracked separately, so two cars at once are both read.

## Live Monitoring flow

When someone opens a camera on the Live Monitoring page, the server tells this
agent (`live_view`), and the agent sends that camera's picture at up to
`LIVE_VIEW_FPS` (default 5) frames a second, scaled to `LIVE_VIEW_WIDTH`
(default 960 px). When nobody watches, no video is sent — only the camera
status every 5 s and the plate detections — so the showroom's upload stays
free. Plates are always read from the full capture (`FRAME_WIDTH`×`FRAME_HEIGHT`).

## Logs

`logs/agent.log` — rotates at 5 MB, keeps 5 files. Sensitive fields (RTSP credentials, agent
secret) are never logged.

## Troubleshooting

| Symptom                                | Fix                                                              |
|----------------------------------------|------------------------------------------------------------------|
| `unauthorized` on connect              | `VASHU_AGENT_SECRET` mismatch — check both sides                 |
| Camera not opening                     | Verify the camera URL (Cameras page) in a browser / VLC first    |
| Agent reads no camera                  | Cameras page: **Use for records** on and this agent picked. `logs\agent.log` should show `[CAMERAS] start <id>` |
| Camera shows offline on the portal     | This PC can't open the camera URL: open it in a browser / VLC **on this PC**, and check the PC is on the camera's network |
| Live view but no plates read           | `ENABLE_LOCAL_DETECTION=true` in `.env`, and the OCR models installed (`install_ocr.bat`) |
| Reconnect loop every 5-30 s            | Cloud backend or laptop internet down — agent will recover       |
| High CPU                               | Lower `AGENT_FPS` / `FRAME_WIDTH` / `FRAME_HEIGHT` / `JPEG_QUALITY` |


## Number-plate recognition (free, offline)

```bash
install_ocr.bat                           # Windows (install_agent.bat already runs it)
./install_ocr.sh                          # macOS / Linux — one time, installs everything below
```

| Stage | Engine | Licence | Cost |
|-------|--------|---------|------|
| Find the plate | open-image-models YOLOv9 plate detector | MIT | Free |
| Read the plate | fast-plate-ocr global model (~25 ms) | MIT | Free |
| Second opinion when unsure | **Awiros ANPR-OCR** (trained on Indian plates; slower, 0.5–4 s on CPU) | Apache-2.0 | Free |
| Last resort | EasyOCR (optional, not installed by default) | Apache-2.0 | Free |

Each read is format-checked (Indian state codes, BH series, O→0 / I→1 fixes),
voted across several frames, and sent with a confidence. Uncertain reads go to
**Plate Review** in the dashboard instead of being saved automatically.

Measure accuracy on your own camera images (name each file after its plate,
e.g. `KA05MG9999.jpg`):

```bash
.venv/bin/python benchmark_ocr.py ~/Desktop/plate-photos
```

To make Awiros read every plate instead, set `OCR_ENGINE=awiros` in `.env` —
compare both with `benchmark_ocr.py` on your own photos first.
