"""Pending questions and ideas. Owner only."""

from __future__ import annotations

from typing import Annotated, Any

from fastapi import APIRouter, Depends, Path, Query
from pydantic import BaseModel, ConfigDict, Field

from claude_relay.auth import require_owner
from claude_relay.routes.deps import ServicesDep
from claude_relay.validation import RECORD_ID_PATTERN, Name, SingleLine

router = APIRouter(tags=["records"], dependencies=[Depends(require_owner)])

LongText = Annotated[str, Field(min_length=1, max_length=10_000)]


class QuestionIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    sender: Name = Field(alias="from")
    question: LongText
    context: LongText | None = None
    options: list[SingleLine] = Field(default_factory=list, max_length=10)


class AnswerIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    answer: LongText
    answered_by: Name


class IdeaIn(BaseModel):
    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    sender: Name = Field(alias="from")
    text: LongText
    tag: Name | None = None


@router.post("/questions", status_code=201)
def ask_question(body: QuestionIn, services: ServicesDep) -> dict[str, Any]:
    return services.questions.ask(
        sender=body.sender, question=body.question, context=body.context, options=body.options
    )


@router.get("/questions")
def list_questions(
    services: ServicesDep,
    include_answered: Annotated[bool, Query()] = False,
) -> dict[str, Any]:
    """Open questions, oldest first."""
    questions = services.questions.list_questions(include_answered=include_answered)
    return {"count": len(questions), "questions": questions}


@router.post("/questions/{question_id}/answer")
def answer_question(
    question_id: Annotated[str, Path(pattern=RECORD_ID_PATTERN)],
    body: AnswerIn,
    services: ServicesDep,
) -> dict[str, Any]:
    return services.questions.answer(
        question_id=question_id, answer=body.answer, answered_by=body.answered_by
    )


@router.post("/ideas", status_code=201)
def add_idea(body: IdeaIn, services: ServicesDep) -> dict[str, Any]:
    return services.ideas.add(sender=body.sender, text=body.text, tag=body.tag)


@router.get("/ideas")
def list_ideas(
    services: ServicesDep, limit: Annotated[int, Query(ge=1, le=500)] = 50
) -> dict[str, Any]:
    """Ideas, newest first."""
    ideas = services.ideas.list_ideas(limit=limit)
    return {"count": len(ideas), "ideas": ideas}
