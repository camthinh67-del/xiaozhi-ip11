import asyncio
import json
import logging
import os
import re
import time
import unicodedata
from pathlib import Path

import aiohttp
from aiohttp import web
import websockets

from opus_codec import OpusDecoder, OpusEncoder

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)
log = logging.getLogger("xiaozhi-ip11")

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

DEFAULT_OTA_URL = os.environ.get("XIAOZHI_OTA_URL", "https://api.tenclass.net/xiaozhi/ota/")
DEFAULT_WS_URL = os.environ.get("XIAOZHI_WS_URL", "wss://api.tenclass.net/xiaozhi/v1/")
DEVICE_MAC = os.environ.get("XIAOZHI_MAC", "02:11:19:00:00:01")
DEVICE_CLIENT_ID = os.environ.get("XIAOZHI_CLIENT_ID", "00000000-0000-4000-8000-000000000001")

IN_SAMPLE_RATE = 16000
IN_FRAME_MS = 60
IN_FRAME_SAMPLES = IN_SAMPLE_RATE * IN_FRAME_MS // 1000
IN_FRAME_BYTES = IN_FRAME_SAMPLES * 2

_HALLUCINATION_SUBSTRINGS = (
    "la la school",
    "ghien mi go",
    "hay subscribe cho kenh",
    "subscribe cho kenh",
    "hay dang ky kenh",
    "hen gap lai cac ban trong nhung video tiep theo",
    "cam on cac ban da xem video",
    "cam on cac ban da theo doi",
    "de khong bo lo nhung video hap dan",
    "thanks for watching",
    "thank you for watching",
    "subtitles by",
    "amara org",
)
_HALLUCINATION_EXACT = {
    "oh thank you",
    "thank you",
    "thanks",
    "bye",
    "you",
}


def _normalize_vi_simple(text: str) -> str:
    s = unicodedata.normalize("NFD", (text or "").lower())
    s = "".join(ch for ch in s if unicodedata.category(ch) != "Mn")
    s = s.replace("đ", "d")
    s = re.sub(r"[^a-z0-9\s]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def _is_whisper_hallucination(text: str) -> bool:
    norm = _normalize_vi_simple(text)
    if not norm:
        return False
    if norm in _HALLUCINATION_EXACT:
        return True
    return any(sub in norm for sub in _HALLUCINATION_SUBSTRINGS)


def get_device() -> dict:
    return {
        "mac": DEVICE_MAC,
        "client_id": DEVICE_CLIENT_ID,
        "ota_url": DEFAULT_OTA_URL,
        "ws_url": DEFAULT_WS_URL,
    }


async def fetch_ota(device: dict) -> dict:
    headers = {
        "Device-Id": device["mac"],
        "Client-Id": device["client_id"],
        "Content-Type": "application/json",
        "User-Agent": "xiaozhi-ip11/1.0",
    }
    payload = {
        "application": {
            "version": "1.6.2",
            "elf_sha256": "0" * 64,
        },
        "board": {
            "type": "iphone-11-web",
            "name": "iPhone 11 Robot",
            "ssid": "Cloud",
            "rssi": -45,
            "channel": 1,
            "ip": "0.0.0.0",
            "mac": device["mac"],
        },
    }
    timeout = aiohttp.ClientTimeout(total=12)
    async with aiohttp.ClientSession(timeout=timeout) as session:
        async with session.post(device["ota_url"], json=payload, headers=headers) as resp:
            text = await resp.text()
            try:
                return json.loads(text)
            except Exception:
                return {"raw": text, "status": resp.status}


async def handle_health(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "device": "iphone-11", "mac": DEVICE_MAC})


async def handle_index(_request: web.Request) -> web.FileResponse:
    return web.FileResponse(STATIC_DIR / "index.html")


async def handle_ota(_request: web.Request) -> web.Response:
    device = get_device()
    try:
        ota = await fetch_ota(device)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc), "mac": device["mac"]}, status=502)
    return web.json_response({
        "ok": True,
        "mac": device["mac"],
        "client_id": device["client_id"],
        "activation": ota.get("activation"),
        "websocket": ota.get("websocket"),
    })


