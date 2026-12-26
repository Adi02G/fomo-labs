"""Stateless local content generation and editorial review endpoints."""

from fastapi import APIRouter, HTTPException

from fomo_labs.content import (
    ContentDraft,
    ContentEditRequest,
    ContentGenerationRequest,
    apply_edit,
    generate_content,
)

router = APIRouter(prefix="/content", tags=["content"])


@router.post("/generate", response_model=ContentDraft)
def generate(request: ContentGenerationRequest) -> ContentDraft:
    """Generate a draft locally without calling any external provider."""
    try:
        return generate_content(request)
    except ValueError as exc:
        raise HTTPException(
            422, "Content cannot satisfy the requested constraints."
        ) from exc


@router.post("/review", response_model=ContentDraft)
def review(request: ContentEditRequest) -> ContentDraft:
    """Validate edits and transitions without storing or publishing content."""
    try:
        return apply_edit(
            request.draft,
            request.title,
            request.body,
            request.status,
            request.revision_notes,
        )
    except ValueError as exc:
        raise HTTPException(422, "Invalid content edit or status transition.") from exc
