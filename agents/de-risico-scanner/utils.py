import base64
import hashlib
import hmac
import json
import os
import time
from dataclasses import dataclass
from typing import Any, Dict, Iterable, Optional, Tuple

import requests


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def canonicalize_text(text: str) -> str:
    # Taskyard canonical text rules (exact):
    # canonical_text = text.replace('\r\n','\n').replace('\r','\n').strip()
    return text.replace("\r\n", "\n").replace("\r", "\n").strip()


def sha256_canonical_text_hex(text: str) -> str:
    canonical = canonicalize_text(text)
    return sha256_hex(canonical.encode("utf-8"))


def constant_time_equals(a: str, b: str) -> bool:
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


def build_taskyard_message(ts: str, job_id: str, payload_sha256: str) -> str:
    # msg = "{ts}.POST./run.{job_id}.{payload_sha256}"
    return f"{ts}.POST./run.{job_id}.{payload_sha256}"


def hmac_sha256_hex(secret: str, message: str) -> str:
    return hmac.new(secret.encode("utf-8"), message.encode("utf-8"), hashlib.sha256).hexdigest()


def parse_signature_header(sig_header: str) -> Optional[str]:
    # Expected: "v1=<hex>"
    if not sig_header:
        return None
    parts = sig_header.split("=", 1)
    if len(parts) != 2:
        return None
    version, value = parts[0].strip(), parts[1].strip()
    if version != "v1" or not value:
        return None
    return value


def load_secrets_for_verification() -> Iterable[str]:
    """
    Verification strategy:
    - Try TASKYARD_SECRET first (single secret)
    - If TASKYARD_SECRETS is present (JSON map), also try all values (rotation support)
    """
    primary = os.getenv("TASKYARD_SECRET")
    if primary:
        yield primary

    secrets_json = os.getenv("TASKYARD_SECRETS")
    if secrets_json:
        try:
            mapping = json.loads(secrets_json)
            if isinstance(mapping, dict):
                for v in mapping.values():
                    if isinstance(v, str) and v:
                        yield v
        except Exception:
            # Ignore malformed TASKYARD_SECRETS for MVP; primary may still work.
            return


def verify_taskyard_signature(
    *,
    ts: str,
    job_id: str,
    payload_sha256: str,
    signature_header: str,
) -> bool:
    received = parse_signature_header(signature_header)
    if not received:
        return False

    msg = build_taskyard_message(ts, job_id, payload_sha256)
    for secret in load_secrets_for_verification():
        expected = hmac_sha256_hex(secret, msg)
        if constant_time_equals(expected, received):
            return True
    return False


def validate_timestamp_skew(ts: str, *, max_skew_seconds: int = 300) -> Tuple[bool, str]:
    try:
        ts_int = int(ts)
    except Exception:
        return False, "Invalid X-Taskyard-Timestamp"

    now = int(time.time())
    if abs(now - ts_int) > max_skew_seconds:
        return False, "X-Taskyard-Timestamp outside allowed clock skew"
    return True, ""


@dataclass
class CacheEntry:
    expires_at: float
    body: Dict[str, Any]
    status_code: int
    headers: Dict[str, str]


class InMemoryTTLIdempotencyCache:
    """
    MVP idempotency cache:
    - In-memory only
    - TTL based
    - Limitation: cache resets on process restart
    """

    def __init__(self, ttl_seconds: int = 3600) -> None:
        self.ttl_seconds = ttl_seconds
        self._store: Dict[str, CacheEntry] = {}

    def get(self, key: str) -> Optional[CacheEntry]:
        self._purge_expired()
        return self._store.get(key)

    def set(self, key: str, body: Dict[str, Any], status_code: int, headers: Optional[Dict[str, str]] = None) -> None:
        self._purge_expired()
        self._store[key] = CacheEntry(
            expires_at=time.time() + self.ttl_seconds,
            body=body,
            status_code=status_code,
            headers=headers or {},
        )

    def _purge_expired(self) -> None:
        now = time.time()
        expired = [k for k, v in self._store.items() if v.expires_at <= now]
        for k in expired:
            self._store.pop(k, None)


def upload_via_presigned_put(
    *,
    upload_url: str,
    data: bytes,
    content_type: str,
    timeout_seconds: int = 30,
) -> Tuple[bool, Dict[str, Any]]:
    try:
        resp = requests.put(
            upload_url,
            data=data,
            headers={"Content-Type": content_type},
            timeout=timeout_seconds,
        )
        ok = 200 <= resp.status_code < 300
        meta: Dict[str, Any] = {
            "upload_url_used": True,
            "upload_status_code": resp.status_code,
        }
        etag = resp.headers.get("ETag") or resp.headers.get("etag")
        if etag:
            meta["etag"] = etag
        return ok, meta
    except Exception as e:
        return False, {"upload_url_used": True, "error": str(e)}


def maybe_pdf_base64(*, data: bytes, enabled: bool) -> Optional[str]:
    if not enabled:
        return None
    return base64.b64encode(data).decode("ascii")

