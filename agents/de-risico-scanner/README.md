## De Risico Scanner (Taskyard agent)

Upload een aanbestedingsleidraad (PDF) en krijg direct een **Go/No-Go checklist** met:
- **Knock-Out / harde eisen** (potentiële uitsluitingscriteria)
- **Gunningscriteria (EMVI) signalen**
- **Belangrijke data & deadlines**
- **Boeteclausules / sancties**

De output is een **PDF** die de agent bij voorkeur uploadt via een **presigned `upload_url`** (Taskyard Webhook Spec v1).

---

## Files
- `api_server.py`: FastAPI server met `POST /run` (exact `/run`, geen trailing slash)
- `main.py`: business logic (PDF→text → analyse → checklist-PDF)
- `utils.py`: signing, hashing, idempotency cache, upload helper
- `agent.json`: machine-leesbare agent spec
- `Dockerfile`, `requirements.txt`

---

## Environment variables
- **`TASKYARD_SECRET`** (verplicht): webhook secret zoals Taskyard het toont

Optioneel (key rotation):
- `TASKYARD_SECRETS`: JSON map met meerdere secrets, bv `{"old":"...","new":"..."}`  
  Verificatie probeert `TASKYARD_SECRET` en daarna alle values uit `TASKYARD_SECRETS`.

---

## Local run (dev)

```bash
cd "agents/de-risico-scanner"
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
uvicorn api_server:app --host 0.0.0.0 --port 8080
```

Health check:

```bash
curl -s "http://localhost:8080/healthz"
```

---

## Docker run

```bash
cd "agents/de-risico-scanner"
docker build -t de-risico-scanner-agent .
docker run --rm -p 8080:8080 -e TASKYARD_SECRET="replace-me" de-risico-scanner-agent
```

---

## Taskyard signing (Webhook Spec v1)

### Payload hashing
- **File**: `payload_sha256 = sha256(raw_file_bytes)`
- **Text**:
  - `canonical_text = text.replace('\r\n','\n').replace('\r','\n').strip()`
  - `payload_sha256 = sha256(utf8(canonical_text))`

### Message
`msg = "{ts}.POST./run.{job_id}.{payload_sha256}"`

### Signature
`X-Taskyard-Signature: v1=<hex(hmac_sha256(TASKYARD_SECRET, msg))>`

---

## Example request (multipart) + signature (Python helper)

Zet eerst:

```bash
export TASKYARD_SECRET="replace-me"
```

Python helper om headers te genereren:

```bash
python - <<'PY'
import hashlib, hmac, os, time
job_id = "contract_123"
ts = str(int(time.time()))
with open("sample.pdf","rb") as f:
    raw = f.read()
payload_sha256 = hashlib.sha256(raw).hexdigest()
msg = f"{ts}.POST./run.{job_id}.{payload_sha256}"
sig = hmac.new(os.environ["TASKYARD_SECRET"].encode(), msg.encode(), hashlib.sha256).hexdigest()
print("X-Taskyard-Timestamp:", ts)
print("X-Taskyard-Idempotency-Key:", job_id)
print("X-Taskyard-Signature:", "v1="+sig)
PY
```

Curl (PDF upload) met presigned `upload_url` (hier als placeholder):

```bash
curl -sS -X POST "http://localhost:8080/run" \
  -H "X-Taskyard-Timestamp: <ts>" \
  -H "X-Taskyard-Idempotency-Key: contract_123" \
  -H "X-Taskyard-Signature: v1=<sig>" \
  -F "job_id=contract_123" \
  -F "completion_mode=review" \
  -F "upload_url=https://example.com/presigned-put" \
  -F "transcript_file=@sample.pdf;type=application/pdf"
```

Zonder `upload_url` (fallback naar response):

```bash
curl -sS -X POST "http://localhost:8080/run" \
  -H "X-Taskyard-Timestamp: <ts>" \
  -H "X-Taskyard-Idempotency-Key: contract_123" \
  -H "X-Taskyard-Signature: v1=<sig>" \
  -F "job_id=contract_123" \
  -F "return_pdf_base64=true" \
  -F "transcript_file=@sample.pdf;type=application/pdf"
```

---

## Idempotency (MVP)
- Binnenkomende requests met dezelfde `X-Taskyard-Idempotency-Key` krijgen **exact dezelfde JSON response body** terug.
- De agent zet bij replay: `X-Taskyard-Idempotent-Replay: true`
- TTL: **1 uur** in-memory (limitaties: reset bij restart / autoscaling)

---

## Test plan
- **Happy path**: file → upload_url → response `200` + upload ok
- **Replay**: zelfde idempotency key → header `X-Taskyard-Idempotent-Replay: true`
- **Expired timestamp**: > ±300s → `401`
- **Invalid signature** → `401`
- **Too large / wrong type** → `413` / `415` / `422`

