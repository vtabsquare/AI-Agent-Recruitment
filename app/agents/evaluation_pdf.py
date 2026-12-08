"""Phase 4 Evaluation Result PDF (dependency-free, same rendering approach as the Phase 3 live report).

Built ONLY from the validated structured evaluation + factual context. Never includes prompts, API keys, hidden test
cases, internal notes or other candidates' data.
"""
from __future__ import annotations

import textwrap
from datetime import datetime, timezone

from app.interview.pdf_report import _pdf_escape

NAVY, ORANGE, SLATE, MUTED = (15, 23, 42), (234, 88, 12), (71, 85, 105), (100, 116, 139)
GREEN, AMBER, RED = (5, 150, 105), (217, 119, 6), (220, 38, 38)
ASSESS_COLOR = {"EXCEEDS": GREEN, "MEETS": GREEN, "PARTIALLY_MEETS": AMBER, "DOES_NOT_MEET": RED,
                "INSUFFICIENT_EVIDENCE": MUTED, "NOT_APPLICABLE": MUTED, "INCOMPLETE": RED}


class _Doc:
    W, H, M = 612, 792, 40

    def __init__(self, header: str):
        self.header = header
        self.pages: list[list[str]] = []
        self.cur: list[str] = []
        self.y = 0.0

    @staticmethod
    def rgb(c: tuple[int, int, int]) -> str:
        return f"{c[0]/255:.3f} {c[1]/255:.3f} {c[2]/255:.3f}"

    def rect(self, x, y, w, h, fill):
        self.cur.append(f"{self.rgb(fill)} rg {x:.1f} {y:.1f} {w:.1f} {h:.1f} re f")

    def text(self, x, y, txt, *, bold=False, size=9.5, color=NAVY):
        f = "/F2" if bold else "/F1"
        self.cur.append(f"BT {f} {size} Tf {self.rgb(color)} rg 1 0 0 1 {x:.1f} {y:.1f} Tm "
                        f"({_pdf_escape(str(txt))}) Tj ET")

    def new_page(self, title: str | None = None, subtitle: str = ""):
        if self.cur:
            self.pages.append(self.cur)
        self.cur = []
        W, H, M = self.W, self.H, self.M
        if title:
            self.rect(0, H - 92, W, 92, NAVY)
            self.rect(0, H - 95, W, 3, ORANGE)
            self.text(M, H - 26, "VTAB SQUARE RECRUITMENT", bold=True, size=8.5, color=(253, 186, 116))
            self.text(M, H - 50, title, bold=True, size=15, color=(255, 255, 255))
            self.text(M, H - 70, subtitle, size=8.5, color=(203, 213, 225))
            self.y = H - 116
        else:
            self.rect(0, H - 28, W, 28, NAVY)
            self.text(M, H - 18, self.header, bold=True, size=8.5, color=(253, 186, 116))
            self.y = H - 52

    def need(self, h: float):
        if self.y - h < 52:
            self.new_page()

    def line(self, txt, *, bold=False, size=9.5, color=NAVY, indent=0.0, gap=13.0, width=100):
        for part in textwrap.wrap(str(txt), width=width) or [""]:
            self.need(gap)
            self.text(self.M + indent, self.y, part, bold=bold, size=size, color=color)
            self.y -= gap

    def heading(self, title: str):
        self.need(34)
        self.y -= 6
        self.rect(self.M, self.y - 4, 4, 15, ORANGE)
        self.text(self.M + 10, self.y, title, bold=True, size=11.5)
        self.y -= 10
        self.rect(self.M, self.y, self.W - 2 * self.M, 0.75, (226, 232, 240))
        self.y -= 14

    def bullets(self, items, empty="None recorded.", color=NAVY):
        items = [i for i in (items or []) if str(i).strip()]
        if not items:
            self.line(empty, color=MUTED, indent=8, size=9)
            return
        for it in items:
            self.line(f"- {it}", indent=8, size=9, gap=12, width=104, color=color)

    def render(self, footer: str) -> bytes:
        self.pages.append(self.cur)
        total = len(self.pages)
        W, M = self.W, self.M
        for i, pc in enumerate(self.pages, start=1):
            pc.append(f"0.886 0.910 0.941 rg {M} 34 {W - 2 * M} 0.75 re f")
            pc.append(f"BT /F1 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {M} 22 Tm ({_pdf_escape(footer)}) Tj ET")
            pc.append(f"BT /F2 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {W - M - 55} 22 Tm (Page {i} of {total}) Tj ET")
        objs: list[bytes] = [b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n"]
        kids = " ".join(f"{5 + i * 2} 0 R" for i in range(total))
        objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {total} >>\nendobj\n".encode("ascii"))
        objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
        objs.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n")
        for i, pc in enumerate(self.pages):
            pn, cn = 5 + i * 2, 6 + i * 2
            stream = "\n".join(pc).encode("latin-1", "replace")
            objs.append(f"{pn} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W} {self.H}] /Resources << /Font "
                        f"<< /F1 3 0 R /F2 4 0 R >> >> /Contents {cn} 0 R >>\nendobj\n".encode("ascii"))
            objs.append(f"{cn} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream
                        + b"\nendstream\nendobj\n")
        out = bytearray(b"%PDF-1.4\n")
        offs = []
        for o in objs:
            offs.append(len(out))
            out.extend(o)
        xref = len(out)
        out.extend(f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode("ascii"))
        for off in offs:
            out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
        out.extend(f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode("ascii"))
        return bytes(out)


def _fmt_score(v) -> str:
    return "-" if v is None else f"{float(v):g}"


def build_evaluation_pdf_bytes(ctx_info: dict, result: dict, *, report_version: int,
                               generated_at: datetime | None = None) -> bytes:
    """ctx_info: candidate/job/session facts. result: the validated structured evaluation output."""
    gen = (generated_at or datetime.now(timezone.utc).replace(tzinfo=None))
    d = _Doc("VTAB SQUARE  |  PHASE 4 INTERVIEW EVALUATION RESULT  |  CONFIDENTIAL")
    d.new_page("INTERVIEW EVALUATION RESULT (PHASE 4)",
               f"Generated {gen:%Y-%m-%d %H:%M} UTC  |  Report version {report_version}  |  Confidential")

    d.heading("1. Candidate & Interview")
    d.line(f"Candidate: {ctx_info.get('candidate_name') or '-'}   ({result.get('candidate_id') or '-'})", bold=True)
    d.line(f"Application: {result.get('application_id')}   |   Job: {ctx_info.get('job_title') or '-'} "
           f"({result.get('job_id') or '-'})")
    d.line(f"Interview round: {ctx_info.get('round_name') or '-'}   |   Session: {result.get('interview_session_id')}")
    d.line(f"Interview date: {ctx_info.get('interview_date') or '-'}   |   Duration: "
           f"{ctx_info.get('duration_minutes') or '-'} min   |   Questions presented / answered: "
           f"{ctx_info.get('questions_presented', '-')} / {ctx_info.get('questions_answered', '-')}")
    d.line(f"Evaluation rubric: {ctx_info.get('rubric_name') or '-'} ({result.get('rubric_id')} "
           f"{result.get('rubric_version')})   |   Evaluation: {ctx_info.get('evaluation_run_id')}", size=8.5,
           color=SLATE)
    d.line(f"Model: {ctx_info.get('model_name') or '-'}   |   Prompt: {ctx_info.get('prompt_version') or '-'}   |   "
           f"Phase 3 live score: {ctx_info.get('phase3_score') or '-'}", size=8.5, color=SLATE)

    d.heading("2. Executive Summary")
    d.line(result.get("overall_summary") or "-", width=105)
    d.line(f"Rubric weighted score: {ctx_info.get('weighted_score_text') or '-'}", bold=True, gap=15)

    d.heading("3. Competency Assessment")
    for c in result.get("criteria") or []:
        d.need(48)
        col = ASSESS_COLOR.get(c.get("assessment"), NAVY)
        d.line(f"{c.get('criterion_name')} [{c.get('criterion_id')}]", bold=True)
        d.line(f"Assessment: {c.get('assessment')}   |   Score: {_fmt_score(c.get('score'))} / "
               f"{ctx_info.get('scale_max', 10):g}   |   Evidence: {', '.join(c.get('evidence_references') or []) or '-'}",
               indent=10, size=8.5, color=col, bold=True, width=110)
        d.line(c.get("reasoning") or "-", indent=10, size=8.5, gap=11, width=112, color=SLATE)
        d.y -= 4

    d.heading("4. Evidence References & Answer Excerpts")
    excerpts = ctx_info.get("evidence_excerpts") or []
    if not excerpts:
        d.line("No answer evidence was recorded.", color=MUTED)
    for ex in excerpts:
        d.line(f"{ex.get('id')}  [{ex.get('mode')}]  Q: {ex.get('question')}", size=8.5, bold=True, width=112)
        d.line(f"Excerpt: {ex.get('excerpt') or '(no answer recorded)'}", indent=10, size=8, gap=10, width=118,
               color=SLATE)

    d.heading("5. Strengths Demonstrated")
    d.bullets(result.get("strengths"))
    d.heading("6. Areas Requiring Clarification or Development")
    d.bullets(result.get("development_areas"))

    d.heading("7. Coding Assessment")
    ca = result.get("coding_assessment") or {}
    d.line(f"Included: {'yes' if ca.get('included') else 'no'}   |   Assessment: {ca.get('assessment') or '-'}   |   "
           f"Evidence: {', '.join(ca.get('evidence_references') or []) or '-'}", bold=True,
           color=ASSESS_COLOR.get(ca.get("assessment"), NAVY), width=105)
    d.line(ca.get("test_summary") or "-", indent=8, size=9, width=105)
    for lim in ctx_info.get("coding_limitations") or []:
        d.line(f"Limitation: {lim}", indent=8, size=8.5, color=AMBER, width=110)

    d.heading("8. Missing Evidence, Unanswered Questions & Transcript Quality")
    d.bullets(result.get("missing_evidence"), empty="No missing evidence.")
    d.bullets(result.get("transcript_warnings"), empty="No transcript-quality warnings.", color=AMBER)
    d.line("Speech-recognition confidence and connectivity issues are reported as uncertainty only and are not "
           "treated as evidence of competence.", size=8, color=MUTED, width=115)

    d.heading("9. AI Recommendation - ADVISORY ONLY (NOT A FINAL HIRING DECISION)")
    d.line(f"Recommendation: {result.get('recommendation')}", bold=True, size=11, gap=15)
    d.line(result.get("recommendation_rationale") or "-", width=105)
    d.line("This recommendation was generated by an AI model against the approved rubric. It does not approve "
           "hiring or onboarding. An authorized admin must review the evidence and decide.", size=8.5, color=RED,
           width=110)

    d.heading("10. Human Review & Approval")
    d.line("Decision:   [ ] Approve onboarding    [ ] Decline onboarding    [ ] Further review    [ ] Clarification")
    d.line("Reviewer: ______________________________   Date: _______________   Report version: "
           f"{report_version}")
    d.line("Decisions are recorded only through the authenticated approval links / allowlisted email reply.",
           size=8, color=MUTED)
    d.line(f"Report generated {gen:%Y-%m-%d %H:%M:%S} UTC  |  version {report_version}", size=8, color=MUTED)
    return d.render("VTAB Square  |  Authorized Reviewer Copy Only  |  Advisory evaluation - not a hiring decision")
