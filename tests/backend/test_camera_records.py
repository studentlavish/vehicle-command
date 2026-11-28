"""Portal cameras with "Use for records" belong to their agent.

The server never opens such a camera (showroom cameras are on a private network
it can't reach): it hands the camera to the agent straight away, takes the
agent's status reports, and asks for the live picture only while someone watches.
"""
import json
import struct
import time

import pytest

import server
from camera_manager import CameraState, camera_manager


@pytest.fixture(autouse=True)
def _no_real_capture(monkeypatch):
    # Direct captures started by these tests never open a real stream.
    monkeypatch.setattr(camera_manager, "_open_capture", lambda source: None)
    yield
    for cid in list(camera_manager.list()):
        camera_manager.remove(cid)
    server._live_viewers.clear()


@pytest.fixture
def portal_camera(db):
    """A camera added on the Cameras page (with a URL), optionally with a server-side state."""
    def _make(cid, status=None, **cfg):
        db.camera_config.update_one({"camera_id": cid}, {"$set": {
            "camera_id": cid, "name": f"{cid} name", "source": f"http://10.0.0.5:8080/{cid}", **cfg}}, upsert=True)
        if status:
            with camera_manager._lock:
                camera_manager._cams[cid] = CameraState(camera_id=cid, source=f"http://10.0.0.5:8080/{cid}", status=status)
    return _make


def _register(ws, agent_id):
    ws.send_json({"type": "agent_register", "agent_id": agent_id})
    assert ws.receive_json()["type"] == "registered"
    msg = ws.receive_json()
    assert msg["type"] == "camera_assignments"
    assert ws.receive_json() == {"type": "live_view", "cameras": []}
    return [c["camera_id"] for c in msg["cameras"]], msg["cameras"]


def _sync(ws):
    """Wait until the server has handled everything this agent sent so far."""
    ws.send_json({"type": "ping", "ts": 1})
    assert ws.receive_json()["type"] == "pong"


def _frame(cid, jpeg=b"\xff\xd8jpeg\xff\xd9"):
    header = json.dumps({"type": "frame", "camera_id": cid, "name": cid, "seq": 1, "ts": 0}).encode()
    return struct.pack(">I", len(header)) + header + jpeg


def _row(client, headers, cid):
    return next(r for r in client.get("/api/cameras/overview", headers=headers).json() if r["camera_id"] == cid)


def test_enabled_cameras_of_this_agent_are_assigned_even_if_the_server_cannot_reach_them(client, db, agent_ws, portal_camera):
    portal_camera("CAM-A", use_for_records=True, record_agent_id="pc-1")
    portal_camera("CAM-PRIVATE", status="offline", use_for_records=True, record_agent_id="pc-1")
    portal_camera("CAM-DIS", use_for_records=True, record_agent_id="pc-1", enabled=False)
    portal_camera("CAM-OTHER", use_for_records=True, record_agent_id="pc-2")
    portal_camera("CAM-NO", use_for_records=False, record_agent_id="pc-1")
    with agent_ws("pc-1") as ws:
        ids, cams = _register(ws, "pc-1")
    assert ids == ["CAM-A", "CAM-PRIVATE"]
    assert cams[0]["source"] == "http://10.0.0.5:8080/CAM-A" and cams[0]["name"] == "CAM-A name"


def test_toggle_needs_a_camera_url(client, admin_headers, db):
    db.camera_config.insert_one({"camera_id": "AGENT-CAM", "role": "both"})
    r = client.put("/api/camera-config/AGENT-CAM/records", headers=admin_headers, json={"use_for_records": True})
    assert r.status_code == 400


def test_toggle_without_agent_and_none_online_is_refused(client, admin_headers, portal_camera):
    portal_camera("CAM-A", status="online")
    r = client.put("/api/camera-config/CAM-A/records", headers=admin_headers, json={"use_for_records": True})
    assert r.status_code == 400 and "online" in r.json()["detail"]


