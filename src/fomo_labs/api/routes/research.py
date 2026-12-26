"""HTTP entry point for deterministic research and evidence matching."""

from fastapi import APIRouter

from fomo_labs.research import (
    ResearchBrief,
    ResearchVerifyRequest,
    build_research_brief,
)

router = APIRouter(tags=["research"])


@router.post("/research/verify", response_model=ResearchBrief)
def verify_research(payload: ResearchVerifyRequest) -> ResearchBrief:
    """Assess supplied content in a worker thread without external services."""
    return build_research_brief(payload.topic, payload.items, payload.max_claims)
