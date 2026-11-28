"""Agent loops: detection reads the shared frame buffer; heartbeat carries health."""
import asyncio

import numpy as np
import pytest

import agent
from config import CameraSpec
from edge import Delivery, FrameBuffer, MotionGate
from outbox import Outbox
from plate_detector import LocalDetection

SPEC = CameraSpec(id="GATE-IN", name="Entrance", source="0", width=640, height=480, fps=8, jpeg_quality=55)


class FakeDetector:
    def __init__(self):
        self.frames = []

    def active_tracks(self, camera_id):
        return 0

    def process_frame(self, frame, camera_id, now):
        self.frames.append((camera_id, frame, now))
        return [LocalDetection(plate="KA05MG9999", confidence="high", crop_jpeg=b"", plate_jpeg=b"",
                               vehicle_class="car", vehicle_conf=1.0, reads=3, support=1.0, seen_at=now)]


class RecordingConn:
    agent_id = "pc"
    connected = True

    def __init__(self):
        self.sent = []

    async def safe_send(self, payload):
        self.sent.append(payload)
        return True


def test_detection_uses_shared_frames_not_a_second_capture(tmp_path, monkeypatch):
    def no_capture(*a, **k):
        raise AssertionError("detection must not open its own camera capture")
    monkeypatch.setattr(agent, "CameraCapture", no_capture)

    frames = FrameBuffer()
    frame = np.full((480, 640, 3), 7, dtype=np.uint8)
    frames.put("GATE-IN", frame, ts=1234.0)
    det, delivery, stop, health = FakeDetector(), Delivery(Outbox(tmp_path / "o.db")), asyncio.Event(), {}

    async def go():
        task = asyncio.create_task(agent._detect_camera(SPEC, frames, det, delivery, stop, fps=20, health=health))
        await asyncio.sleep(0.3)
        stop.set()
        await task

    asyncio.run(go())
    assert len(det.frames) == 1                      # same frame (seq) processed once
    assert det.frames[0][1] is frame and det.frames[0][2] == 1234.0
    assert delivery.outbox.depth() == 1              # queued durably
    (_, payload), = delivery.outbox.due()
    assert payload["ts"] == 1234.0 and payload["camera_id"] == "GATE-IN"
    delivery.outbox.close()


def test_heartbeat_reports_health(tmp_path):
    delivery = Delivery(Outbox(tmp_path / "o.db"))
    delivery.outbox.add("x", {})
    conn, stop = RecordingConn(), asyncio.Event()
    health = {"cameras": {"GATE-IN": {"fps": 7.5}}}

    async def go():
        task = asyncio.create_task(agent._heartbeat_loop(conn, stop, health, delivery, detector=object()))
        await asyncio.sleep(0.05)
        stop.set()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(go())
    hb = next(m for m in conn.sent if m["type"] == "heartbeat")
    assert hb["health"]["outbox_depth"] == 1 and hb["health"]["detector"] == "ready"
    assert hb["health"]["cameras"]["GATE-IN"]["fps"] == 7.5 and hb["health"]["version"] == agent.AGENT_VERSION
    delivery.outbox.close()


def test_frame_buffer_sequence_and_fps():
    fb = FrameBuffer()
    f = np.zeros((4, 4, 3), dtype=np.uint8)
    assert fb.get("C") is None
    for i in range(11):
        fb.put("C", f, ts=100 + i * 0.1)
    seq, _, ts = fb.get("C")
    assert seq == 11 and ts == pytest.approx(101.0)
    assert fb.fps("C", now=101.0) == pytest.approx(10.0)


def test_motion_gate():
    gate = MotionGate(threshold=2.5, idle_check_seconds=5)
    still = np.full((240, 320, 3), 100, dtype=np.uint8)
    moved = still.copy()
    moved[60:180, 80:240] = 220
    assert gate.should_process(still, now=0.0) is True        # first frame
    assert gate.should_process(still, now=1.0) is False       # nothing changed
    assert gate.should_process(still, now=1.5, busy=True) is True  # tracking a car
    assert gate.should_process(moved, now=2.0) is True        # motion
    assert gate.should_process(moved, now=3.0) is False
    assert gate.should_process(moved, now=8.5) is True        # periodic check while idle