def test_unknown_agent_is_refused(client, admin_headers, portal_camera):
    portal_camera("CAM-A", status="online")
    r = client.put("/api/camera-config/CAM-A/records", headers=admin_headers,
                   json={"use_for_records": True, "agent_id": "nope"})
    assert r.status_code == 404


def test_toggle_hands_the_camera_to_the_agent_and_back(client, admin_headers, db, agent_ws, portal_camera):
    portal_camera("CAM-A", status="offline")  # the server's own capture can't reach it
    with agent_ws("pc-1") as ws:
        assert _register(ws, "pc-1")[0] == []
        # Only one agent online → it is picked automatically.
        r = client.put("/api/camera-config/CAM-A/records", headers=admin_headers, json={"use_for_records": True})
        assert r.status_code == 200 and r.json()["record_agent_id"] == "pc-1"
        msg = ws.receive_json()
        assert msg["type"] == "camera_assignments" and [c["camera_id"] for c in msg["cameras"]] == ["CAM-A"]
        assert camera_manager.get("CAM-A") is None  # the server stopped opening it

        client.put("/api/camera-config/CAM-A/records", headers=admin_headers, json={"use_for_records": False})
        assert ws.receive_json() == {"type": "camera_assignments", "cameras": []}
    state = camera_manager.get("CAM-A")
    assert state is not None and state.source == "http://10.0.0.5:8080/CAM-A"  # the server opens it again
    row = _row(client, admin_headers, "CAM-A")
    assert row["use_for_records"] is False and row["record_agent_id"] == "pc-1"


def test_agent_reports_camera_status(client, admin_headers, agent_ws, portal_camera):
    portal_camera("CAM-A", use_for_records=True, record_agent_id="pc-1", role="entry")
    with agent_ws("pc-1") as ws:
        _register(ws, "pc-1")
        ws.send_json({"type": "camera_status", "camera_id": "cam-a", "name": "Gate", "status": "online"})
        _sync(ws)
        row = _row(client, admin_headers, "CAM-A")
        # Online through the agent; the page still shows the URL so it can be edited / toggled.
        assert row["status"] == "online" and row["agent_id"] == "pc-1"
        assert row["source_type"] == "http" and row["source"] == "http://10.0.0.5:8080/CAM-A"
        assert row["last_frame_at"]  # the agent's report counts as a sign of life

        ws.send_json({"type": "camera_status", "camera_id": "CAM-A", "status": "offline", "error": "connection refused"})
        _sync(ws)
        row = _row(client, admin_headers, "CAM-A")
        assert row["status"] == "offline" and row["error"] == "connection refused"
    assert camera_manager.get("CAM-A").status == "offline"  # agent gone → offline


def test_reports_and_frames_for_cameras_not_assigned_are_ignored(client, agent_ws, portal_camera):
    portal_camera("CAM-OTHER", use_for_records=True, record_agent_id="pc-2")
    with agent_ws("pc-1") as ws:
        _register(ws, "pc-1")
        ws.send_json({"type": "camera_status", "camera_id": "CAM-OTHER", "status": "online"})
        ws.send_bytes(_frame("CAM-OTHER"))
        ws.send_bytes(_frame("ANY-CAM"))
        _sync(ws)
    assert camera_manager.get("CAM-OTHER") is None and camera_manager.get("ANY-CAM") is None


