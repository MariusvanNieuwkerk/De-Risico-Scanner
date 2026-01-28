import io
import re
from datetime import datetime
from typing import Any, Dict, List, Optional, Tuple

from pypdf import PdfReader
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer
from reportlab.platypus.flowables import HRFlowable

from utils import canonicalize_text


MAX_TRANSCRIPT_CHARS = 250_000


def extract_text_from_pdf_bytes(pdf_bytes: bytes) -> str:
    reader = PdfReader(io.BytesIO(pdf_bytes))
    parts: List[str] = []
    for page in reader.pages:
        try:
            parts.append(page.extract_text() or "")
        except Exception:
            parts.append("")
    return "\n".join(parts)


def clean_and_limit_text(text: str) -> Tuple[str, Dict[str, Any]]:
    meta: Dict[str, Any] = {}
    cleaned = canonicalize_text(text)
    cleaned = re.sub(r"[ \t]+", " ", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    if len(cleaned) > MAX_TRANSCRIPT_CHARS:
        meta["truncated"] = True
        meta["original_chars"] = len(cleaned)
        cleaned = cleaned[:MAX_TRANSCRIPT_CHARS]
    return cleaned, meta


def _unique_top(items: List[str], limit: int = 20) -> List[str]:
    seen = set()
    out: List[str] = []
    for it in items:
        s = it.strip()
        if not s:
            continue
        key = re.sub(r"\s+", " ", s.lower())
        if key in seen:
            continue
        seen.add(key)
        out.append(s)
        if len(out) >= limit:
            break
    return out


def _snippets_from_lines(lines: List[str], *, include_if: re.Pattern, limit: int = 30) -> List[str]:
    snippets: List[str] = []
    for i, line in enumerate(lines):
        if not line.strip():
            continue
        if include_if.search(line):
            before = lines[i - 1].strip() if i - 1 >= 0 else ""
            after = lines[i + 1].strip() if i + 1 < len(lines) else ""
            chunk = " ".join([p for p in [before, line.strip(), after] if p])
            chunk = re.sub(r"\s+", " ", chunk).strip()
            snippets.append(chunk)
    return _unique_top(snippets, limit=limit)


def analyze_tender_text(text: str) -> Dict[str, Any]:
    """
    Heuristic extraction (MVP):
    - Knock-Out criteria: "op straffe van uitsluiting", "minimumeis", "verplicht", etc.
    - Gunningscriteria: "gunningscriterium", "EMVI", "weging", "punten"
    - Deadlines/dates: dd-mm-yyyy / dd/mm/yyyy (+ context words)
    - Penalties: "boete", "korting", "sanctie", "schadevergoeding"
    """
    lines = [l.strip() for l in text.split("\n")]

    ko_re = re.compile(
        r"\b(op straffe van uitsluiting|uitsluiting|ongeldig verklaard|knock[- ]?out|minimumeis|geschiktheidseis|verplichte? (eis|vereiste)|moet\b|dient\b)\b",
        re.IGNORECASE,
    )
    gunning_re = re.compile(
        r"\b(gunningscriteri(um|a)|subgunningscriteri(um|a)|emvi|weging|punten?|score|beoordeling)\b",
        re.IGNORECASE,
    )
    boete_re = re.compile(
        r"\b(boete|boetebeding|sanctie|malus|korting|schadevergoeding|contractuele boete|opzeg(?:ging)?)\b",
        re.IGNORECASE,
    )

    date_re = re.compile(r"\b(\d{1,2}[-/]\d{1,2}[-/]\d{2,4})\b")
    time_re = re.compile(r"\b([01]?\d|2[0-3])[:.][0-5]\d\b")
    date_ctx_re = re.compile(
        r"\b(uiterlijk|deadline|sluit(?:ing)?|inschrijf|inlever|vragen|nota van inlichtingen|opening|start|eind)\b",
        re.IGNORECASE,
    )

    ko = _snippets_from_lines(lines, include_if=ko_re, limit=35)
    gunning = _snippets_from_lines(lines, include_if=gunning_re, limit=35)
    boetes = _snippets_from_lines(lines, include_if=boete_re, limit=25)

    dates: List[str] = []
    for i, line in enumerate(lines):
        if not line:
            continue
        if date_re.search(line) or time_re.search(line):
            if date_ctx_re.search(line) or (i > 0 and date_ctx_re.search(lines[i - 1])) or (i + 1 < len(lines) and date_ctx_re.search(lines[i + 1])):
                before = lines[i - 1] if i - 1 >= 0 else ""
                after = lines[i + 1] if i + 1 < len(lines) else ""
                chunk = " ".join([p for p in [before, line, after] if p]).strip()
                chunk = re.sub(r"\s+", " ", chunk)
                dates.append(chunk)
    dates = _unique_top(dates, limit=25)

    # Summary (MVP): counts + strongest signal.
    summary_parts = [
        f"Gevonden: {len(ko)} mogelijke Knock-Out/harde eisen, {len(gunning)} gunningscriteria-signalen, {len(dates)} datum/deadline vermeldingen en {len(boetes)} boete/sanctie vermeldingen."
    ]
    if ko[:1]:
        summary_parts.append(f"Sterk KO-signaal: “{ko[0]}”.")
    summary = " ".join(summary_parts)

    # Action items: pragmatic defaults; deadlines try to pick first.
    action_items = [
        {"who": "Bid manager", "what": "Valideer alle Knock-Out/harde eisen en map ze op bewijsstukken (certificaten, referenties, verklaringen).", "deadline": (dates[0] if dates else "Voor inschrijfdeadline")},
        {"who": "Legal/Contract", "what": "Check boeteclausules en aansprakelijkheid; bepaal of risico acceptabel is.", "deadline": (dates[1] if len(dates) > 1 else "Voor contracttekening")},
        {"who": "Project lead", "what": "Maak Go/No-Go beslissing en plan interne review voor indiening.", "deadline": (dates[0] if dates else "Binnen 24 uur")},
    ]

    decisions = [
        "Go/No-Go: review vereist op basis van gevonden harde eisen en deadlines.",
    ]

    return {
        "summary": summary,
        "ko_criteria": ko,
        "gunningscriteria": gunning,
        "important_dates": dates,
        "penalties": boetes,
        "action_items": action_items,
        "decisions": decisions,
    }


def render_checklist_pdf(*, job_id: str, analysis: Dict[str, Any]) -> bytes:
    buf = io.BytesIO()
    doc = SimpleDocTemplate(
        buf,
        pagesize=A4,
        leftMargin=18 * mm,
        rightMargin=18 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=f"De Risico Scanner - Checklist ({job_id})",
    )
    styles = getSampleStyleSheet()
    story: List[Any] = []

    now_str = datetime.utcnow().strftime("%Y-%m-%d %H:%M UTC")
    story.append(Paragraph(f"<b>De Risico Scanner</b> – Go/No-Go Checklist", styles["Title"]))
    story.append(Paragraph(f"Job: <b>{job_id}</b> • Gegenereerd: {now_str}", styles["Normal"]))
    story.append(Spacer(1, 8))
    story.append(HRFlowable(width="100%", thickness=1, color="black"))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Samenvatting</b>", styles["Heading2"]))
    story.append(Paragraph(analysis.get("summary", ""), styles["BodyText"]))
    story.append(Spacer(1, 10))

    def section(title: str, items: List[str]) -> None:
        story.append(Paragraph(f"<b>{title}</b>", styles["Heading2"]))
        if not items:
            story.append(Paragraph("Geen duidelijke vermeldingen gevonden (of tekstextractie was beperkt).", styles["BodyText"]))
        else:
            for it in items:
                story.append(Paragraph(f"- {it}", styles["BodyText"]))
        story.append(Spacer(1, 10))

    section("Knock-Out / Harde eisen (review)", analysis.get("ko_criteria", []))
    section("Gunningscriteria / EMVI signalen", analysis.get("gunningscriteria", []))
    section("Belangrijke data & deadlines (review)", analysis.get("important_dates", []))
    section("Boeteclausules / sancties (review)", analysis.get("penalties", []))

    story.append(Paragraph("<b>Actiepunten</b>", styles["Heading2"]))
    for ai in analysis.get("action_items", []):
        who = ai.get("who", "")
        what = ai.get("what", "")
        deadline = ai.get("deadline", "")
        story.append(Paragraph(f"- <b>{who}</b>: {what} <br/><i>Deadline</i>: {deadline}", styles["BodyText"]))
    story.append(Spacer(1, 10))

    story.append(Paragraph("<b>Beslissingen</b>", styles["Heading2"]))
    for d in analysis.get("decisions", []):
        story.append(Paragraph(f"- {d}", styles["BodyText"]))

    doc.build(story)
    return buf.getvalue()


def run_business_logic(
    *,
    job_id: str,
    input_text: Optional[str],
    input_file_bytes: Optional[bytes],
    input_filename: Optional[str],
) -> Tuple[Dict[str, Any], bytes, Dict[str, Any]]:
    """
    Pure logic: input -> extract -> analyze -> output bytes (PDF) + metadata.
    Returns: (analysis_payload, pdf_bytes, meta)
    """
    meta: Dict[str, Any] = {"input_filename": input_filename}

    if input_file_bytes is not None:
        extracted = extract_text_from_pdf_bytes(input_file_bytes)
        meta["extraction"] = {"type": "pdf", "pages_text_chars": len(extracted)}
        text, clean_meta = clean_and_limit_text(extracted)
        meta["cleaning"] = clean_meta
    elif input_text is not None:
        text, clean_meta = clean_and_limit_text(input_text)
        meta["cleaning"] = clean_meta
    else:
        raise ValueError("No input provided")

    analysis = analyze_tender_text(text)
    pdf_bytes = render_checklist_pdf(job_id=job_id, analysis=analysis)

    # Analysis fields required by Taskyard spec v1.
    analysis_payload = {
        "summary": analysis.get("summary", ""),
        "action_items": analysis.get("action_items", []),
        "decisions": analysis.get("decisions", []),
    }
    return analysis_payload, pdf_bytes, meta