def test_region_of_interest(tmp_path):
    from config import parse_roi
    from edge import crop_roi
    assert parse_roi("0.1,0.5,0.9,1") == (0.1, 0.5, 0.9, 1.0) and parse_roi("") is None
    for bad in ("0.5,0.5,0.4,1", "0,0,1", "0,0,1.5,1"):
        with pytest.raises(RuntimeError):
            parse_roi(bad)
    frame = np.zeros((480, 640, 3), dtype=np.uint8)
    assert crop_roi(frame, (0.25, 0.5, 0.75, 1.0)).shape == (240, 320, 3)
    assert crop_roi(frame, None) is frame

    spec = CameraSpec(id="GATE-IN", name="Entrance", source="0", width=640, height=480, fps=8, jpeg_quality=55,
                      roi=(0.0, 0.5, 1.0, 1.0))
    frames = FrameBuffer()
    frames.put("GATE-IN", frame, ts=1.0)
    det, delivery, stop = FakeDetector(), Delivery(Outbox(tmp_path / "o.db")), asyncio.Event()

    async def go():
        task = asyncio.create_task(agent._detect_camera(spec, frames, det, delivery, stop, fps=20, health={}))
        await asyncio.sleep(0.2)
        stop.set()
        await task
    asyncio.run(go())
    assert det.frames[0][1].shape == (240, 640, 3)  # only the lane was searched
    delivery.outbox.close()


# ---------- Cameras assigned from the portal ----------
class FakeCapture:
    opened = []

    def __init__(self, source, **kw):
        self.source = source
        FakeCapture.opened.append(source)

    def grab_frame(self):
        return np.zeros((48, 64, 3), dtype=np.uint8)

    def release(self):
        FakeCapture.opened.remove(self.source)


def _cfg():
    from config import AgentConfig
    return AgentConfig(ws_url="ws://x", agent_id="pc", agent_secret="s", enable_local_detection=True, detection_fps=5)


def test_supervisor_follows_portal_assignments(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "CameraCapture", FakeCapture)
    FakeCapture.opened = []
    frames, health, stop = FrameBuffer(), {}, asyncio.Event()
    sup = agent.CameraSupervisor(_cfg(), frames, FakeDetector(), Delivery(Outbox(tmp_path / "o.db")), health, stop)

    async def go():
        run = asyncio.create_task(sup.run_until_stopped())
        sup.apply([{"camera_id": "cam-a", "name": "Gate in", "source": "http://a"},
                   {"camera_id": "CAM-B", "source": "http://b"}])
        await asyncio.sleep(0.3)
        assert sup.camera_ids == ["CAM-A", "CAM-B"]          # ids normalised
        assert sorted(FakeCapture.opened) == ["http://a", "http://b"]
        assert frames.get("CAM-A") is not None

        sup.apply([{"camera_id": "CAM-A", "source": "http://a2"}])  # B removed, A's URL changed
        await asyncio.sleep(0.3)
        assert sup.camera_ids == ["CAM-A"]
        assert FakeCapture.opened == ["http://a2"]
        assert sup._running["CAM-A"][0].source == "http://a2"

        sup.apply([])                                        # camera offline / toggle off
        await asyncio.sleep(0.3)
        assert sup.camera_ids == [] and FakeCapture.opened == [] and frames.get("CAM-A") is None
        stop.set()
        await run

    asyncio.run(go())


def test_bad_assignment_is_skipped(tmp_path):
    sup = agent.CameraSupervisor(_cfg(), FrameBuffer(), FakeDetector(), Delivery(Outbox(tmp_path / "o.db")), {},
                                 asyncio.Event())
    sup._start = lambda spec: sup._running.__setitem__(spec.id, (spec, asyncio.Event(), []))
    sup.apply([{"name": "no id"}, {"camera_id": "OK", "source": "0", "roi": "bad"}])
    assert sup.camera_ids == ["OK"] and sup._running["OK"][0].roi is None


# ---------- Live view and camera status (the server can't reach the cameras) ----------
class StreamConn(RecordingConn):
    def __init__(self):
        super().__init__()
        self.frames = []

    async def safe_send_binary(self, data):
        import json
        import struct
        (hlen,) = struct.unpack(">I", data[:4])
        self.frames.append((json.loads(data[4:4 + hlen]), data[4 + hlen:]))
        return True


def test_live_picture_is_sent_only_while_someone_watches():
    frames, conn, stop, live = FrameBuffer(), StreamConn(), asyncio.Event(), set()
    spec = CameraSpec(id="GATE-IN", name="Entrance", source="0", width=64, height=48, fps=20, jpeg_quality=50)

    async def go():
        task = asyncio.create_task(agent._stream_camera(spec, frames, conn, stop, live))
        frames.put("GATE-IN", np.zeros((48, 64, 3), dtype=np.uint8), ts=10.0)
        await asyncio.sleep(0.4)
        assert conn.frames == []                        # nobody watching → nothing sent
        live.add("GATE-IN")
        await asyncio.sleep(0.4)
        assert len(conn.frames) == 1                    # the latest frame, once
        frames.put("GATE-IN", np.zeros((48, 64, 3), dtype=np.uint8), ts=11.0)
        await asyncio.sleep(0.3)
        live.clear()
        frames.put("GATE-IN", np.zeros((48, 64, 3), dtype=np.uint8), ts=12.0)
        await asyncio.sleep(0.4)
        stop.set()
        await task

    asyncio.run(go())
    assert [h["ts"] for h, _ in conn.frames] == [10.0, 11.0]
    header, jpeg = conn.frames[0]
    assert header["type"] == "frame" and header["camera_id"] == "GATE-IN" and jpeg[:2] == b"\xff\xd8"


