"""AI Interview Agent & approved question-plan / coding-assessment seeding."""
from __future__ import annotations

import uuid
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings
from app.db.models import CodingAssessment, InterviewQuestion, InterviewQuestionPlan, JobOpening


@dataclass(frozen=True)
class AITurnReply:
    action: str  # INTRO | QUESTION | REPEAT | CLARIFY | REFUSE_ANSWER | PAUSE | ESCALATE | NEXT | COMPLETE | WITHDRAW
    message: str
    advance_question: bool = False
    open_coding: bool = False
    complete_interview: bool = False


def ensure_approved_plan_and_assessment(
    s: Session,
    *,
    job_id: str,
    interview_round_id: str,
) -> tuple[InterviewQuestionPlan, CodingAssessment | None]:
    """Load the approved question plan & coding assessment for a job/round, or create deterministic defaults."""
    plan = s.scalar(
        select(InterviewQuestionPlan)
        .where(
            InterviewQuestionPlan.job_id == job_id,
            InterviewQuestionPlan.approval_status == "APPROVED",
        )
        .order_by(InterviewQuestionPlan.version.desc())
    )
    if plan is None:
        job = s.get(JobOpening, job_id)
        job_title = job.title if job else job_id
        plan = InterviewQuestionPlan(
            id=f"IQP-{job_id}-V1",
            job_id=job_id,
            interview_round_id=interview_round_id,
            version=1,
            approval_status="APPROVED",
            title=f"{job_title} Technical & Behavioural Interview Plan",
            has_coding_assessment=True,
        )
        s.add(plan)
        s.flush()
        defaults = [
            (
                1,
                f"Welcome to your {job_title} interview at VTAB Square. To begin, could you walk us through a recent project or system you built end-to-end and your specific technical contributions?",
                "project_ownership",
                "technical",
                "Focus on architecture, trade-offs, and your individual contributions.",
            ),
            (
                2,
                "How do you approach debugging a production issue or data discrepancy when logs are incomplete or symptoms are intermittent?",
                "problem_solving",
                "situational",
                "Describe your diagnostic steps and how you verify the root cause.",
            ),
            (
                3,
                "Tell us about a time you received critical feedback or disagreed on a technical decision. How did you handle it?",
                "collaboration",
                "behavioural",
                "Share the context, your response, and the final outcome.",
            ),
        ]
        for seq, qtext, comp, qtype, clar in defaults:
            s.add(
                InterviewQuestion(
                    id=f"IQ-{plan.id}-{seq}",
                    plan_id=plan.id,
                    sequence=seq,
                    question_text=qtext,
                    spoken_form=qtext,
                    competency=comp,
                    question_type=qtype,
                    expected_duration_seconds=180,
                    clarification_notes=clar,
                    mandatory=True,
                    language="en",
                )
            )
        s.flush()

    assessment: CodingAssessment | None = None
    if plan.has_coding_assessment:
        assessment = s.scalar(
            select(CodingAssessment)
            .where(
                CodingAssessment.job_id == job_id,
                CodingAssessment.approval_status == "APPROVED",
            )
            .order_by(CodingAssessment.version.desc())
        )
        if assessment is None:
            assessment = CodingAssessment(
                id=f"CA-{job_id}-V1",
                job_id=job_id,
                interview_round_id=interview_round_id,
                version=1,
                title="Two Sum Indices",
                problem_statement=(
                    "Write a Python function `solve(nums, target)` that returns a list of two distinct "
                    "0-based indices `[i, j]` (`i < j`) such that `nums[i] + nums[j] == target`.\n"
                    "Assume exactly one valid solution exists for each test case."
                ),
                constraints="2 <= len(nums) <= 10^4; O(n) time preferred; no external network or filesystem access.",
                supported_languages=["python"],
                starter_code={
                    "python": "def solve(nums, target):\n    # Write your solution here\n    seen = {}\n    for i, x in enumerate(nums):\n        if target - x in seen:\n            return [seen[target - x], i]\n        seen[x] = i\n    return []\n"
                },
                sample_tests=[
                    {"name": "Sample 1", "args": [[2, 7, 11, 15], 9], "expected": [0, 1]},
                    {"name": "Sample 2", "args": [[3, 2, 4], 6], "expected": [1, 2]},
                ],
                hidden_tests=[
                    {"name": "Hidden 1", "args": [[3, 3], 6], "expected": [0, 1]},
                    {"name": "Hidden 2", "args": [[-5, 1, 8, 12], 7], "expected": [0, 3]},
                ],
                time_limit_seconds=5,
                memory_limit_mb=128,
                network_disabled=True,
                approval_status="APPROVED",
            )
            s.add(assessment)
            s.flush()

    return plan, assessment


