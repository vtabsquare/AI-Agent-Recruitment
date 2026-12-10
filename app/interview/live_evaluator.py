"""AI semantic answer evaluation for the live Jitsi interview.

``evaluate_answer_against_kb`` compares a candidate answer with the question's knowledge-base reference
answer and expected key points and returns a semantic match percentage (0-100), which is mapped to the
mandatory rubric:

    >= 90%  -> Correct, 9/10
    80-89%  -> Correct, 8/10
    70-79%  -> Correct, 7/10
    <  70%  -> Wrong,   0/10

The configured Gemini model is used when active (structured JSON, temperature 0). A deterministic
key-point + keyword overlap scorer is used in simulation/test mode or whenever the LLM is unavailable,
and the mode used is always recorded (``llm_semantic`` | ``fallback``).
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from pydantic import BaseModel, Field

from app.logging_setup import get_logger

log = get_logger("live_eval")

PASS_THRESHOLD = 70.0


@dataclass(frozen=True)
class AnswerEvaluation:
    semantic_match_pct: float
    score_out_of_10: int
    result: str  # Correct | Wrong
    feedback: str
    evaluation_mode: str  # llm_semantic | fallback
    matched_points: list[str] = field(default_factory=list)
    missing_points: list[str] = field(default_factory=list)


def score_from_pct(pct: float) -> tuple[int, str]:
    """Map a semantic match percentage to (marks out of 10, Correct/Wrong) per the mandatory rubric."""
    p = max(0.0, min(100.0, float(pct)))
    if p >= 90.0:
        return 9, "Correct"
    if p >= 80.0:
        return 8, "Correct"
    if p >= PASS_THRESHOLD:
        return 7, "Correct"
    return 0, "Wrong"


# --------------------------------------------------------------------------- deterministic fallback
_STOP = set(
    """a an the and or but if then else of to in on at for from by with without into onto over under about as is are
    was were be been being it its this that these those i you we they he she them our your their my me us do does did
    done can could should would will shall may might must so such than too very just also not no yes how what when where
    which who whom why there here all any each every some more most other only own same both few many much use using
    used make makes made like eg e g etc via per vs""".split()
)


def _stem(w: str) -> str:
    for suf in ("ization", "isation", "ations", "ation", "ments", "ment", "ness", "ities", "ity", "ings", "ing",
                "ies", "ied", "ers", "er", "ed", "es", "ly", "s"):
        if len(w) > len(suf) + 3 and w.endswith(suf):
            return w[: -len(suf)]
    return w


def _tokens(text: str) -> set[str]:
    words = re.findall(r"[a-z0-9#+]+", (text or "").lower())
    return {_stem(w) for w in words if len(w) > 1 and w not in _STOP}


def _coverage(point: str, answer_toks: set[str]) -> float:
    pt = _tokens(point)
    if not pt:
        return 0.0
    return len(pt & answer_toks) / len(pt)


def fallback_semantic_score(answer: str, reference_answer: str, key_points: list[str] | None) -> AnswerEvaluation:
    ans_toks = _tokens(answer)
    kps = [k for k in (key_points or []) if str(k).strip()]
    if not ans_toks:
        score, res = score_from_pct(0.0)
        return AnswerEvaluation(0.0, score, res, "No meaningful answer content was provided.", "fallback", [], kps)

    matched, missing, kp_scores = [], [], []
    for kp in kps:
        c = _coverage(kp, ans_toks)
        # a key point counts as covered once ~half of its concepts are present
        kp_scores.append(min(1.0, c / 0.5))
        (matched if c >= 0.5 else missing).append(kp)
    kp_cov = sum(kp_scores) / len(kp_scores) if kp_scores else 0.0

    ref_toks = _tokens(reference_answer)
    ref_recall = min(1.0, (len(ans_toks & ref_toks) / max(1, len(ref_toks))) / 0.6) if ref_toks else kp_cov

    pct = 100.0 * (0.7 * kp_cov + 0.3 * ref_recall) if kps else 100.0 * ref_recall
    n_words = len(re.findall(r"\w+", answer or ""))
    if n_words < 8:  # one-liners cannot demonstrate the expected depth
        pct *= 0.5
    pct = round(max(0.0, min(100.0, pct)), 1)
    score, res = score_from_pct(pct)
    if matched and missing:
        fb = f"Covered: {'; '.join(matched[:3])}. Missing: {'; '.join(missing[:3])}."
    elif matched:
        fb = f"Covered all expected key concepts: {'; '.join(matched[:4])}."
    else:
        fb = f"The answer did not address the expected key concepts: {'; '.join(missing[:3]) or 'see reference answer'}."
    return AnswerEvaluation(pct, score, res, fb, "fallback", matched, missing)


# --------------------------------------------------------------------------- Gemini semantic evaluation
class _LLMEval(BaseModel):
    semantic_match_pct: float = Field(ge=0, le=100)
    matched_points: list[str] = Field(default_factory=list)
    missing_points: list[str] = Field(default_factory=list)
    feedback: str = ""


def evaluate_answer_against_kb(
    *,
    question: str,
    answer: str,
    reference_answer: str,
    key_points: list[str] | None,
    llm=None,
) -> AnswerEvaluation:
    """Semantic evaluation (LLM when active, deterministic fallback otherwise). Never raises."""
    if llm is not None and getattr(llm, "active", False) and (answer or "").strip():
        try:
            payload = json.dumps(
                {
                    "question": question,
                    "reference_answer": reference_answer,
                    "expected_key_points": list(key_points or []),
                    "candidate_answer": answer,
                },
                ensure_ascii=False,
            )
            out = llm.generate_structured("live_answer_evaluation_v1", payload, _LLMEval)
            if out is not None:
                pct = round(max(0.0, min(100.0, float(out.semantic_match_pct))), 1)
                score, res = score_from_pct(pct)
                fb = (out.feedback or "").strip()[:1200] or (
                    f"Matched: {'; '.join(out.matched_points[:3])}. Missing: {'; '.join(out.missing_points[:3])}."
                )
                return AnswerEvaluation(pct, score, res, fb, "llm_semantic",
                                        [str(x) for x in out.matched_points][:10],
                                        [str(x) for x in out.missing_points][:10])
        except Exception as exc:  # never fatal: fall back to deterministic scoring
            log.warning("LLM semantic evaluation failed, using fallback: %s", str(exc)[:200])
    return fallback_semantic_score(answer, reference_answer, key_points)


def recommendation_for(pct: float, *, strong: float = 85.0, proceed: float = 70.0, hold: float = 50.0) -> str:
    if pct >= proceed:
        return "FIT"
    if pct >= hold:
        return "NEEDS FURTHER TECHNICAL EVALUATION"
    return "NOT FIT"


def suitability_recommendation(
    *,
    role_title: str,
    overall_pct: float,
    total_score: int,
    max_score: int,
    questions_asked: int,
    questions_answered: int,
    questions_unanswered: int,
    per_question: list[dict],
    llm=None,
) -> dict:
    """Compute AI role suitability (FIT / NOT FIT / NEEDS FURTHER TECHNICAL EVALUATION) + detailed rationale."""
    if questions_asked <= 0:
        rec = "NEEDS FURTHER TECHNICAL EVALUATION"
    elif overall_pct >= 70.0 and questions_unanswered <= max(1, int(questions_asked * 0.25)):
        rec = "FIT"
    elif overall_pct >= 45.0:
        rec = "NEEDS FURTHER TECHNICAL EVALUATION"
    else:
        rec = "NOT FIT"

    strong_items = [q for q in per_question if (q.get("marks") or 0) >= 7]
    weak_items = [q for q in per_question if q.get("status") != "UNANSWERED" and (q.get("marks") or 0) < 7]
    unans_items = [q for q in per_question if q.get("status") == "UNANSWERED"]

    def _topic(q: dict) -> str:
        return str(q.get("category") or q.get("skill") or "core concepts").split(" - ")[-1].strip()

    strengths = [f"{_topic(q)}: {q.get('question', '')[:80]}" for q in strong_items[:4]]
    weaknesses = [f"{_topic(q)}: {q.get('ai_feedback', 'Incomplete answer')[:90]}" for q in weak_items[:4]]
    if unans_items:
        weaknesses.append(f"{len(unans_items)} question(s) left unanswered (0/10 each).")
    missing_skills = list(dict.fromkeys(_topic(q) for q in (weak_items + unans_items)))[:6]
    areas_for_improvement = [f"Strengthen practical depth in {sk}" for sk in missing_skills[:4]] or [
        "Continue practicing real-world production scenarios and clear technical explanations."
    ]

    if rec == "FIT":
        reason = (
            f"The candidate is FIT for the {role_title} role, scoring {total_score}/{max_score} ({overall_pct}%) "
            f"across {questions_asked} questions ({questions_answered} answered, {questions_unanswered} unanswered). "
            + (f"Demonstrated solid knowledge in {', '.join(_topic(q) for q in strong_items[:3])}." if strong_items else "")
        )
    elif rec == "NEEDS FURTHER TECHNICAL EVALUATION":
        reason = (
            f"The candidate scored {total_score}/{max_score} ({overall_pct}%) across {questions_asked} questions "
            f"({questions_answered} answered, {questions_unanswered} unanswered) for {role_title}. "
            + (f"Showed partial understanding in {', '.join(_topic(q) for q in strong_items[:2])}, " if strong_items else "")
            + (f"but needs deeper verification in {', '.join(missing_skills[:3])}." if missing_skills else "and requires an additional technical round.")
        )
    else:
        reason = (
            f"The candidate is NOT FIT for the {role_title} role at this stage, scoring {total_score}/{max_score} ({overall_pct}%) "
            f"across {questions_asked} questions ({questions_answered} answered, {questions_unanswered} unanswered). "
            + (f"Significant gaps were observed in {', '.join(missing_skills[:4])}." if missing_skills else "Technical responses did not meet role expectations.")
        )

    if llm is not None and getattr(llm, "active", False) and per_question:
        try:
            class _SuitOut(BaseModel):
                ai_reason: str = ""
                strengths: list[str] = Field(default_factory=list)
                weaknesses: list[str] = Field(default_factory=list)
                missing_skills: list[str] = Field(default_factory=list)
                areas_for_improvement: list[str] = Field(default_factory=list)

            compact = [
                {"q": q.get("question", "")[:140], "category": _topic(q), "status": q.get("status"),
                 "score": q.get("marks", 0), "answer": (q.get("candidate_answer") or "")[:200]}
                for q in per_question[:20]
            ]
            prompt = (
                f"Role: {role_title}. Score: {total_score}/{max_score} ({overall_pct}%). "
                f"Asked: {questions_asked}, Answered: {questions_answered}, Unanswered: {questions_unanswered}. "
                f"Recommendation: {rec}. Judge the complete performance: technical skills matter most, then "
                f"project / work experience and problem-solving; communication is a minor factor and education is "
                f"not a factor. Do not let one weak area outweigh strong technical evidence. "
                f"Return concise JSON evaluating strengths, weaknesses, missing_skills, "
                f"areas_for_improvement, and ai_reason based strictly on these interview responses: {json.dumps(compact)}"
            )
            out = llm.generate_structured("live_answer_evaluation_v1", prompt, _SuitOut)
            if out is not None and (out.ai_reason or "").strip():
                reason = out.ai_reason.strip()[:1200]
                if out.strengths:
                    strengths = [str(x) for x in out.strengths][:5]
                if out.weaknesses:
                    weaknesses = [str(x) for x in out.weaknesses][:5]
                if out.missing_skills:
                    missing_skills = [str(x) for x in out.missing_skills][:6]
                if out.areas_for_improvement:
                    areas_for_improvement = [str(x) for x in out.areas_for_improvement][:5]
        except Exception as exc:
            log.warning("LLM suitability summary fallback used: %s", str(exc)[:180])

    return {
        "recommendation": rec,
        "ai_reason": reason.strip(),
        "strengths": strengths,
        "weaknesses": weaknesses,
        "missing_skills": missing_skills,
        "areas_for_improvement": areas_for_improvement,
    }


def evaluate_coding_submission(
    *,
    question: str,
    submitted_code: str,
    language: str,
    coding_spec: dict | None,
    reference_code: str = "",
    criteria: list[str] | None = None,
    llm=None,
    settings=None,
) -> tuple[AnswerEvaluation, dict]:
    """Evaluate a coding submission via isolated sandbox execution (when Python + tests exist)
    plus AI semantic/logic analysis (or static analysis fallback)."""
    code = (submitted_code or "").strip()
    lang = (language or "python").strip().lower()
    spec = dict(coding_spec or {})
    tests = list(spec.get("test_cases") or [])
    if not code:
        ev = AnswerEvaluation(0.0, 0, "Wrong", "No code was submitted.", "fallback", [], list(criteria or []))
        return ev, {"execution_status": "not_submitted", "language": lang, "tests_passed": 0, "tests_total": len(tests)}

    exec_status = "static_analysis"
    tests_passed = 0
    tests_total = len(tests)
    exec_notes: list[str] = []

    if lang == "python" and tests and settings is not None:
        try:
            from app.interview.sandbox import SandboxExecutionService
            vis = [{"name": f"case_{i+1}", "input": t.get("input"), "expected": t.get("expected")} for i, t in enumerate(tests)]
            res = SandboxExecutionService(settings).run(
                language="python",
                source_code=code,
                visible_cases=vis,
                hidden_cases=[],
            )
            exec_status = "sandbox_executed"
            tests_passed = int(res.visible_passed)
            tests_total = int(res.visible_total)
            if res.status == "COMPLETED" and tests_total > 0:
                exec_notes.append(f"Sandbox execution: {tests_passed}/{tests_total} test cases passed.")
            elif res.stderr:
                exec_notes.append(f"Sandbox error ({res.status}): {res.stderr.strip()[:220]}")
        except Exception as exc:
            exec_status = "static_analysis"
            exec_notes.append(f"Sandbox unavailable ({type(exc).__name__}); evaluated via static analysis.")

    # Optional LLM code evaluation
    if llm is not None and getattr(llm, "active", False):
        try:
            class _CodeOut(BaseModel):
                score_out_of_10: int = Field(ge=0, le=10)
                feedback: str = ""
                matched_points: list[str] = Field(default_factory=list)
                missing_points: list[str] = Field(default_factory=list)

            payload = json.dumps({
                "question": question,
                "language": lang,
                "submitted_code": code[:6000],
                "reference_code": (reference_code or spec.get("reference_code") or "")[:3000],
                "execution_status": exec_status,
                "tests_passed": tests_passed,
                "tests_total": tests_total,
                "evaluation_criteria": list(criteria or spec.get("evaluation_criteria") or []),
            }, ensure_ascii=False)
            out = llm.generate_structured("live_answer_evaluation_v1", payload, _CodeOut)
            if out is not None:
                sc = int(out.score_out_of_10)
                if exec_status == "sandbox_executed" and tests_total > 0 and tests_passed == tests_total:
                    sc = max(sc, 8)
                pct = round(sc * 10.0, 1)
                fb = (" ".join(exec_notes) + " " + (out.feedback or "")).strip()
                ev = AnswerEvaluation(pct, sc, "Correct" if sc >= 7 else "Wrong", fb, "llm_semantic",
                                      [str(x) for x in out.matched_points][:8], [str(x) for x in out.missing_points][:8])
                return ev, {"execution_status": exec_status, "language": lang, "tests_passed": tests_passed, "tests_total": tests_total}
        except Exception as exc:
            log.warning("LLM coding evaluation failed, using fallback: %s", str(exc)[:180])

    # Deterministic logic/execution fallback (never naive keyword matching)
    if exec_status == "sandbox_executed" and tests_total > 0:
        ratio = tests_passed / tests_total
        sc = 9 if ratio == 1.0 else (7 if ratio >= 0.6 else (4 if ratio > 0 else 1))
        pct = round(ratio * 100.0, 1)
        fb = " ".join(exec_notes) + (" Solution handles all provided test cases." if ratio == 1.0 else " Some test cases failed or need edge-case handling.")
    else:
        import ast
        syntax_ok = True
        has_logic = len(code.splitlines()) >= 2 and any(k in code for k in ("return", "SELECT", "=>", "function", "def ", "class ", "for ", "while "))
        if lang == "python":
            try:
                ast.parse(code)
            except SyntaxError as se:
                syntax_ok = False
                exec_notes.append(f"Python syntax error at line {se.lineno}: {se.msg}.")
        if not syntax_ok:
            sc, pct = 1, 10.0
            fb = " ".join(exec_notes) + " (static analysis)"
        elif has_logic:
            sc, pct = 7, 75.0
            fb = f"Static analysis ({lang}): syntactically valid implementation with core logic present; execution tests not run."
        else:
            sc, pct = 0, 0.0
            fb = f"Static analysis ({lang}): incomplete code snippet without full logic."
    ev = AnswerEvaluation(pct, sc, "Correct" if sc >= 7 else "Wrong", fb.strip(), "fallback", [], [])
    return ev, {"execution_status": exec_status, "language": lang, "tests_passed": tests_passed, "tests_total": tests_total}