def test_camera_status_reports_working_and_broken_cameras(tmp_path):
    sup = agent.CameraSupervisor(_cfg(), FrameBuffer(), None, None, {}, asyncio.Event())
    for cid in ("GATE-IN", "GATE-OUT"):
        spec = CameraSpec(id=cid, name=cid.title(), source="0", width=64, height=48, fps=8, jpeg_quality=55)
        sup._running[cid] = (spec, asyncio.Event(), [])
    sup.frames.put("GATE-IN", np.zeros((4, 4, 3), dtype=np.uint8), ts=100.0)
    sup.frames.put("GATE-OUT", np.zeros((4, 4, 3), dtype=np.uint8), ts=50.0)  # stopped delivering
    msgs = {m["camera_id"]: m for m in sup.status_messages(now=102.0)}
    assert msgs["GATE-IN"]["status"] == "online" and msgs["GATE-IN"]["type"] == "camera_status"
    assert msgs["GATE-OUT"]["status"] == "offline" and "network" in msgs["GATE-OUT"]["error"]

    sup._camera_changed("GATE-IN", False)  # capture just failed: report it, even with a recent frame
    assert sup.changed.is_set()
    assert {m["camera_id"]: m["status"] for m in sup.status_messages(now=102.0)}["GATE-IN"] == "offline"

    sup.set_live(["gate-in", ""])
    assert sup.live == {"GATE-IN"}


def test_status_is_sent_at_once_when_a_camera_comes_up():
    conn, stop = RecordingConn(), asyncio.Event()
    sup = agent.CameraSupervisor(_cfg(), FrameBuffer(), None, None, {}, stop)
    spec = CameraSpec(id="GATE-IN", name="Gate", source="0", width=64, height=48, fps=8, jpeg_quality=55)
    sup._running["GATE-IN"] = (spec, asyncio.Event(), [])

    async def go():
        task = asyncio.create_task(agent._camera_status_loop(conn, sup, stop))
        await asyncio.sleep(0.05)
        assert conn.sent[-1]["status"] == "offline"          # no picture yet
        sup.frames.put("GATE-IN", np.zeros((4, 4, 3), dtype=np.uint8))
        sup._camera_changed("GATE-IN", True)
        await asyncio.sleep(0.05)                              # long before CAMERA_STATUS_SECONDS
        assert conn.sent[-1]["status"] == "online"
        stop.set()
        sup.changed.set()
        await task

    asyncio.run(go())


def test_cameras_stream_even_without_plate_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(agent, "CameraCapture", FakeCapture)
    FakeCapture.opened = []
    conn, stop = StreamConn(), asyncio.Event()
    sup = agent.CameraSupervisor(_cfg(), FrameBuffer(), None, None, {}, stop, conn=conn)

    async def go():
        run = asyncio.create_task(sup.run_until_stopped())
        sup.apply([{"camera_id": "CAM-A", "source": "http://a"}])
        sup.set_live(["CAM-A"])
        await asyncio.sleep(0.5)
        stop.set()
        await run

    asyncio.run(go())
    assert conn.frames and conn.frames[0][0]["camera_id"] == "CAM-A"


def test_live_view_is_scaled_down_but_capture_is_not():
    import cv2
    big = np.zeros((1080, 1920, 3), dtype=np.uint8)
    jpeg = agent._encode_jpeg(big, 50, max_width=960)
    assert cv2.imdecode(np.frombuffer(jpeg, np.uint8), cv2.IMREAD_COLOR).shape == (540, 960, 3)
    small = np.zeros((48, 64, 3), dtype=np.uint8)
    assert cv2.imdecode(np.frombuffer(agent._encode_jpeg(small, 50, max_width=960), np.uint8),
                        cv2.IMREAD_COLOR).shape == (48, 64, 3)
    from config import AgentConfig
    spec = AgentConfig(ws_url="ws://x", agent_id="pc", agent_secret="s", frame_width=1920, frame_height=1080,
                       live_width=800, live_fps=3).camera_spec({"camera_id": "c", "source": "0"})
    assert (spec.width, spec.live_width, spec.live_fps) == (1920, 800, 3)
