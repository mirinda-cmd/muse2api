"""A local stand-in for Muse's Noise gateway + VM, so the transport is tested end to end offline.

It speaks the responder side of Noise_XX over a real WebSocket and answers the VM routes the
client uses. A test describes behaviour with plain attributes; everything received is recorded.
"""
from __future__ import annotations

import base64
import hashlib
import json
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import noise_protocol as np  # noqa: E402
from websockets.exceptions import ConnectionClosed  # noqa: E402
from websockets.sync.server import serve  # noqa: E402  (ships with uvicorn[standard])


class Responder:
    """Responder side of the handshake, written independently of the client's NoiseXX."""

    def __init__(self):
        name = b"Noise_XX_25519_AESGCM_SHA256"
        self.ck = name + bytes(32 - len(name))
        self.h = hashlib.sha256(self.ck).digest()
        self.cs = np.CipherState(None)
        self.s = np.x25519_keypair()

    def _hash(self, data):
        self.h = hashlib.sha256(self.h + data).digest()

    def _key(self, ikm):
        self.ck, k = np._hkdf(self.ck, ikm)
        self.cs = np.CipherState(k)

    def _enc(self, pt):
        ct = self.cs.encrypt_with_ad(self.h, pt)
        self._hash(ct)
        return ct

    def _dec(self, ct):
        pt = self.cs.decrypt_with_ad(self.h, ct)
        self._hash(ct)
        return pt

    def handshake(self, ws):
        m1 = ws.recv()
        re = m1[:32]
        self._hash(re)
        self._dec(m1[32:])
        e = np.x25519_keypair()
        self._hash(e[1])
        self._key(np.x25519_dh(e[0], re))
        out = e[1] + self._enc(self.s[1])
        self._key(np.x25519_dh(self.s[0], re))
        ws.send(out + self._enc(b"meta"))
        m3 = ws.recv()
        rs = self._dec(m3[:48])
        self._key(np.x25519_dh(e[0], rs))
        self._dec(m3[48:])
        k1, k2 = np._hkdf(self.ck, b"")
        return np.CipherState(k2), np.CipherState(k1)     # send, receive


