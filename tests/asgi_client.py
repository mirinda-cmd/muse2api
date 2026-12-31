"""Send one request through the real ASGI app (auth, routing, serialization) without a server."""
import asyncio
import json
from types import SimpleNamespace


async def _request(app, method, path, payload, headers):
    raw = b"" if payload is None else payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    path, _, query = path.partition("?")
    scope = {"type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1", "method": method,
             "scheme": "http", "path": path, "raw_path": path.encode(), "query_string": query.encode(),
             "root_path": "", "client": ("127.0.0.1", 1), "server": ("gw.test", 80),
             "headers": [(b"host", b"gw.test"), (b"content-type", b"application/json"),
                         (b"content-length", str(len(raw)).encode())]
             + [(k.lower().encode(), v.encode()) for k, v in headers.items()]}
    out = SimpleNamespace(status=0, headers={}, body=b"")
    sent, done = [False], asyncio.Event()

    async def receive():
        if sent[0]:
            await done.wait()
            return {"type": "http.disconnect"}
        sent[0] = True
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(message):
        if message["type"] == "http.response.start":
            out.status = message["status"]
            out.headers = {k.decode().lower(): v.decode() for k, v in message["headers"]}
        elif message["type"] == "http.response.body":
            out.body += message.get("body", b"")
            if not message.get("more_body"):
                done.set()

    await app(scope, receive, send)
    out.text = out.body.decode("utf-8", "replace")
    return out


def request(app, method, path, payload=None, key="test-key", **headers):
    auth = {"Authorization": f"Bearer {key}"} if key else {}
    out = asyncio.run(_request(app, method, path, payload,
                               {**auth, **{k.replace("_", "-"): v for k, v in headers.items()}}))
    out.json = lambda: json.loads(out.body)
    # data: lines of an event stream, comments excluded
    out.events = lambda: [json.loads(line[6:]) for line in out.text.splitlines()
                          if line.startswith("data: ") and line != "data: [DONE]"]
    return out