async def ws_bridge(request: web.Request) -> web.WebSocketResponse:
    client_ws = web.WebSocketResponse(heartbeat=25.0, max_msg_size=8 * 1024 * 1024)
    await client_ws.prepare(request)
    log.info("iPhone 11 đã kết nối WebSocket /ws")

    device = get_device()
    upstream_ws = None
    upstream_task = None
    session_id = ""
    encoder = OpusEncoder(sample_rate=IN_SAMPLE_RATE, channels=1)
    decoder = None
    pcm_buffer = bytearray()
    suppress_until_tts_stop = False
    suppress_deadline = 0.0

    def upstream_is_open() -> bool:
        if upstream_ws is None:
            return False
        try:
            from websockets.protocol import State
            return upstream_ws.state == State.OPEN
        except Exception:
            return not getattr(upstream_ws, "closed", False)

    async def send_client_json(payload: dict):
        if not client_ws.closed:
            await client_ws.send_str(json.dumps(payload, ensure_ascii=False))

    async def disconnect_upstream():
        nonlocal upstream_ws, upstream_task, session_id, decoder
        if upstream_task is not None:
            upstream_task.cancel()
            try:
                await upstream_task
            except Exception:
                pass
            upstream_task = None
        if upstream_ws is not None:
            try:
                await upstream_ws.close()
            except Exception:
                pass
            upstream_ws = None
        if decoder is not None:
            decoder.close()
            decoder = None
        session_id = ""
        pcm_buffer.clear()

    async def upstream_reader(ws_up):
        nonlocal upstream_ws, session_id, decoder, suppress_until_tts_stop, suppress_deadline
        try:
            async for msg in ws_up:
                if isinstance(msg, bytes):
                    if suppress_until_tts_stop:
                        if time.monotonic() < suppress_deadline:
                            continue
                        suppress_until_tts_stop = False
                    if decoder is not None and not client_ws.closed:
                        try:
                            pcm = decoder.decode(msg)
                            if pcm:
                                await client_ws.send_bytes(pcm)
                        except Exception as e:
                            log.warning("Lỗi giải mã Opus: %s", e)
                else:
                    try:
                        data = json.loads(msg)
                        log.info("Xiaozhi -> iP11: %s", msg[:240])
                        msg_type = data.get("type")
                        if msg_type == "stt" and _is_whisper_hallucination(data.get("text", "")):
                            log.info("Chặn STT ảo giác Whisper: %s", data.get("text", ""))
                            suppress_until_tts_stop = True
                            suppress_deadline = time.monotonic() + 6.0
                            try:
                                await ws_up.send(json.dumps({
                                    "session_id": session_id,
                                    "type": "abort",
                                    "reason": "hallucination",
                                }))
                            except Exception:
                                pass
                            await send_client_json({"type": "hallucination_suppressed"})
                            continue
                        if suppress_until_tts_stop:
                            if time.monotonic() >= suppress_deadline:
                                suppress_until_tts_stop = False
                            elif msg_type in ("tts", "llm"):
                                if msg_type == "tts" and data.get("state") == "stop":
                                    suppress_until_tts_stop = False
                                continue
                        await send_client_json({"type": "xiaozhi", "data": data})
                    except Exception:
                        await send_client_json({"type": "raw", "text": msg})
        except asyncio.CancelledError:
            return
        except Exception as exc:
            log.warning("Đứt kết nối Xiaozhi: %s", exc)
            if upstream_ws is ws_up:
                upstream_ws = None
                session_id = ""
                if decoder is not None:
                    decoder.close()
                    decoder = None
                pcm_buffer.clear()
            await send_client_json({"type": "upstream_closed", "reason": str(exc)})
        else:
            if upstream_ws is ws_up:
                upstream_ws = None
                session_id = ""
                if decoder is not None:
                    decoder.close()
                    decoder = None
                pcm_buffer.clear()
            await send_client_json({"type": "upstream_closed", "reason": "server closed"})

    async def connect_upstream():
        nonlocal upstream_ws, upstream_task, session_id, decoder
        await disconnect_upstream()

        ota = await fetch_ota(device)
        activation = ota.get("activation")
        await send_client_json({
            "type": "ota",
            "mac": device["mac"],
            "activation": activation,
        })

        ws_info = ota.get("websocket") or {}
        ws_url = ws_info.get("url") or DEFAULT_WS_URL
        token = ws_info.get("token") or "test-token"
        headers = {
            "Authorization": f"Bearer {token}",
            "Protocol-Version": "1",
            "Device-Id": device["mac"],
            "Client-Id": device["client_id"],
        }
        log.info("Đang kết nối Xiaozhi WS: %s", ws_url)
        ws_up = await websockets.connect(
            ws_url,
            additional_headers=headers,
            open_timeout=10,
            ping_interval=20,
            ping_timeout=20,
        )
        hello = {
            "type": "hello",
            "version": 1,
            "transport": "websocket",
            "audio_params": {
                "format": "opus",
                "sample_rate": IN_SAMPLE_RATE,
                "channels": 1,
                "frame_duration": IN_FRAME_MS,
            },
        }
        await ws_up.send(json.dumps(hello))
        first = await asyncio.wait_for(ws_up.recv(), timeout=8)
        if not isinstance(first, str):
            raise RuntimeError("Phản hồi hello không hợp lệ từ Xiaozhi")
        hello_resp = json.loads(first)
        log.info("Xiaozhi HELLO: %s", first)
        session_id = hello_resp.get("session_id", "")
        out_sr = int(hello_resp.get("audio_params", {}).get("sample_rate", 24000))
        decoder = OpusDecoder(sample_rate=out_sr, channels=1)
        upstream_ws = ws_up
        upstream_task = asyncio.create_task(upstream_reader(ws_up))
        await send_client_json({
            "type": "ready",
            "session_id": session_id,
            "out_sample_rate": out_sr,
            "activation": activation,
            "mac": device["mac"],
        })

    try:
        async for msg in client_ws:
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    cmd = json.loads(msg.data)
                except Exception:
                    continue
                action = cmd.get("action")
                if action == "connect":
                    try:
                        await connect_upstream()
                    except Exception as exc:
                        log.exception("Lỗi kết nối Xiaozhi")
                        await send_client_json({"type": "error", "message": str(exc)})
                elif action == "disconnect":
                    await disconnect_upstream()
                    await send_client_json({"type": "disconnected"})
                elif action == "listen_start":
                    suppress_until_tts_stop = False
                    if not upstream_is_open():
                        try:
                            await connect_upstream()
                        except Exception as exc:
                            await send_client_json({"type": "upstream_closed", "reason": str(exc)})
                            continue
                    pcm_buffer.clear()
                    payload = {
                        "session_id": session_id,
                        "type": "listen",
                        "state": "start",
                        "mode": cmd.get("mode", "auto"),
                    }
                    try:
                        await upstream_ws.send(json.dumps(payload))
                        log.info("iP11 -> Xiaozhi: %s", payload)
                    except Exception:
                        try:
                            await connect_upstream()
                            payload["session_id"] = session_id
                            await upstream_ws.send(json.dumps(payload))
                        except Exception as exc2:
                            await send_client_json({"type": "upstream_closed", "reason": str(exc2)})
                elif action == "listen_stop":
                    if upstream_is_open():
                        try:
                            await upstream_ws.send(json.dumps({
                                "session_id": session_id,
                                "type": "listen",
                                "state": "stop",
                            }))
                        except Exception:
                            pass
                elif action == "abort":
                    if upstream_is_open():
                        try:
                            await upstream_ws.send(json.dumps({
                                "session_id": session_id,
                                "type": "abort",
                                "reason": cmd.get("reason", "wake_word_detected"),
                            }))
                        except Exception:
                            pass
            elif msg.type == aiohttp.WSMsgType.BINARY:
                if not upstream_is_open():
                    continue
                pcm_buffer.extend(msg.data)
                while len(pcm_buffer) >= IN_FRAME_BYTES:
                    chunk = bytes(pcm_buffer[:IN_FRAME_BYTES])
                    del pcm_buffer[:IN_FRAME_BYTES]
                    try:
                        opus_pkt = encoder.encode(chunk, IN_FRAME_SAMPLES)
                        await upstream_ws.send(opus_pkt)
                    except Exception as exc:
                        log.warning("Lỗi mã hóa/gửi Opus: %s", exc)
                        break
    finally:
        await disconnect_upstream()
        encoder.close()
        log.info("iPhone 11 đã đóng WebSocket /ws")

    return client_ws


def create_app() -> web.Application:
    app = web.Application()
    app.router.add_get("/", handle_index)
    app.router.add_get("/healthz", handle_health)
    app.router.add_get("/api/ota", handle_ota)
    app.router.add_get("/ws", ws_bridge)
    app.router.add_static("/static", STATIC_DIR)
    return app


if __name__ == "__main__":
    port = int(os.environ.get("PORT", "8770"))
    log.info("Khởi động Xiaozhi iPhone 11 Bridge tại http://0.0.0.0:%d (MAC=%s)", port, DEVICE_MAC)
    web.run_app(create_app(), host="0.0.0.0", port=port)