class FakeVM:
    def __init__(self):
        self.events: list[tuple[float, str, dict]] = []    # (delay before, event, payload)
        self.history: list[dict] = []
        self.files: dict[str, tuple[str, bytes]] = {}
        self.idle = True
        self.stream_status = 200
        self.drop_on: set[str] = set()       # close the socket once: "ack", "events", "download"
        self.on_prompt = None
        self.prompts: list[dict] = []
        self.requests: list[tuple[str, str]] = []
        self.written: dict[str, bytes] = {}
        self.queries: list[str] = []
        self.connections = 0
        self.refuse = False
        self._server = serve(self._serve, "127.0.0.1", 0, max_size=None,
                             process_request=self._gate)
        self.url = f"ws://127.0.0.1:{self._server.socket.getsockname()[1]}/v1/noise"
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def close(self):
        self._server.shutdown()

    def _gate(self, conn, request):
        self.queries.append(request.path)
        return conn.respond(503, "down") if self.refuse else None

    def count(self, path: str) -> int:
        return sum(1 for _, p in self.requests if p.split("?")[0] == path)

    def _serve(self, ws):
        self.connections += 1
        send_cs, recv_cs = Responder().handshake(ws)
        lock, parts, cancelled = threading.Lock(), {}, set()

        def send(service_response: bytes):
            with lock:
                for frame in np.encode_transport_frames(service_response):
                    ws.send(send_cs.encrypt_with_ad(b"", frame))

        def respond(sid, status, body=b"", ctype="application/json", end=True):
            head = np._pb_bytes(2, np._pb_bytes(1, b"Content-Type") + np._pb_bytes(2, ctype.encode()))
            msg = np._pb_varint(1, status) + head + np._pb_bytes(3, body) + (np._pb_varint(4, 1) if end else b"")
            send(np._pb_bytes(1, np._pb_varint(1, sid) + np._pb_bytes(3, msg)))

        def chunk(sid, data=b"", end=False):
            msg = np._pb_bytes(1, data) + (np._pb_varint(2, 1) if end else b"")
            send(np._pb_bytes(1, np._pb_varint(1, sid) + np._pb_bytes(4, msg)))

        def push_events(sid):
            try:
                push(sid)
            except ConnectionClosed:
                pass

        def push(sid):
            for delay, name, payload in list(self.events):
                time.sleep(delay)
                if sid in cancelled:
                    return
                if name == "DROP":
                    ws.close_socket()       # cut the line without a goodbye
                    return
                line = json.dumps({"event": name, "payload": payload}).encode() + b"\n"
                # Split mid-line: the client must not assume one event per frame.
                chunk(sid, line[:7])
                chunk(sid, line[7:])

        try:
            for raw in ws:
                fields = {(f, w): v for f, w, v in np._pb_parse(recv_cs.decrypt_with_ad(b"", raw))}
                cid, idx, total = fields.get((1, 0), 0), fields.get((2, 0), 0), fields.get((3, 0), 1)
                got = parts.setdefault(cid, {})
                got[idx] = fields.get((4, 2), b"")
                if len(got) < total:
                    continue
                full = b"".join(got[i] for i in range(total))
                del parts[cid]
                frame = next(v for f, w, v in np._pb_parse(full) if f == 2)
                sid = next(v for f, w, v in np._pb_parse(frame) if f == 1)
                req = next((v for f, w, v in np._pb_parse(frame) if f == 2), None)
                if req is None:
                    cancelled.add(sid)
                    continue
                values = {f: v for f, w, v in np._pb_parse(req) if f in (1, 2, 4)}
                verb, path = values[1].decode(), values[2].decode()
                body = json.loads(values.get(4) or b"{}")
                self.requests.append((verb, path))
                if self._route(ws, sid, path, body, respond, chunk, push_events) == "stop":
                    return
        except Exception:  # noqa: BLE001 - client went away
            pass

    def _drop(self, ws, name) -> bool:
        if name in self.drop_on:
            self.drop_on.discard(name)
            ws.close_socket()
            return True
        return False

    def _route(self, ws, sid, path, body, respond, chunk, push_events):
        route = path.split("?")[0]
        ok = json.dumps({"ok": True}).encode()
        if route == "/health":
            busy = 0 if self.idle else 1
            respond(sid, 200, json.dumps({"active_turn_count": busy, "runtime_work": {"items": []}}).encode())
        elif route == "/chat/stream":
            if self.stream_status != 200:
                return respond(sid, self.stream_status, b"{}")
            self.prompts.append(body)
            if self.on_prompt:
                self.on_prompt(self, body)
            if self._drop(ws, "ack"):
                return "stop"
            respond(sid, 200, json.dumps({"session_id": body["session_id"]}).encode() + b"\n")
        elif route == "/chat/subscribe":
            respond(sid, 200, b"", "application/x-ndjson", end=False)
            threading.Thread(target=push_events, args=(sid,), daemon=True).start()
        elif route == "/chat/history":
            sent = [{"event_name": "message.user", "display_text": i["text"]}
                    for p in self.prompts for i in p["items"] if i["type"] == "text"]
            respond(sid, 200, json.dumps({"result": {"chat_events": sent + self.history if sent else []}}).encode())
        elif route == "/fs/write":
            old = self.written.get(body["path"], b"") if body["append"] else b""
            self.written[body["path"]] = old + base64.b64decode(body["data_base64"])
            respond(sid, 200, ok)
        elif route.startswith("/fs/raw/"):
            ctype, data = self.files.get(route[len("/fs/raw/"):], ("", None))
            if data is None:
                return respond(sid, 404, b"")
            respond(sid, 200, data[:1000], ctype, end=False)
            if self._drop(ws, "download"):
                return "stop"
            for i in range(1000, len(data), 90_000):
                chunk(sid, data[i:i + 90_000])
            chunk(sid, end=True)
        else:
            respond(sid, 200, ok)


def presentation(path: str, kind: str = "image", **extra) -> tuple[str, dict]:
    item = {"path": f"sandbox://{path}", "mime": "video/mp4" if kind == "video" else "image/webp", **extra}
    return "delta.presentation", {"data": {f"{kind}s": [item]}}


def done(text: str, mid: str = "m1") -> tuple[str, dict]:
    return "delta.message_done", {"message_id": mid, "display_text": text}


def append(text: str, mid: str = "m1", **extra) -> tuple[str, dict]:
    return "delta.text_append", {"message_id": mid, "text": text, **extra}


TURN_DONE = ("task.status", {"status": "completed", "active_subagent_count": 0})


def reply(text: str) -> dict:
    return {"event_name": "message.assistant", "display_text": text, "display_text_ready": True}
