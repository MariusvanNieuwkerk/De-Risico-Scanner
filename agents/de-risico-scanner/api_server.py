import os
from typing import Any, Dict, Optional, Tuple

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import JSONResponse
from starlette.datastructures import UploadFile

from main import run_business_logic
from utils import (
    InMemoryTTLIdempotencyCache,
    canonicalize_text,
    sha256_canonical_text_hex,
    sha256_hex,
    upload_via_presigned_put,
    validate_timestamp_skew,
    verify_taskyard_signature,
    maybe_pdf_base64,
)


AGENT_SLUG = "de-risico-scanner"
MAX_UPLOAD_BYTES = 25 * 1024 * 1024
IDEMPOTENCY_TTL_SECONDS = 60 * 60

app = FastAPI(title="De Risico Scanner (Taskyard Agent)", version="1.0.0")
cache = InMemoryTTLIdempotencyCache(ttl_seconds=IDEMPOTENCY_TTL_SECONDS)


def _get_required_header(headers: Dict[str, str], name: str) -> str:
    v = headers.get(name)
    if not v:
        raise HTTPException(status_code=400, detail=f"Missing required header: {name}")
    return v


def _pick_input(form: Dict[str, Any]) -> Tuple[Optional[UploadFile], Optional[str]]:
    file_obj = form.get("transcript_file") or form.get("input_file")
    text = form.get("transcript_text") or form.get("input_text")
    return (file_obj if isinstance(file_obj, UploadFile) else None, text if isinstance(text, str) else None)


@app.post("/run")
async def run(request: Request) -> JSONResponse:
    headers = {k: v for k, v in request.headers.items()}

    ts = _get_required_header(headers, "x-taskyard-timestamp")
    idem_key = _get_required_header(headers, "x-taskyard-idempotency-key")
    sig_header = _get_required_header(headers, "x-taskyard-signature")

    ok_ts, ts_err = validate_timestamp_skew(ts, max_skew_seconds=300)
    if not ok_ts:
        raise HTTPException(status_code=401, detail=ts_err)

    cached = cache.get(idem_key)
    if cached:
        replay_headers = dict(cached.headers)
        replay_headers["X-Taskyard-Idempotent-Replay"] = "true"
        return JSONResponse(content=cached.body, status_code=cached.status_code, headers=replay_headers)

    form = await request.form()
    job_id = form.get("job_id")
    if not isinstance(job_id, str) or not job_id.strip():
        raise HTTPException(status_code=400, detail="Missing required form field: job_id")
    job_id = job_id.strip()

    completion_mode = form.get("completion_mode")
    completion_mode = completion_mode if isinstance(completion_mode, str) and completion_mode in ("review", "completed") else "review"

    upload_url = form.get("upload_url")
    upload_url = upload_url if isinstance(upload_url, str) and upload_url.strip() else None

    return_pdf_base64 = form.get("return_pdf_base64")
    return_pdf_base64 = str(return_pdf_base64).lower() in ("1", "true", "yes", "y") if return_pdf_base64 is not None else False

    input_file, input_text = _pick_input(form)
    input_file_bytes: Optional[bytes] = None
    input_filename: Optional[str] = None

    if input_file is not None:
        input_filename = input_file.filename
        input_file_bytes = await input_file.read()
        if len(input_file_bytes) > MAX_UPLOAD_BYTES:
            raise HTTPException(status_code=413, detail=f"File too large (max {MAX_UPLOAD_BYTES} bytes)")
        # Simple type gate (MVP): must be PDF by extension or declared content type.
        content_type = (input_file.content_type or "").lower()
        if not (
            content_type in ("application/pdf", "application/octet-stream", "")
            or (input_filename and input_filename.lower().endswith(".pdf"))
        ):
            raise HTTPException(status_code=415, detail="Unsupported file type. Please upload a PDF.")
        payload_sha256 = sha256_hex(input_file_bytes)
    elif isinstance(input_text, str) and input_text.strip():
        canonical_text = canonicalize_text(input_text)
        if len(canonical_text) > 250_000:
            raise HTTPException(status_code=422, detail="input_text too large (max 250k chars after cleaning)")
        payload_sha256 = sha256_canonical_text_hex(input_text)
    else:
        raise HTTPException(status_code=422, detail="Provide transcript_file/input_file or transcript_text/input_text")

    # Signature verification (required).
    if not verify_taskyard_signature(ts=ts, job_id=job_id, payload_sha256=payload_sha256, signature_header=sig_header):
        raise HTTPException(status_code=401, detail="Invalid Taskyard signature")

    # Business logic (extract/analyze/render PDF)
    try:
        analysis_payload, pdf_bytes, meta = run_business_logic(
            job_id=job_id,
            input_text=input_text if input_file_bytes is None else None,
            input_file_bytes=input_file_bytes,
            input_filename=input_filename,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Processing failed: {e}")

    out_content_type = "application/pdf"
    out_filename = f"risico-checklist-{job_id}.pdf"
    out_sha256 = sha256_hex(pdf_bytes)
    out_size = len(pdf_bytes)

    storage_meta: Dict[str, Any] = {"upload_url_used": False}
    if upload_url:
        ok_up, storage_meta = upload_via_presigned_put(
            upload_url=upload_url,
            data=pdf_bytes,
            content_type=out_content_type,
            timeout_seconds=30,
        )
        if not ok_up and not return_pdf_base64:
            # Hard fail if Taskyard asked us to upload, and we can't provide fallback content.
            raise HTTPException(status_code=502, detail=f"Upload failed: {storage_meta}")
    else:
        # If there is no upload_url, require base64 fallback.
        if not return_pdf_base64:
            raise HTTPException(status_code=422, detail="Missing upload_url. Set return_pdf_base64=true to receive pdf_base64 in response.")

    pdf_b64 = maybe_pdf_base64(data=pdf_bytes, enabled=return_pdf_base64)

    body: Dict[str, Any] = {
        "result_status": completion_mode,
        "analysis": {
            "summary": analysis_payload.get("summary", ""),
            "action_items": analysis_payload.get("action_items", []),
            "decisions": analysis_payload.get("decisions", []),
        },
        "output": {
            "content_type": out_content_type,
            "filename": out_filename,
            "sha256": out_sha256,
            "size_bytes": out_size,
            "storage": storage_meta,
        },
    }
    if pdf_b64 is not None:
        body["output"]["pdf_base64"] = pdf_b64

    # Cache response for idempotency replays.
    cache.set(idem_key, body=body, status_code=200, headers={})

    return JSONResponse(content=body, status_code=200)


@app.get("/healthz")
def healthz() -> Dict[str, Any]:
    return {"ok": True, "agent": AGENT_SLUG, "env": {"TASKYARD_SECRET_set": bool(os.getenv("TASKYARD_SECRET"))}}

