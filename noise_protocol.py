"""Noise_XX_25519_AESGCM_SHA256 handshake and the small protobuf codec muse.ai puts on top of it.

Pure protocol code: no sockets, no HTTP, no account state. noise_client.py does the talking.

Adapted from HadesDev99/muse2api (MIT). The original loads the system libcrypto through ctypes,
which aborts the whole process on macOS ("loading libcrypto in an unsafe way"), so the primitives
come from the `cryptography` package here. When it is not installed NOISE_AVAILABLE is False and
the engine keeps using Chromium.
"""
from __future__ import annotations

import hashlib
import hmac
import os
import struct
import threading

try:
    from cryptography.exceptions import InvalidTag
    from cryptography.hazmat.primitives.asymmetric.x25519 import X25519PrivateKey, X25519PublicKey
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    NOISE_AVAILABLE = True
except Exception:  # noqa: BLE001 - missing or broken wheel: the engine falls back to Chromium
    NOISE_AVAILABLE = False


def x25519_keypair() -> tuple[bytes, bytes]:
    key = X25519PrivateKey.generate()
    return key.private_bytes_raw(), key.public_key().public_bytes_raw()


def x25519_dh(priv: bytes, peer_pub: bytes) -> bytes:
    return X25519PrivateKey.from_private_bytes(priv).exchange(X25519PublicKey.from_public_bytes(peer_pub))


def aes_gcm_encrypt(key: bytes, nonce: bytes, ad: bytes, pt: bytes) -> bytes:
    return AESGCM(key).encrypt(nonce, pt, ad or None)


def aes_gcm_decrypt(key: bytes, nonce: bytes, ad: bytes, ct_and_tag: bytes) -> bytes:
    try:
        return AESGCM(key).decrypt(nonce, ct_and_tag, ad or None)
    except InvalidTag:
        raise ValueError("AES-GCM authentication failed") from None


# ---------------------------------------------------------------------------
# Noise_XX_25519_AESGCM_SHA256 (initiator)
# ---------------------------------------------------------------------------
def _hkdf(ck: bytes, ikm: bytes) -> tuple[bytes, bytes]:
    temp = hmac.new(ck, ikm, hashlib.sha256).digest()
    o1 = hmac.new(temp, b"\x01", hashlib.sha256).digest()
    o2 = hmac.new(temp, o1 + b"\x02", hashlib.sha256).digest()
    return o1, o2


class CipherState:
    def __init__(self, key: bytes | None = None):
        self.key = key
        self.nonce = 0
        self._lock = threading.Lock()

    @staticmethod
    def _iv(n: int) -> bytes:
        return b"\x00\x00\x00\x00" + struct.pack(">Q", n)

    def encrypt_with_ad(self, ad: bytes, pt: bytes) -> bytes:
        if self.key is None:
            return pt
        with self._lock:
            n = self.nonce
            self.nonce += 1
            return aes_gcm_encrypt(self.key, self._iv(n), ad, pt)

    def decrypt_with_ad(self, ad: bytes, ct: bytes) -> bytes:
        if self.key is None:
            return ct
        with self._lock:
            n = self.nonce
            self.nonce += 1
            return aes_gcm_decrypt(self.key, self._iv(n), ad, ct)


class NoiseXX:
    def __init__(self):
        proto = b"Noise_XX_25519_AESGCM_SHA256"
        h = proto + b"\x00" * (32 - len(proto))
        self.ck = h
        self.h = hashlib.sha256(h).digest()
        self.cs = CipherState(None)
        self.e_priv = self.e_pub = None
        self.s_priv = self.s_pub = None
        self.re = self.rs = None

    def _mix_hash(self, data: bytes):
        self.h = hashlib.sha256(self.h + data).digest()

    def _mix_key(self, ikm: bytes):
        self.ck, k = _hkdf(self.ck, ikm)
        self.cs = CipherState(k)

    def _enc_and_hash(self, pt: bytes) -> bytes:
        ct = self.cs.encrypt_with_ad(self.h, pt)
        self._mix_hash(ct)
        return ct

    def _dec_and_hash(self, ct: bytes) -> bytes:
        pt = self.cs.decrypt_with_ad(self.h, ct)
        self._mix_hash(ct)
        return pt

    def write_msg1(self, payload: bytes) -> bytes:
        self.e_priv, self.e_pub = x25519_keypair()
        self._mix_hash(self.e_pub)
        return self.e_pub + self._enc_and_hash(payload)

    def read_msg2(self, msg: bytes) -> bytes:
        if len(msg) < 96:
            raise ValueError(f"Noise msg2 too short: {len(msg)}")
        self.re = msg[:32]
        self._mix_hash(self.re)
        self._mix_key(x25519_dh(self.e_priv, self.re))
        self.rs = self._dec_and_hash(msg[32:80])
        self._mix_key(x25519_dh(self.e_priv, self.rs))
        return self._dec_and_hash(msg[80:])

    def write_msg3(self, payload: bytes = b"") -> bytes:
        self.s_priv, self.s_pub = x25519_keypair()
        enc_s = self._enc_and_hash(self.s_pub)
        self._mix_key(x25519_dh(self.s_priv, self.re))
        return enc_s + self._enc_and_hash(payload)

    def split(self) -> tuple[CipherState, CipherState]:
        k1, k2 = _hkdf(self.ck, b"")
        return CipherState(k1), CipherState(k2)


