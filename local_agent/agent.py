"""Vashu Local Camera Agent — Windows edition.

Runs on the showroom PC. Keeps one outbound WSS connection to the Vashu
backend. Its cameras are the portal cameras with "Use for records" switched on
for this agent; the server can't reach them (they are on the showroom network),
so this agent is the only thing that opens them. For each camera it
  * reports every few seconds whether the camera works (camera_status),
  * streams the live picture while someone watches it (the server's live_view),
  * with ENABLE_LOCAL_DETECTION=true reads number plates locally and delivers
    each detection through a durable outbox (see outbox.py).
"""
from __future__ import annotations

import argparse
import asyncio
import logging
import logging.handlers
import os
import platform
import socket
import sys
import time
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from config import AgentConfig, CameraSpec
from camera import CameraCapture
from connection import CloudConnection, pack_binary_frame
from edge import Delivery, FrameBuffer, MotionGate, crop_roi
from outbox import Outbox

AGENT_VERSION = "1.4.0"
log = logging.getLogger("vashu_agent")

# How often each camera's status goes to the server, and how old the last frame
# may be for the camera to still count as working.
CAMERA_STATUS_SECONDS = float(os.environ.get("CAMERA_STATUS_SECONDS", "5"))
CAMERA_STALE_SECONDS = float(os.environ.get("CAMERA_STALE_SECONDS", "10"))


def setup_logging() -> None:
    """Console + rotating file (5 × 5 MB) in local_agent/logs/agent.log."""
    log_dir = Path(os.environ.get("AGENT_LOG_DIR", "") or Path(__file__).resolve().parent / "logs")
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s :: %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(log_dir / "agent.log", maxBytes=5 * 1024 * 1024,
                                                 backupCount=5, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ],
    )
    dsn = os.environ.get("SENTRY_DSN", "").strip()
    if dsn:  # optional error tracking
        try:
            import sentry_sdk
            sentry_sdk.init(dsn=dsn, environment=os.environ.get("SENTRY_ENVIRONMENT", "showroom"),
                            traces_sample_rate=0.0, send_default_pii=False)
        except ImportError:
            log.warning("SENTRY_DSN is set but sentry-sdk is not installed")


async def _capture_camera(spec: CameraSpec, stop_evt: asyncio.Event, frames: FrameBuffer,
                          on_change=None) -> None:
    """Capture → shared FrameBuffer, read by plate detection and by the live stream.
    on_change(camera_id, online) is called whenever the camera starts or stops working."""
    cam = CameraCapture(spec.source, width=spec.width, height=spec.height, target_fps=spec.fps)
    interval = 1.0 / max(1, spec.fps)
    last_status: Optional[str] = None
    try:
        while not stop_evt.is_set():
            t0 = time.time()
            frame = None
            try:
                frame = await asyncio.to_thread(cam.grab_frame)
            except Exception as e:
                log.warning("[CAMERA] %s grab error: %s", spec.id, e)

            if frame is not None:
                frames.put(spec.id, frame, time.time())
                if last_status != "online":
                    log.info("[CAMERA] %s online", spec.id)
                    last_status = "online"
                    if on_change:
                        on_change(spec.id, True)
            else:
                if last_status != "offline":
                    log.warning("[CAMERA] %s offline (capture failed) — retrying", spec.id)
                    last_status = "offline"
                    if on_change:
                        on_change(spec.id, False)
                await asyncio.sleep(1.0)

            delay = interval - (time.time() - t0)
            if delay > 0:
                await asyncio.sleep(delay)
    finally:
        await asyncio.to_thread(cam.release)


def _encode_jpeg(frame, quality: int, max_width: int = 0) -> Optional[bytes]:
    import cv2
    h, w = frame.shape[:2]
    if max_width and w > max_width:
        frame = cv2.resize(frame, (max_width, max(1, round(h * max_width / w))), interpolation=cv2.INTER_AREA)
    ok, buf = cv2.imencode(".jpg", frame, [int(cv2.IMWRITE_JPEG_QUALITY), int(quality)])
    return bytes(buf) if ok else None