class AIInterviewerService:
    """Policy-bounded AI interviewer supporting Gemini Live/Text + deterministic fallback."""

    def __init__(self, settings: Settings):
        self.settings = settings

    def introduction(self, *, candidate_name: str, job_title: str, num_questions: int, has_coding: bool) -> str:
        coding_note = " After the spoken questions, an integrated coding panel will open in this same workspace." if has_coding else ""
        return (
            f"Hello {candidate_name}, I am the VTAB Square AI Interviewer conducting your {job_title} interview. "
            f"We will go through {num_questions} approved questions one at a time.{coding_note} "
            "You may ask me to repeat a question, clarify a term, or pause for a brief break at any time."
        )

    def handle_candidate_utterance(
        self,
        *,
        utterance: str,
        current_question: InterviewQuestion,
        has_next_question: bool,
        has_coding_assessment: bool,
    ) -> AITurnReply:
        text = (utterance or "").strip()
        low = text.lower()

        if any(p in low for p in ("withdraw", "stop the interview", "cancel my interview")):
            return AITurnReply(
                action="WITHDRAW",
                message="I understand you would like to withdraw from this interview. Your session will be closed and any permitted artifacts saved.",
            )
        if any(p in low for p in ("accommodation", "accessibility", "human interviewer")):
            return AITurnReply(
                action="ESCALATE",
                message="I have paused the interview and flagged your accommodation request for our recruitment team. You will not be penalized.",
            )
        if any(p in low for p in ("take a break", "pause interview", "need a break")):
            return AITurnReply(
                action="PAUSE",
                message="Of course. The interview timer is paused. Click Resume whenever you are ready to continue.",
            )
        if any(p in low for p in ("repeat", "say that again", "didn't hear", "did not hear")):
            return AITurnReply(
                action="REPEAT",
                message=f"Certainly, let me repeat the question: {current_question.question_text}",
            )
        if any(p in low for p in ("give me the answer", "tell me the answer", "what is the answer", "solve it for me")):
            return AITurnReply(
                action="REFUSE_ANSWER",
                message="I cannot provide the expected answer or solution, but I can clarify the wording of the question if that helps.",
            )
        if any(p in low for p in ("clarify", "what do you mean", "what does", "explain the question")):
            note = current_question.clarification_notes or "Please answer based on your own practical experience."
            return AITurnReply(
                action="CLARIFY",
                message=f"Neutral clarification: {note}",
            )
        if len(text.split()) < 3 and low in {"...", "um", "uh", "inaudible", ""}:
            return AITurnReply(
                action="CLARIFY",
                message="I had trouble capturing that response clearly. Could you please repeat or expand on your answer?",
            )

        if has_next_question:
            return AITurnReply(
                action="NEXT",
                message="Thank you for your response. Let us move to the next question.",
                advance_question=True,
            )
        if has_coding_assessment:
            return AITurnReply(
                action="OPEN_CODING",
                message="Thank you for answering all interview questions. The integrated coding assessment panel is now ready in your workspace.",
                advance_question=True,
                open_coding=True,
            )
        return AITurnReply(
            action="COMPLETE",
            message="Thank you for completing all interview questions. Your responses have been recorded for review by the VTAB Square recruitment team.",
            advance_question=True,
            complete_interview=True,
        )
