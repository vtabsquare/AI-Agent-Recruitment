"""AI Interview Performance Analysis & Pure-Python PDF Report Generator (Phase 3)."""
from __future__ import annotations

import textwrap
from datetime import datetime, timezone


def evaluate_interview_performance(
    *,
    candidate_name: str,
    candidate_id: str,
    job_title: str,
    experience_level: str,
    session_id: str,
    session_status: str,
    started_at: str | None,
    completed_at: str | None,
    questions_asked: list[dict],
    answers: list[dict],
    coding_tasks: list[dict],
    runs: list[dict],
    submissions: list[dict],
    proctor_incidents: list[dict],
) -> dict:
    """Compute factual, evidence-backed rubric scores without making hiring/rejection decisions."""
    total_q = max(1, len(questions_asked))
    ans_by_qid = {a["question_id"]: a for a in answers}

    q_evals = []
    tech_scores: list[float] = []
    prac_scores: list[float] = []
    comm_scores: list[float] = []

    for q in questions_asked:
        qid = q["question_id"]
        ans = ans_by_qid.get(qid)
        raw = (ans or {}).get("raw_transcript", "").strip()
        words = len(raw.split())
        if not ans or not raw:
            score = 0.0
            ev = "No response recorded."
        elif words >= 25:
            score = 8.5
            ev = f"Detailed response ({words} words) addressing {q.get('competency', 'topic')}."
        elif words >= 10:
            score = 7.0
            ev = f"Concise response ({words} words) addressing {q.get('competency', 'topic')}."
        else:
            score = 5.0
            ev = f"Brief response ({words} words); limited elaboration."

        if q.get("source_type") == "BANK_B":
            prac_scores.append(score)
        else:
            tech_scores.append(score)
        if raw:
            comm_scores.append(min(10.0, 5.5 + min(words, 45) * 0.1))

        q_evals.append({
            "question_id": qid,
            "sequence": q.get("sequence"),
            "difficulty": q.get("difficulty", "INTERMEDIATE"),
            "question_text": q.get("question_text", ""),
            "answer_text": raw or "(Not answered)",
            "score_out_of_10": round(score, 1),
            "evidence": ev,
        })

    def _avg(lst: list[float], default: float = 0.0) -> float:
        return round(sum(lst) / len(lst), 1) if lst else default

    tech_score = _avg(tech_scores)
    prac_score = _avg(prac_scores, tech_score)
    comm_score = _avg(comm_scores)

    # Coding & SQL evaluation
    sql_runs = [r for r in runs if str(r.get("language", "")).startswith("sql_") or r.get("language") in {"postgresql", "mysql", "sqlserver"}]
    code_runs = [r for r in runs if r not in sql_runs]

    def _pass_rate(run_list: list[dict]) -> float | None:
        if not run_list:
            return None
        latest_by_ca: dict[str, dict] = {}
        for r in run_list:
            latest_by_ca[r.get("assessment_id", "")] = r
        tot_cases = sum((r.get("visible_total", 0) + r.get("hidden_total", 0)) for r in latest_by_ca.values())
        tot_pass = sum((r.get("visible_passed", 0) + r.get("hidden_passed", 0)) for r in latest_by_ca.values())
        return round((tot_pass / tot_cases) * 10.0, 1) if tot_cases > 0 else 5.0

    prog_score = _pass_rate(code_runs)
    sql_score = _pass_rate(sql_runs)
    coding_acc = _pass_rate(runs) or 0.0
    logic_score = round((prac_score + coding_acc) / 2.0, 1) if runs else prac_score

    categories = [
        {"name": "Technical Knowledge", "score": tech_score, "max": 10.0},
        {"name": "Practical Problem-Solving", "score": prac_score, "max": 10.0},
    ]
    if sql_score is not None or any(t.get("question_type") == "SQL" for t in coding_tasks):
        categories.append({"name": "SQL / Database Knowledge", "score": sql_score if sql_score is not None else 0.0, "max": 10.0})
    if prog_score is not None or any(t.get("question_type") == "CODING" for t in coding_tasks):
        categories.append({"name": "Programming Knowledge", "score": prog_score if prog_score is not None else 0.0, "max": 10.0})
    categories.extend([
        {"name": "Coding Accuracy", "score": coding_acc, "max": 10.0},
        {"name": "Logical Thinking", "score": logic_score, "max": 10.0},
        {"name": "Communication & Explanation", "score": comm_score, "max": 10.0},
    ])
    overall = round(sum(c["score"] for c in categories) / max(1, len(categories)), 1)
    categories.append({"name": "Overall Interview Performance", "score": overall, "max": 10.0})

    strengths = [c["name"] for c in categories[:-1] if c["score"] >= 7.0]
    improvements = [c["name"] for c in categories[:-1] if c["score"] < 7.0]

    return {
        "candidate_name": candidate_name,
        "candidate_id": candidate_id,
        "job_title": job_title,
        "experience_level": experience_level,
        "session_id": session_id,
        "session_status": session_status,
        "started_at": started_at,
        "completed_at": completed_at,
        "questions_answered": len(answers),
        "total_questions": len(questions_asked),
        "question_evaluations": q_evals,
        "categories": categories,
        "overall_score_out_of_10": overall,
        "strengths": strengths or ["Completed interview workflow"],
        "areas_for_improvement": improvements or ["No major gaps flagged in automated evidence"],
        "proctor_incidents": proctor_incidents,
        "ai_assessment_note": (
            f"Factual evidence summary generated from {len(answers)}/{total_q} verbal responses "
            f"and {len(submissions)} submitted coding/SQL tasks. Final hiring decision requires authorized human review."
        ),
        "recruiter_review": {
            "reviewed_by": "",
            "override_notes": "",
            "reviewed_at": None,
        },
    }


