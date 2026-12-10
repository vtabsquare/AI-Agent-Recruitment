"""Dependency-free PDF for the live Jitsi interview AI Evaluation Report."""
from __future__ import annotations

import textwrap
from datetime import datetime, timezone

from app.interview.pdf_report import _pdf_escape


def build_live_interview_pdf_bytes(ev: dict) -> bytes:
    W, H, M = 612, 792, 40
    CW = W - 2 * M
    pages: list[list[str]] = []
    cur: list[str] = []
    y = 0.0

    def rgb(c: tuple[int, int, int]) -> str:
        return f"{c[0]/255:.3f} {c[1]/255:.3f} {c[2]/255:.3f}"

    def rect(x, ry, rw, rh, fill):
        cur.append(f"{rgb(fill)} rg {x:.1f} {ry:.1f} {rw:.1f} {rh:.1f} re f")

    def text(x, ty, txt, *, bold=False, size=9.5, color=(15, 23, 42)):
        f = "/F2" if bold else "/F1"
        cur.append(f"BT {f} {size} Tf {rgb(color)} rg 1 0 0 1 {x:.1f} {ty:.1f} Tm ({_pdf_escape(str(txt))}) Tj ET")

    def new_page(first: bool = False):
        nonlocal cur, y
        if cur:
            pages.append(cur)
        cur = []
        if first:
            rect(0, H - 92, W, 92, (15, 23, 42))
            rect(0, H - 95, W, 3, (234, 88, 12))
            text(M, H - 26, "VTAB SQUARE RECRUITMENT", bold=True, size=8.5, color=(253, 186, 116))
            text(M, H - 50, "LIVE INTERVIEW - AI EVALUATION REPORT", bold=True, size=16, color=(255, 255, 255))
            text(M, H - 70, f"Generated: {datetime.now(timezone.utc):%Y-%m-%d %H:%M UTC}  |  Confidential",
                 size=8.5, color=(203, 213, 225))
            y = H - 116
        else:
            rect(0, H - 28, W, 28, (15, 23, 42))
            text(M, H - 18, "VTAB SQUARE  |  LIVE INTERVIEW AI EVALUATION REPORT", bold=True, size=8.5,
                 color=(253, 186, 116))
            y = H - 52

    def need(h: float):
        if y - h < 52:
            new_page()

    def line(txt, *, bold=False, size=9.5, color=(15, 23, 42), indent=0.0, gap=13.0, width=100):
        nonlocal y
        for part in textwrap.wrap(str(txt), width=width) or [""]:
            need(gap)
            text(M + indent, y, part, bold=bold, size=size, color=color)
            y -= gap

    def heading(title: str):
        nonlocal y
        need(32)
        y -= 6
        rect(M, y - 4, 4, 15, (234, 88, 12))
        text(M + 10, y, title, bold=True, size=11.5)
        y -= 10
        rect(M, y, CW, 0.75, (226, 232, 240))
        y -= 14

    new_page(first=True)
    heading("1. Candidate Information")
    line(f"Candidate: {ev.get('candidate_name') or '-'}   |   Email: {ev.get('candidate_email') or '-'}", bold=True)
    line(f"Applied Role: {ev.get('job_title') or '-'}   |   Experience Level: {ev.get('experience_level') or '-'}")
    line(f"Session ID: {ev.get('session_id')}   |   Recruiter: {ev.get('recruiter_name') or '-'}")
    m = ev.get("meeting") or {}
    line(f"Interview Date: {(m.get('started_at') or ev.get('generated_at') or '-')[:19]}  ->  {(m.get('ended_at') or '-')[:19]}   ({m.get('duration_minutes') or '-'} min)",
         color=(71, 85, 105), size=8.5)

    heading("2. Interview Performance Summary")
    rec = ev.get("recommendation") or "-"
    col = {"FIT": (5, 150, 105), "NEEDS FURTHER TECHNICAL EVALUATION": (217, 119, 6)}.get(rec, (220, 38, 38))
    line(f"Total Marks: {ev.get('total_score', 0)} / {ev.get('max_score', 0)}   ({ev.get('overall_pct', 0)}%)   |   Average: {ev.get('average_score', 0)} / 10",
         bold=True, size=11.5, gap=16)
    line(f"Total Asked: {ev.get('questions_presented', 0)} (Verbal: {ev.get('verbal_count', 0)}, Coding: {ev.get('coding_count', 0)})"
         f"   |   Answered: {ev.get('questions_answered', 0)}   |   Unanswered: {ev.get('questions_unanswered', 0)}"
         f"   |   Selected Not Asked (Excluded): {ev.get('selected_not_asked', 0)}")
    line(f"Verbal Score: {ev.get('verbal_score', 0)} / {ev.get('verbal_max', 0)}   |   "
         f"Coding Score: {ev.get('coding_score', 0)} / {ev.get('coding_max', 0)}")
    line(f"Correct: {ev.get('correct_count', 0)}   |   Partially Correct: {ev.get('partially_correct_count', 0)}   |   Incorrect: {ev.get('wrong_count', 0)}")

    heading("3A. Verbal Interview Evaluation")
    vqs = ev.get("verbal_questions") if ev.get("verbal_questions") is not None else [q for q in (ev.get("per_question") or []) if q.get("question_mode") != "CODING"]
    for q in vqs:
        need(60)
        res = q.get("result") or "-"
        st_lbl = q.get("status") or "ANSWERED"
        rc = (5, 150, 105) if res == "Correct" else ((220, 38, 38) if res in ("Wrong", "UNANSWERED") else (217, 119, 6))
        pct = q.get("semantic_match_pct")
        line(f"Q{q.get('order_index')}. [{q.get('difficulty')}] {q.get('question')}", bold=True, width=95)
        line(f"Status: {st_lbl}   |   Result: {res}   |   Match: {pct if pct is not None else '-'}%   |   Score: {q.get('marks') or 0}/10",
             color=rc, indent=10, bold=True, size=9)
        line(f"Candidate Answer: {q.get('candidate_answer') or 'No answer provided'}", indent=10, size=8.5, gap=11, width=110)
        line(f"AI Reference Answer: {q.get('reference_answer_summary') or '-'}", indent=10, size=8, gap=10,
             color=(71, 85, 105), width=118)
        line(f"AI Feedback: {q.get('ai_feedback') or '-'}", indent=10, size=8, gap=10, color=(71, 85, 105), width=118)
        y -= 5
    if not vqs:
        line("No verbal questions were asked during this interview.", color=(100, 116, 139))

    heading("3B. Coding Interview Evaluation")
    cqs = ev.get("coding_questions") if ev.get("coding_questions") is not None else [q for q in (ev.get("per_question") or []) if q.get("question_mode") == "CODING"]
    for q in cqs:
        need(70)
        res = q.get("result") or "-"
        st_lbl = q.get("status") or "ANSWERED"
        rc = (5, 150, 105) if res == "Correct" else ((220, 38, 38) if res in ("Wrong", "UNANSWERED") else (217, 119, 6))
        cev = q.get("code_evaluation") or {}
        exec_info = f"{cev.get('execution_status', '-')}"
        if cev.get("tests_total"):
            exec_info += f" ({cev.get('tests_passed', 0)}/{cev.get('tests_total', 0)} tests)"
        line(f"Q{q.get('order_index')}. [{q.get('difficulty')} | {q.get('programming_language') or 'code'}] {q.get('question')}", bold=True, width=95)
        line(f"Status: {st_lbl}   |   Result: {res}   |   Execution: {exec_info}   |   Score: {q.get('marks') or 0}/10",
             color=rc, indent=10, bold=True, size=9)
        line(f"Submitted Code: {(q.get('submitted_code') or q.get('candidate_answer') or 'No code submitted')[:500]}", indent=10, size=8, gap=10, width=115)
        if q.get("reference_code"):
            line(f"Reference Solution: {q['reference_code'][:400]}", indent=10, size=8, gap=10, color=(71, 85, 105), width=118)
        line(f"AI Code Evaluation: {q.get('ai_feedback') or '-'}", indent=10, size=8, gap=10, color=(71, 85, 105), width=118)
        y -= 5
    if not cqs:
        line("No coding questions were asked during this interview.", color=(100, 116, 139))

    heading("4. Performance Breakdown")
    for cat_name, cat_val in (ev.get("performance_breakdown") or {}).items():
        line(f"{cat_name}: {cat_val} / 10", indent=8, size=9)
    p = ev.get("proctoring") or {}
    line(f"Tab-switch / window-leave events: {p.get('tab_switch_count', 0)} (limit {p.get('limit')})"
         + ("  -  FLAGGED FOR REVIEW" if p.get("flagged") else ""),
         bold=True, color=(220, 38, 38) if p.get("flagged") else (15, 23, 42), indent=8)

    ap = ev.get("autopilot") or {}
    if ap:
        heading("4A. AI Auto-Pilot Weighted Evaluation")
        for c in ap.get("categories") or []:
            val = f"{c['pct']}%" if c.get("pct") is not None else ("not scored" if c["key"] == "education"
                                                                  else "no evidence")
            line(f"{c['label']} (weight {c['weight']:g}, {c['priority']}): {val}", indent=8, size=9)
        line(f"Overall weighted score: {ap.get('overall_pct')}%  |  Performance: {ap.get('performance_category')}  |"
             f"  AI Recommendation: {ap.get('recommendation')}", bold=True, indent=8, size=9.5)
        line(f"Recruiter review: {'Moved to Manual Review (score at or above ' if ap.get('route') == 'MANUAL_REVIEW' else 'Below the Manual Review threshold (' if ap.get('route') != 'INSUFFICIENT_EVIDENCE' else 'Manual Review - insufficient evidence ('}"
             f"{ap.get('threshold_pct', 0):g}%)", indent=8, size=9)
        for r_ in ap.get("rationale") or []:
            line(f"- {r_}", indent=8, size=8.5, gap=11, width=105)

    heading("5. AI Final Recommendation")
    line(f"Final Score: {ev.get('overall_pct', 0)}%   |   Average: {ev.get('average_score', 0)}/10   |   Recommendation: {rec}",
         bold=True, size=11, color=col, gap=15)
    if ev.get("ai_reason"):
        line(f"AI Reason: {ev['ai_reason']}", size=9, gap=12, width=105)
    if ev.get("strengths"):
        line("Strengths: " + "; ".join(ev["strengths"]), size=8.5, gap=11, width=110)
    if ev.get("weaknesses"):
        line("Weaknesses: " + "; ".join(ev["weaknesses"]), size=8.5, gap=11, width=110)
    if ev.get("missing_skills"):
        line("Missing Technical Skills: " + ", ".join(ev["missing_skills"]), size=8.5, gap=11, width=110)
    if ev.get("areas_for_improvement"):
        line("Areas Requiring Improvement: " + "; ".join(ev["areas_for_improvement"]), size=8.5, gap=11, width=110)

    pages.append(cur)
    total = len(pages)
    for i, pc in enumerate(pages, start=1):
        pc.append(f"0.886 0.910 0.941 rg {M} 34 {CW} 0.75 re f")
        pc.append(f"BT /F1 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {M} 22 Tm (VTAB Square  |  Authorized Reviewer Copy Only) Tj ET")
        pc.append(f"BT /F2 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {W - M - 55} 22 Tm (Page {i} of {total}) Tj ET")

    objs: list[bytes] = [
        b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n",
    ]
    kids = " ".join(f"{5 + i * 2} 0 R" for i in range(total))
    objs.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {total} >>\nendobj\n".encode("ascii"))
    objs.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    objs.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n")
    for i, pc in enumerate(pages):
        pn, cn = 5 + i * 2, 6 + i * 2
        stream = "\n".join(pc).encode("latin-1", "replace")
        objs.append(f"{pn} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W} {H}] /Resources << /Font << /F1 3 0 R "
                    f"/F2 4 0 R >> >> /Contents {cn} 0 R >>\nendobj\n".encode("ascii"))
        objs.append(f"{cn} 0 obj\n<< /Length {len(stream)} >>\nstream\n".encode("ascii") + stream + b"\nendstream\nendobj\n")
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