# ---------------------------------------------------------------------------
# Minimal protobuf wire codec (NoiseTransportFrame + hatch.noise.*)
# ---------------------------------------------------------------------------
def _enc_varint(n: int) -> bytes:
    if n < 0:
        n &= (1 << 64) - 1
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _dec_varint(buf: bytes, pos: int) -> tuple[int, int]:
    val = shift = 0
    while True:
        b = buf[pos]
        pos += 1
        val |= (b & 0x7F) << shift
        if not (b & 0x80):
            return val, pos
        shift += 7


def _pb_varint(field: int, val: int) -> bytes:
    return _enc_varint((field << 3) | 0) + _enc_varint(val)


def _pb_bytes(field: int, data: bytes) -> bytes:
    return _enc_varint((field << 3) | 2) + _enc_varint(len(data)) + data


def _pb_parse(buf: bytes) -> list[tuple[int, int, bytes | int]]:
    pos, n = 0, len(buf)
    fields = []
    while pos < n:
        tag, pos = _dec_varint(buf, pos)
        fn, wt = tag >> 3, tag & 7
        if wt == 0:
            v, pos = _dec_varint(buf, pos)
            fields.append((fn, wt, v))
        elif wt == 2:
            ln, pos = _dec_varint(buf, pos)
            fields.append((fn, wt, buf[pos:pos + ln]))
            pos += ln
        elif wt == 5:
            fields.append((fn, wt, buf[pos:pos + 4]))
            pos += 4
        elif wt == 1:
            fields.append((fn, wt, buf[pos:pos + 8]))
            pos += 8
        else:
            raise ValueError(f"Unsupported protobuf wire type {wt}")
    return fields


def encode_transport_frames(service_req_bytes: bytes) -> list[bytes]:
    chunk_id = struct.unpack("<q", os.urandom(8))[0]
    max_chunk = 65489
    total = max(1, (len(service_req_bytes) + max_chunk - 1) // max_chunk)
    if total > 256:
        raise ValueError(f"Noise payload too large ({len(service_req_bytes)} bytes)")
    frames = []
    for idx in range(total):
        part = service_req_bytes[idx * max_chunk:(idx + 1) * max_chunk]
        frames.append(_pb_varint(1, chunk_id) + _pb_varint(2, idx) + _pb_varint(3, total) + _pb_bytes(4, part))
    return frames


def encode_http_request(stream_id: int, verb: str, path: str, headers: list[tuple[str, str]],
                        body: bytes = b"", end_body: bool = True, service: int = 0) -> bytes:
    app_req = bytearray()
    app_req += _pb_bytes(1, verb.encode("utf-8"))
    app_req += _pb_bytes(2, path.encode("utf-8"))
    for k, v in headers:
        app_req += _pb_bytes(3, _pb_bytes(1, k.encode("utf-8")) + _pb_bytes(2, v.encode("utf-8")))
    if body:
        app_req += _pb_bytes(4, body)
    if end_body:
        app_req += _pb_varint(5, 1)
    svc_frame = _pb_varint(1, stream_id) + _pb_bytes(2, bytes(app_req))
    return (_pb_varint(1, service) if service else b"") + _pb_bytes(2, svc_frame)


def decode_service_response(raw_service_resp: bytes) -> dict:
    payload = b""
    for fn, wt, v in _pb_parse(raw_service_resp):
        if fn == 1 and wt == 2:
            payload = v
    out: dict = {"stream_id": 0, "kind": None}
    for fn, wt, v in _pb_parse(payload):
        if fn == 1 and wt == 0:
            out["stream_id"] = v
        elif fn == 3 and wt == 2:
            resp = {"status": 0, "headers": [], "body": b"", "end_body": False}
            for rfn, rwt, rv in _pb_parse(v):
                if rfn == 1 and rwt == 0:
                    resp["status"] = rv
                elif rfn == 2 and rwt == 2:
                    hk = hv = ""
                    for hfn, hwt, hv_raw in _pb_parse(rv):
                        if hfn == 1 and hwt == 2:
                            hk = hv_raw.decode("utf-8", "replace")
                        elif hfn == 2 and hwt == 2:
                            hv = hv_raw.decode("utf-8", "replace")
                    resp["headers"].append((hk, hv))
                elif rfn == 3 and rwt == 2:
                    resp["body"] = rv
                elif rfn == 4 and rwt == 0:
                    resp["end_body"] = bool(rv)
            out["kind"] = "response"
            out["response"] = resp
        elif fn == 4 and wt == 2:
            bc = {"data": b"", "end_body": False}
            for bfn, bwt, bv in _pb_parse(v):
                if bfn == 1 and bwt == 2:
                    bc["data"] = bv
                elif bfn == 2 and bwt == 0:
                    bc["end_body"] = bool(bv)
            out["kind"] = "body_chunk"
            out["body_chunk"] = bc
        elif fn == 5 and wt == 2:
            rst = {"code": 0, "reason": ""}
            for rfn, rwt, rv in _pb_parse(v):
                if rfn == 1 and rwt == 0:
                    rst["code"] = rv
                elif rfn == 2 and rwt == 2:
                    rst["reason"] = rv.decode("utf-8", "replace")
            out["kind"] = "reset"
            out["reset"] = rst
    return out