def test_live_view_is_requested_only_while_someone_watches(client, admin_headers, agent_ws, portal_camera):
    portal_camera("CAM-A", use_for_records=True, record_agent_id="pc-1")
    token = admin_headers["Authorization"].split()[1]
    with agent_ws("pc-1") as ws:
        _register(ws, "pc-1")
        ws.send_json({"type": "camera_status", "camera_id": "CAM-A", "status": "online"})
        _sync(ws)

        with client.websocket_connect(f"/api/ws/camera/CAM-A?token={token}") as viewer:
            assert viewer.receive_json()["type"] == "status"
            assert ws.receive_json() == {"type": "live_view", "cameras": ["CAM-A"]}
            ws.send_bytes(_frame("CAM-A", b"\xff\xd8picture\xff\xd9"))
            while True:  # status heartbeats may arrive first
                m = viewer.receive()
                if m.get("bytes"):
                    assert m["bytes"] == b"\xff\xd8picture\xff\xd9"
                    break
        # The server notices the closed viewer at its next status heartbeat (every 2 s).
        deadline = time.time() + 8
        while server._live_viewers.get("CAM-A") and time.time() < deadline:
            time.sleep(0.1)
        assert server._live_viewers.get("CAM-A") is None
        client.portal.call(server._push_live_view, "pc-1")  # sent on leave, and by the periodic check
        assert ws.receive_json() == {"type": "live_view", "cameras": []}
        assert camera_manager.get("CAM-A").last_frame_jpeg is None  # no stale picture for the next viewer


def test_disconnect_tells_the_agent_to_stop(client, admin_headers, db, agent_ws, portal_camera):
    portal_camera("CAM-A", use_for_records=True, record_agent_id="pc-1", role="exit")
    with agent_ws("pc-1") as ws:
        _register(ws, "pc-1")
        ws.send_json({"type": "camera_status", "camera_id": "CAM-A", "status": "online"})
        _sync(ws)
        assert client.post("/api/cameras/CAM-A/disconnect", headers=admin_headers).status_code == 200
        assert ws.receive_json() == {"type": "camera_assignments", "cameras": []}
        ws.send_json({"type": "camera_status", "camera_id": "CAM-A", "status": "online"})  # a late report
        _sync(ws)
    assert camera_manager.get("CAM-A") is None
    cfg = db.camera_config.find_one({"camera_id": "CAM-A"})
    assert "source" not in cfg and cfg["role"] == "exit"


def test_new_url_goes_to_the_agent_not_to_a_server_capture(client, admin_headers, agent_ws, portal_camera):
    portal_camera("CAM-A", use_for_records=True, record_agent_id="pc-1")
    with agent_ws("pc-1") as ws:
        _register(ws, "pc-1")
        r = client.post("/api/cameras/connect", headers=admin_headers,
                        json={"camera_id": "CAM-A", "source": "rtsp://u:pw@192.168.1.21:554/101"})
        assert r.status_code == 200, r.text
        assert "pw" not in r.json()["source"]
        msg = ws.receive_json()
        assert msg["type"] == "camera_assignments" and msg["cameras"][0]["source"] == "rtsp://u:pw@192.168.1.21:554/101"
    assert camera_manager.get("CAM-A") is None


def test_restart_does_not_open_cameras_read_by_an_agent(client, portal_camera):
    portal_camera("CAM-AGENT", use_for_records=True, record_agent_id="pc-1")
    portal_camera("CAM-DIRECT")
    client.portal.call(server.restore_direct_cameras)
    assert camera_manager.get("CAM-AGENT") is None and camera_manager.get("CAM-DIRECT") is not None


def test_agent_going_away_does_not_touch_a_camera_the_server_opens_itself():
    with camera_manager._lock:
        camera_manager._cams["CAM-D"] = CameraState(camera_id="CAM-D", source="http://x/video", status="online")
    camera_manager.mark_agent_offline("CAM-D", "agent disconnected", agent_id="pc-1")
    assert camera_manager.get("CAM-D").status == "online"
    camera_manager.register_agent_camera("CAM-E", agent_id="pc-2")
    camera_manager.mark_agent_offline("CAM-E", "agent disconnected", agent_id="pc-1")  # someone else's
    assert camera_manager.get("CAM-E").status == "online"
    camera_manager.mark_agent_offline("CAM-E", "agent disconnected", agent_id="pc-2")
    assert camera_manager.get("CAM-E").status == "offline"