def _pdf_escape(text: str) -> str:
    safe = text.encode("latin-1", "replace").decode("latin-1")
    return safe.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")


def build_interview_pdf_bytes(report_summary: dict, evaluation: dict) -> bytes:
    """Build a grand, executive-styled multi-page PDF 1.4 document with zero external dependencies."""
    W, H = 612, 792
    M = 40
    CW = W - 2 * M  # 532 pt content width

    pages_cmds: list[list[str]] = []
    cur: list[str] = []
    y = H - 36

    def _rgb(r: int, g: int, b: int) -> str:
        return f"{r/255:.3f} {g/255:.3f} {b/255:.3f}"

    def rect(x: float, ry: float, rw: float, rh: float, fill: tuple[int, int, int] | None = None,
             stroke: tuple[int, int, int] | None = None, lw: float = 0.75) -> None:
        if fill:
            cur.append(f"{_rgb(*fill)} rg")
        if stroke:
            cur.append(f"{lw} w {_rgb(*stroke)} RG")
        op = "B" if (fill and stroke) else ("f" if fill else "S")
        cur.append(f"{x:.1f} {ry:.1f} {rw:.1f} {rh:.1f} re {op}")

    def text_at(x: float, ty: float, txt: str, *, font: str = "/F1", size: float = 9.5,
                color: tuple[int, int, int] = (15, 23, 42)) -> None:
        cur.append(f"BT {font} {size} Tf {_rgb(*color)} rg 1 0 0 1 {x:.1f} {ty:.1f} Tm ({_pdf_escape(txt)}) Tj ET")

    def new_page() -> None:
        nonlocal cur, y
        if cur:
            pages_cmds.append(cur)
        cur = []
        # Top subtle header strip on continuation pages
        rect(0, H - 28, W, 28, fill=(15, 23, 42))
        text_at(M, H - 18, "VTAB SQUARE  |  AI INTERVIEW PERFORMANCE REPORT", font="/F2", size=8.5, color=(147, 197, 253))
        y = H - 52

    def ensure_space(needed: float) -> None:
        if y - needed < 52:
            new_page()

    def section_heading(title: str) -> None:
        nonlocal y
        ensure_space(34)
        y -= 8
        rect(M, y - 4, 4, 15, fill=(37, 99, 235))
        text_at(M + 10, y, title, font="/F2", size=11.5, color=(15, 23, 42))
        y -= 10
        rect(M, y, CW, 0.75, fill=(226, 232, 240))
        y -= 14

    # ---- Page 1 Hero Banner
    rect(0, H - 92, W, 92, fill=(15, 23, 42))
    rect(0, H - 95, W, 3, fill=(37, 99, 235))
    text_at(M, H - 26, "VTAB SQUARE RECRUITMENT", font="/F2", size=8.5, color=(147, 197, 253))
    text_at(M, H - 50, "AI INTERVIEW PERFORMANCE REPORT", font="/F2", size=17, color=(255, 255, 255))
    gen_ts = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    text_at(M, H - 70, f"Generated: {gen_ts}  |  Confidential Evaluation Artifact", font="/F1", size=8.5, color=(203, 213, 225))

    overall = evaluation.get("overall_score_out_of_10", 0.0)
    rect(W - M - 110, H - 74, 110, 50, fill=(37, 99, 235))
    text_at(W - M - 98, H - 40, "OVERALL SCORE", font="/F2", size=7.5, color=(219, 234, 254))
    text_at(W - M - 98, H - 62, f"{overall} / 10", font="/F2", size=15, color=(255, 255, 255))
    y = H - 114

    # ---- 1. Candidate & Interview Details Card
    section_heading("1. Candidate & Interview Details")
    rect(M, y - 76, CW, 82, fill=(248, 250, 252), stroke=(203, 213, 225))
    rect(M, y - 76, 3.5, 82, fill=(37, 99, 235))
    sel_set = report_summary.get("selected_set") or evaluation.get("selected_set") or "A"
    qb_ver = report_summary.get("question_bank_version") or evaluation.get("question_bank_version") or 1
    st_val = evaluation.get("session_status") or report_summary.get("final_status") or "-"
    inc_note = " [INCOMPLETE]" if st_val not in {"REPORT_READY", "INTERVIEW_COMPLETED"} else ""
    text_at(M + 14, y - 10, f"Candidate: {evaluation.get('candidate_name') or '-'}", font="/F2", size=9.5)
    text_at(M + 290, y - 10, f"Candidate ID: {evaluation.get('candidate_id') or '-'}", font="/F1", size=9)
    text_at(M + 14, y - 26, f"Applied Role: {evaluation.get('job_title') or '-'}", font="/F2", size=9.5)
    text_at(M + 290, y - 26, f"Experience Level: {evaluation.get('experience_level') or '-'}", font="/F1", size=9)
    text_at(M + 14, y - 42, f"Question Set: Set {sel_set} (Bank v{qb_ver})", font="/F2", size=9, color=(37, 99, 235))
    text_at(M + 290, y - 42, f"Status: {st_val}{inc_note}", font="/F2", size=9, color=(5, 150, 105) if not inc_note else (217, 119, 6))
    text_at(M + 14, y - 56, f"Session ID: {evaluation.get('session_id') or report_summary.get('session_id') or '-'}", font="/F1", size=8.5)
    text_at(M + 14, y - 70, f"Started: {evaluation.get('started_at') or '-'}   |   Completed: {evaluation.get('completed_at') or '-'}", font="/F1", size=8, color=(71, 85, 105))
    y -= 92

    # ---- 2. Category-Wise Scores with Visual Bars
    section_heading("2. Category-Wise Performance Scores")
    cats = evaluation.get("categories", [])
    if not cats:
        text_at(M + 4, y, "No category scores recorded.", font="/F1", size=9, color=(100, 116, 139))
        y -= 16
    for c in cats:
        ensure_space(22)
        sc = float(c.get("score", 0.0))
        mx = float(c.get("max", 10.0)) or 10.0
        pct = max(0.0, min(1.0, sc / mx))
        bar_col = (5, 150, 105) if sc >= 7.0 else ((37, 99, 235) if sc >= 5.0 else (217, 119, 6))
        text_at(M + 4, y, str(c.get("name", "")), font="/F2", size=9)
        rect(M + 210, y - 2, 230, 9, fill=(226, 232, 240))
        if pct > 0:
            rect(M + 210, y - 2, 230 * pct, 9, fill=bar_col)
        text_at(M + 452, y, f"{sc:.1f} / {mx:.0f}", font="/F2", size=9, color=bar_col)
        y -= 18

    # ---- 3. Strengths & Improvements Boxes
    section_heading("3. Strengths & Areas Requiring Improvement")
    ensure_space(56)
    str_txt = ", ".join(evaluation.get("strengths", [])) or "None recorded"
    imp_txt = ", ".join(evaluation.get("areas_for_improvement", [])) or "None flagged"
    half_w = (CW - 12) / 2
    rect(M, y - 42, half_w, 46, fill=(236, 253, 245), stroke=(167, 243, 208))
    text_at(M + 10, y - 10, "STRENGTHS", font="/F2", size=8.5, color=(6, 95, 70))
    for idx, wl in enumerate((textwrap.wrap(str_txt, width=42) or [""])[:2]):
        text_at(M + 10, y - 23 - idx * 11, wl, font="/F1", size=8.5, color=(6, 95, 70))

    rect(M + half_w + 12, y - 42, half_w, 46, fill=(255, 251, 235), stroke=(253, 230, 138))
    text_at(M + half_w + 22, y - 10, "AREAS REQUIRING IMPROVEMENT", font="/F2", size=8.5, color=(146, 64, 14))
    for idx, wl in enumerate((textwrap.wrap(imp_txt, width=42) or [""])[:2]):
        text_at(M + half_w + 22, y - 23 - idx * 11, wl, font="/F1", size=8.5, color=(146, 64, 14))
    y -= 58

    # ---- 4. Verbal Questions, Answers & Evaluation
    section_heading("4. Verbal Questions, Answers & Evaluation")
    q_evals = evaluation.get("question_evaluations", [])
    if not q_evals:
        text_at(M + 4, y, "No verbal responses recorded in this session.", font="/F1", size=9, color=(100, 116, 139))
        y -= 16
    for qe in q_evals:
        q_lines = textwrap.wrap(f"Q{qe.get('sequence')} [{qe.get('difficulty')}]: {qe.get('question_text')}", width=92) or [""]
        a_lines = textwrap.wrap(f"Answer: {qe.get('answer_text')}", width=92) or [""]
        e_lines = textwrap.wrap(f"Score: {qe.get('score_out_of_10')}/10  |  Evidence: {qe.get('evidence')}", width=92) or [""]
        box_h = 12 + (len(q_lines) + len(a_lines) + len(e_lines)) * 11
        ensure_space(box_h + 8)
        rect(M, y - box_h + 10, CW, box_h, fill=(248, 250, 252), stroke=(226, 232, 240))
        cy = y - 2
        for ql in q_lines:
            text_at(M + 10, cy, ql, font="/F2", size=8.5)
            cy -= 11
        for al in a_lines:
            text_at(M + 10, cy, al, font="/F1", size=8.5, color=(51, 65, 85))
            cy -= 11
        for el in e_lines:
            text_at(M + 10, cy, el, font="/F2", size=8, color=(37, 99, 235))
            cy -= 11
        y -= (box_h + 6)

    # ---- 5. Coding & SQL Submissions
    section_heading("5. Coding & SQL Submissions")
    coding = report_summary.get("coding", {})
    ensure_space(40)
    rect(M, y - 26, CW, 30, fill=(241, 245, 249), stroke=(203, 213, 225))
    text_at(
        M + 10,
        y - 14,
        f"Total Runs: {coding.get('total_runs', 0)}   |   Final Submitted: {coding.get('final_submitted', False)}   |   "
        f"Visible Passed: {coding.get('latest_visible_passed', 0)}/{coding.get('latest_visible_total', 0)}   |   "
        f"Hidden Passed: {coding.get('latest_hidden_passed', 0)}/{coding.get('latest_hidden_total', 0)}",
        font="/F2",
        size=8.5,
    )
    y -= 38
    for sub in report_summary.get("submissions", []):
        code_lines = str(sub.get("source_code", "")).splitlines()[:12]
        box_h = 24 + max(1, len(code_lines)) * 10
        ensure_space(box_h + 8)
        rect(M, y - box_h + 10, CW, box_h, fill=(248, 250, 252), stroke=(203, 213, 225))
        text_at(M + 10, y - 2, f"Task: {sub.get('assessment_id')} ({sub.get('language')})  |  SHA256: {sub.get('code_sha256', '')[:16]}...", font="/F2", size=8.5)
        cy = y - 14
        for cl in code_lines:
            text_at(M + 12, cy, cl[:95], font="/F3", size=8, color=(30, 41, 59))
            cy -= 10
        y -= (box_h + 8)

    # ---- 6. AI Assessment Summary & Recruiter Review
    section_heading("6. AI Assessment Summary & Recruiter Review")
    note_lines = textwrap.wrap(evaluation.get("ai_assessment_note") or "", width=92) or [""]
    rr = evaluation.get("recruiter_review") or {}
    rr_lines = [
        f"Recruiter Reviewer: {rr.get('reviewed_by') or 'Pending Human Review'}",
        f"Recruiter Notes: {rr.get('override_notes') or 'None recorded yet.'}",
    ]
    box_h = 16 + (len(note_lines) + len(rr_lines)) * 12
    ensure_space(box_h + 10)
    rect(M, y - box_h + 10, CW, box_h, fill=(239, 246, 255), stroke=(191, 219, 254))
    cy = y - 3
    for nl in note_lines:
        text_at(M + 10, cy, nl, font="/F1", size=8.5, color=(30, 58, 138))
        cy -= 12
    for rl in rr_lines:
        text_at(M + 10, cy, rl, font="/F2", size=8.5, color=(15, 23, 42))
        cy -= 12

    if cur:
        pages_cmds.append(cur)

    # Add page footers to all pages
    total_pages = len(pages_cmds)
    for idx, pcmds in enumerate(pages_cmds, start=1):
        pcmds.append(f"0.886 0.910 0.941 rg {M} 34 {CW} 0.75 re f")
        pcmds.append(f"BT /F1 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {M} 22 Tm (VTAB Square Autonomous Recruitment  |  Authorized Reviewer Copy Only) Tj ET")
        pcmds.append(f"BT /F2 8 Tf 0.392 0.455 0.545 rg 1 0 0 1 {W - M - 55} 22 Tm (Page {idx} of {total_pages}) Tj ET")

    objects: list[bytes] = []
    # 1: Catalog, 2: Pages, 3: F1 Helvetica, 4: F2 Helvetica-Bold, 5: F3 Courier
    objects.append(b"1 0 obj\n<< /Type /Catalog /Pages 2 0 R >>\nendobj\n")
    page_obj_nums = [6 + i * 2 for i in range(total_pages)]
    kids = " ".join(f"{n} 0 R" for n in page_obj_nums)
    objects.append(f"2 0 obj\n<< /Type /Pages /Kids [{kids}] /Count {total_pages} >>\nendobj\n".encode("ascii"))
    objects.append(b"3 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>\nendobj\n")
    objects.append(b"4 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica-Bold >>\nendobj\n")
    objects.append(b"5 0 obj\n<< /Type /Font /Subtype /Type1 /BaseFont /Courier >>\nendobj\n")

    for i, pcmds in enumerate(pages_cmds):
        p_num = 6 + i * 2
        c_num = p_num + 1
        stream_bytes = "\n".join(pcmds).encode("latin-1", "replace")
        objects.append(
            f"{p_num} 0 obj\n<< /Type /Page /Parent 2 0 R /MediaBox [0 0 {W} {H}] "
            f"/Resources << /Font << /F1 3 0 R /F2 4 0 R /F3 5 0 R >> >> /Contents {c_num} 0 R >>\nendobj\n".encode("ascii")
        )
        objects.append(
            f"{c_num} 0 obj\n<< /Length {len(stream_bytes)} >>\nstream\n".encode("ascii")
            + stream_bytes
            + b"\nendstream\nendobj\n"
        )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)
    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n0000000000 65535 f \n".encode("ascii"))
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("ascii"))
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
    )
    return bytes(out)