async def _stream_camera(spec: CameraSpec, frames: FrameBuffer, conn: CloudConnection,
                         stop_evt: asyncio.Event, live: set) -> None:
    """Send this camera's picture to the server while someone watches it
    (at most spec.live_fps, scaled down to spec.live_width).

    `live` holds the camera ids the server asked for (live_view). Nobody watching
    → nothing is sent, which keeps the showroom's upload free for detections.
    """
    interval = 1.0 / max(1, min(spec.fps, spec.live_fps))
    last_seq, sent = 0, 0
    while not stop_evt.is_set():
        if spec.id not in live or not conn.connected:
            await asyncio.sleep(0.25)
            continue
        t0 = time.time()
        latest = frames.get(spec.id)
        if latest and latest[0] != last_seq:
            last_seq, frame, ts = latest
            try:
                jpeg = await asyncio.to_thread(_encode_jpeg, frame, spec.jpeg_quality, spec.live_width)
            except Exception as e:
                log.warning("[STREAM] %s encode error: %s", spec.id, e)
                jpeg = None
            if jpeg:
                sent += 1
                header = {"type": "frame", "camera_id": spec.id, "name": spec.name, "seq": sent, "ts": ts}
                await conn.safe_send_binary(pack_binary_frame(header, jpeg))
                if sent == 1 or sent % 500 == 0:
                    log.info("[STREAM] %s live view: %d frames sent (%d KB each)", spec.id, sent, len(jpeg) // 1024)
        delay = interval - (time.time() - t0)
        await asyncio.sleep(delay if delay > 0 else 0.005)


class CameraSupervisor:
    """Runs capture, live stream and (if enabled) detection for the cameras the
    portal assigns to this agent.

    The server sends the full list on every (re)connect and whenever it changes
    (toggle switched, URL edited, camera removed). Cameras keep running while the
    agent is disconnected; detections wait in the outbox.
    """

    def __init__(self, cfg: AgentConfig, frames: FrameBuffer, detector, delivery: Optional[Delivery],
                 health: dict, stop_evt: asyncio.Event, conn: Optional[CloudConnection] = None) -> None:
        self.cfg, self.frames, self.detector, self.delivery = cfg, frames, detector, delivery
        self.health, self.stop_evt, self.conn = health, stop_evt, conn
        self.live: set = set()  # camera ids someone is watching (server's live_view)
        self.camera_up: Dict[str, bool] = {}  # last capture result per camera
        self.changed = asyncio.Event()  # a camera started/stopped working → report now
        self._running: Dict[str, Tuple[CameraSpec, asyncio.Event, List[asyncio.Task]]] = {}

    def _camera_changed(self, camera_id: str, online: bool) -> None:
        self.camera_up[camera_id] = online
        self.changed.set()

    @property
    def camera_ids(self) -> List[str]:
        return sorted(self._running)

    def apply(self, items: list) -> None:
        wanted: Dict[str, CameraSpec] = {}
        for it in items:
            try:
                spec = self.cfg.camera_spec(it)
            except Exception as e:
                log.warning("[CAMERAS] ignoring bad assignment %r: %s", {k: v for k, v in it.items() if k != "source"}, e)
                continue
            wanted[spec.id] = spec
        for cid in list(self._running):
            spec = self._running[cid][0]
            new = wanted.get(cid)
            if new is None or (new.source, new.roi) != (spec.source, spec.roi):
                self._stop(cid)
        for cid, spec in wanted.items():
            if cid in self._running:
                self._running[cid] = (spec, *self._running[cid][1:])  # name change only
            else:
                self._start(spec)
        log.info("[CAMERAS] using %d camera(s) from the portal: %s", len(self._running),
                 ", ".join(self.camera_ids) or "none")

    def set_live(self, camera_ids: list) -> None:
        wanted = {str(c).strip().upper() for c in camera_ids or [] if c}
        if wanted != self.live:
            log.info("[STREAM] live view requested for: %s", ", ".join(sorted(wanted)) or "none")
        self.live.clear()
        self.live.update(wanted)

    def status_messages(self, now: Optional[float] = None) -> List[dict]:
        """One camera_status per running camera: online if it delivered a frame recently."""
        now = time.time() if now is None else now
        out = []
        for cid, (spec, _, _) in sorted(self._running.items()):
            latest = self.frames.get(cid)
            if self.camera_up.get(cid, True) and latest and now - latest[2] <= CAMERA_STALE_SECONDS:
                out.append({"type": "camera_status", "camera_id": cid, "name": spec.name, "status": "online"})
            else:
                out.append({"type": "camera_status", "camera_id": cid, "name": spec.name, "status": "offline",
                            "error": "The camera agent can't get a picture from this camera — check its URL "
                                     "and that the agent PC is on the camera's network"})
        return out

    def _start(self, spec: CameraSpec) -> None:
        cam_stop = asyncio.Event()
        log.info("[CAMERAS] start %s (%s) source=%s @ %dx%d/%dfps roi=%s", spec.id, spec.name, _redact(spec.source),
                 spec.width, spec.height, spec.fps, spec.roi or "full frame")
        self.camera_up.pop(spec.id, None)
        tasks = [asyncio.create_task(_capture_camera(spec, cam_stop, self.frames, on_change=self._camera_changed))]
        if self.conn is not None:
            tasks.append(asyncio.create_task(_stream_camera(spec, self.frames, self.conn, cam_stop, self.live)))
        if self.detector is not None and self.delivery is not None:
            tasks.append(asyncio.create_task(_detect_camera(spec, self.frames, self.detector, self.delivery, cam_stop,
                                                            self.cfg.detection_fps, self.health)))
        self._running[spec.id] = (spec, cam_stop, tasks)

    def _stop(self, camera_id: str) -> None:
        _, cam_stop, _tasks = self._running.pop(camera_id)
        cam_stop.set()  # loops finish their current step and release the camera
        self.frames.drop(camera_id)
        self.camera_up.pop(camera_id, None)
        self.health.get("cameras", {}).pop(camera_id, None)
        log.info("[CAMERAS] stop %s", camera_id)

    async def run_until_stopped(self) -> None:
        await self.stop_evt.wait()
        for cid in list(self._running):
            tasks = self._running[cid][2]
            self._stop(cid)
            await asyncio.gather(*tasks, return_exceptions=True)


async def _detect_camera(spec: CameraSpec, frames: FrameBuffer, detector, delivery: Delivery,
                         stop_evt: asyncio.Event, fps: float, health: dict) -> None:
    """Run plate detection on the latest shared frame of `spec`, up to `fps` times a second.

    The models run in a worker thread so streaming and heartbeats never stall.
    Each final detection goes into the outbox first, then to the server.
    """
    interval = 1.0 / max(fps, 0.1)
    gate = MotionGate()
    # Same plate on the same camera within this window is not re-sent — a car
    # parked in view must not be reported again (the backend also enforces a
    # minimum visit time before an EXIT).
    repeat_window = float(os.environ.get("REPEAT_SUPPRESS_SECONDS", "120"))
    recent: dict = {}
    last_seq = 0
    cam_health = health.setdefault("cameras", {}).setdefault(spec.id, {})
    while not stop_evt.is_set():
        t0 = time.time()
        try:
            latest = frames.get(spec.id)
            if latest and latest[0] != last_seq:
                last_seq, frame, ts = latest
                frame = crop_roi(frame, spec.roi)  # search only the lane
                busy = detector.active_tracks(spec.id) > 0
                if gate.should_process(frame, ts, busy=busy):
                    dets = await asyncio.to_thread(detector.process_frame, frame, spec.id, ts)
                    cam_health["last_detect_ms"] = int((time.time() - t0) * 1000)
                    for det in dets:
                        now = time.time()
                        last = recent.get(det.plate) if det.plate else None  # "" = no-plate vehicle
                        if last and (now - last) < repeat_window:
                            log.info("[DETECTOR] %s suppressed repeat plate=%s (%.0fs ago)", spec.id, det.plate, now - last)
                            continue
                        event_id = delivery.enqueue(det, spec.id, spec.name)  # durable before anything else
                        recent[det.plate] = now
                        cam_health["last_plate_at"] = now
                        log.info("[PLATE] QUEUED event=%s plate=%s cam=%s conf=%s reads=%d support=%.2f",
                                 event_id[:8], det.plate, spec.id, det.confidence, det.reads, det.support)
                    for k in [k for k, t in recent.items() if time.time() - t > repeat_window]:
                        recent.pop(k, None)
            cam_health["fps"] = frames.fps(spec.id)
        except Exception as e:
            log.warning("[DETECTOR] %s error: %s", spec.id, e)
        delay = interval - (time.time() - t0)
        await asyncio.sleep(delay if delay > 0 else 0.01)  # CPU-bound → the rate drops on its own


async def _deliver_loop(conn: CloudConnection, delivery: Delivery, stop_evt: asyncio.Event) -> None:
    while not stop_evt.is_set():
        try:
            if conn.connected:
                await delivery.flush(conn)
        except Exception as e:
            log.warning("[OUTBOX] flush error: %s", e)
        await asyncio.sleep(1.0)


async def _camera_status_loop(conn: CloudConnection, supervisor: CameraSupervisor, stop_evt: asyncio.Event) -> None:
    """Tell the server which cameras work — every few seconds, and at once when one
    starts or stops working. The server can't check them itself."""
    while not stop_evt.is_set():
        if conn.connected:
            for msg in supervisor.status_messages():
                await conn.safe_send(msg)
        try:
            await asyncio.wait_for(supervisor.changed.wait(), timeout=CAMERA_STATUS_SECONDS)
        except asyncio.TimeoutError:
            pass
        supervisor.changed.clear()


async def _heartbeat_loop(conn: CloudConnection, stop_evt: asyncio.Event, health: dict,
                          delivery: Optional[Delivery], detector) -> None:
    while not stop_evt.is_set():
        if conn.connected:
            health["detector"] = "ready" if detector is not None else "off"
            if delivery is not None:
                health.update(delivery.health())
            health["version"] = AGENT_VERSION
            await conn.safe_send({"type": "heartbeat", "agent_id": conn.agent_id, "health": health})
            await conn.safe_send({"type": "ping", "ts": time.time()})
        await asyncio.sleep(10)


async def run(cfg: AgentConfig, test_mode: bool = False) -> int:
    log.info("[AGENT] starting version=%s agent_id=%s host=%s local_detection=%s",
             AGENT_VERSION, cfg.agent_id, socket.gethostname(), "ON" if cfg.enable_local_detection else "off")

    conn = CloudConnection(cfg.ws_url, cfg.agent_id, cfg.agent_secret)

    if test_mode:
        return await _test_mode(cfg, conn)

    stop_evt = asyncio.Event()
    frames = FrameBuffer()
    health: dict = {}

    detector = None
    delivery: Optional[Delivery] = None
    if cfg.enable_local_detection:
        try:
            from plate_detector import get_detector
            detector = get_detector()
        except Exception as e:
            log.warning("[DETECTOR] disabled — import failed: %s (run install_ocr.bat / install_ocr.sh)", e)
    if detector is not None:
        delivery = Delivery(Outbox(cfg.outbox_path))
        conn.on_message = delivery.handle
        conn.on_connect = delivery.on_reconnect
        log.info("[DETECTOR] local detection ENABLED at up to %.1f fps per camera; outbox=%s (%d pending)",
                 cfg.detection_fps, cfg.outbox_path, delivery.outbox.depth())
    else:
        log.warning("[DETECTOR] plate reading is OFF — cameras show their live view but no plates are read "
                    "(set ENABLE_LOCAL_DETECTION=true after installing the OCR models)")
    # Cameras always run: the live view and the camera status work even without plate reading.
    supervisor = CameraSupervisor(cfg, frames, detector, delivery, health, stop_evt, conn=conn)
    conn.on_assignments = supervisor.apply
    conn.on_live_view = supervisor.set_live
    log.info("[CAMERAS] waiting for camera assignments from the portal (Cameras page → \"Use for records\")")

    async def connection_loop():
        while not stop_evt.is_set():
            try:
                await conn.connect_and_run(hello_payload={
                    "type": "agent_register",
                    "agent_id": cfg.agent_id,
                    "hostname": socket.gethostname(),
                    "platform": platform.system().lower(),
                    "version": AGENT_VERSION,
                })
            except Exception as e:
                log.error("[ERROR] Connection failure: %s", e)
            if stop_evt.is_set():
                break
            wait = conn.next_backoff()
            log.info("[AGENT] reconnecting in %ds", wait)
            await asyncio.sleep(wait)

    tasks = [connection_loop(), _heartbeat_loop(conn, stop_evt, health, delivery, detector),
             supervisor.run_until_stopped(), _camera_status_loop(conn, supervisor, stop_evt)]
    if delivery is not None:
        tasks.append(_deliver_loop(conn, delivery, stop_evt))

    try:
        await asyncio.gather(*tasks)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        stop_evt.set()
        await conn.close()
        if delivery is not None:
            delivery.outbox.close()
        log.info("[AGENT] stopped")
    return 0


async def _test_mode(cfg: AgentConfig, conn: CloudConnection) -> int:
    """Check the cloud connection. Cameras come from the portal, so they are checked there."""
    ok = True
    print("[TEST] Cloud WSS + auth + heartbeat ...", end=" ")
    try:
        await conn.probe(agent_id=cfg.agent_id)
        print("PASS")
    except Exception as e:
        print(f"FAIL ({e})"); ok = False
    await conn.close()
    print("\nRESULT:", "ALL PASS" if ok else "FAILED — see logs above")
    return 0 if ok else 1


def _redact(url: str) -> str:
    if "@" in url and "://" in url:
        head, tail = url.split("://", 1)
        if "@" in tail:
            _, rest = tail.split("@", 1)
            return f"{head}://***@{rest}"
    return url


def main() -> int:
    parser = argparse.ArgumentParser("vashu-agent")
    parser.add_argument("--test", action="store_true", help="Run self-tests and exit")
    args = parser.parse_args()
    setup_logging()
    cfg = AgentConfig.from_env()
    return asyncio.run(run(cfg, test_mode=args.test))


if __name__ == "__main__":
    sys.exit(main())
