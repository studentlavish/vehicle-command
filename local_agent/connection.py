"""Outbound WSS connection to the Vashu cloud backend."""
from __future__ import annotations

import asyncio
import json
import logging
import struct
from typing import Any, Callable, Dict, Optional

import websockets

log = logging.getLogger("vashu_agent.connection")

# Binary frame wire format:
#   [4 bytes big-endian uint32 = header length]
#   [utf-8 JSON header bytes]
#   [raw JPEG bytes]
# Header MUST contain: {"type":"frame","camera_id":..., "name":..., "seq":..., "ts":...}
BINARY_HEADER_STRUCT = struct.Struct(">I")


def pack_binary_frame(header: Dict[str, Any], jpeg: bytes) -> bytes:
    header_bytes = json.dumps(header, separators=(",", ":")).encode("utf-8")
    return BINARY_HEADER_STRUCT.pack(len(header_bytes)) + header_bytes + jpeg


class CloudConnection:
    _BACKOFF_STEPS = [5, 10, 20, 30]

    def __init__(self, ws_url: str, agent_id: str, agent_secret: str) -> None:
        # The secret travels in a header, never in the URL (URLs end up in proxy logs).
        self.url = ws_url.rstrip("?/&")
        self.headers = {"x-agent-id": agent_id, "x-agent-secret": agent_secret}
        self.agent_id = agent_id
        self.agent_secret = agent_secret
        self._ws: Optional[websockets.WebSocketClientProtocol] = None
        self._send_lock = asyncio.Lock()
        self._attempt = 0
        # Optional hooks: on_connect() after each (re)connect, on_message(msg)
        # for server replies such as plate_ack / plate_nack.
        self.on_connect: Optional[Callable[[], None]] = None
        self.on_message: Optional[Callable[[Dict[str, Any]], None]] = None
        # on_assignments(cameras) — the portal cameras this agent should read.
        self.on_assignments: Optional[Callable[[list], None]] = None
        # on_live_view(camera_ids) — the cameras someone is watching right now.
        self.on_live_view: Optional[Callable[[list], None]] = None

    @property
    def connected(self) -> bool:
        return self._ws is not None

    def next_backoff(self) -> int:
        step = self._BACKOFF_STEPS[min(self._attempt, len(self._BACKOFF_STEPS) - 1)]
        self._attempt += 1
        return step

    def _reset_backoff(self) -> None:
        self._attempt = 0

    async def connect_and_run(self, hello_payload: Dict[str, Any]) -> None:
        log.info("[AGENT] connecting to cloud")
        # ping_interval=15 keeps Cloudflare from killing idle WS
        async with websockets.connect(
            self.url,
            additional_headers=self.headers,
            max_size=20 * 1024 * 1024,
            ping_interval=15,
            ping_timeout=20,
            close_timeout=5,
        ) as ws:
            self._ws = ws
            self._reset_backoff()
            log.info("[AGENT] Connected to cloud")
            await self._send_raw(hello_payload)
            if self.on_connect:
                self.on_connect()
            try:
                async for raw in ws:
                    # Ignore binary messages from server (none expected)
                    if isinstance(raw, (bytes, bytearray)):
                        continue
                    try:
                        msg = json.loads(raw)
                    except Exception:
                        continue
                    mtype = msg.get("type")
                    if mtype == "hello":
                        log.info("[AGENT] hello acknowledged by cloud")
                    elif mtype == "error":
                        log.error("[ERROR] server: %s", msg.get("message"))
                        if msg.get("message") == "unauthorized":
                            raise PermissionError("cloud rejected agent credentials")
                    elif mtype == "registered":
                        log.info("[AGENT] registered agent_id=%s", msg.get("agent_id"))
                    elif mtype == "pong":
                        log.debug("[PONG] app-level")
                    elif mtype == "camera_assignments":
                        if self.on_assignments:
                            self.on_assignments(msg.get("cameras") or [])
                    elif mtype == "live_view":
                        if self.on_live_view:
                            self.on_live_view(msg.get("cameras") or [])
                    elif mtype in ("plate_ack", "plate_nack") and self.on_message:
                        self.on_message(msg)
            finally:
                self._ws = None
                if self.on_live_view:
                    self.on_live_view([])  # the server sends the watched list again on reconnect
                log.info("[AGENT] Disconnected")

    async def safe_send(self, payload: Dict[str, Any]) -> bool:
        ws = self._ws
        if ws is None:
            return False
        async with self._send_lock:
            try:
                await ws.send(json.dumps(payload))
                return True
            except Exception as e:
                log.warning("[AGENT] send failed: %s — closing to trigger reconnect", e)
                try:
                    await ws.close()
                except Exception:
                    pass
                self._ws = None
                return False

    async def safe_send_binary(self, data: bytes) -> bool:
        ws = self._ws
        if ws is None:
            return False
        async with self._send_lock:
            try:
                await ws.send(data)
                return True
            except Exception as e:
                log.warning("[AGENT] binary send failed: %s — closing to trigger reconnect", e)
                try:
                    await ws.close()
                except Exception:
                    pass
                self._ws = None
                return False

    async def _send_raw(self, payload: Dict[str, Any]) -> None:
        if self._ws is None:
            raise RuntimeError("not connected")
        await self._ws.send(json.dumps(payload))

    async def close(self) -> None:
        try:
            if self._ws is not None:
                await self._ws.close()
        except Exception:
            pass
        self._ws = None

    # ---- test-mode helpers ----
    async def probe(self, agent_id: str) -> None:
        async with websockets.connect(self.url, additional_headers=self.headers, ping_interval=None) as ws:
            hello = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
            if hello.get("type") == "error":
                raise RuntimeError(hello.get("message"))
            await ws.send(json.dumps({
                "type": "agent_register", "agent_id": agent_id,
                "hostname": "probe", "platform": "windows", "version": "1.0.0",
            }))
            await ws.send(json.dumps({"type": "heartbeat", "agent_id": agent_id}))
            try:
                await asyncio.wait_for(ws.recv(), timeout=2)
            except asyncio.TimeoutError:
                pass

    async def probe_send_frame(self, camera_id: str, camera_name: str, jpeg: bytes) -> None:
        async with websockets.connect(self.url, additional_headers=self.headers, ping_interval=None) as ws:
            await asyncio.wait_for(ws.recv(), timeout=5)  # hello
            await ws.send(json.dumps({
                "type": "agent_register", "agent_id": self.agent_id, "hostname": "probe", "platform": "windows", "version": "1.0.0",
            }))
            await ws.send(json.dumps({
                "type": "camera_status", "camera_id": camera_id, "name": camera_name, "status": "online",
            }))
            # Send as binary frame
            header = {
                "type": "frame", "camera_id": camera_id, "name": camera_name, "seq": 1, "ts": 0,
            }
            await ws.send(pack_binary_frame(header, jpeg))
