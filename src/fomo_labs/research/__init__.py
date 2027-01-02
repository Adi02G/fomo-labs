"""Public interfaces for deterministic, local-first research."""

from fomo_labs.research.extractor import extract_claims
from fomo_labs.research.pipeline import ResearchVerifyRequest, build_research_brief
from fomo_labs.research.schemas import (
    ClaimType,
    EvidenceReference,
    ExtractedClaim,
    ResearchBrief,
    UncertaintyFlag,
    VerificationStatus,
    VerifiedClaim,
)
from fomo_labs.research.verifier import verify_claims

__all__ = [
    "ClaimType",
    "EvidenceReference",
    "ExtractedClaim",
    "ResearchBrief",
    "ResearchVerifyRequest",
    "UncertaintyFlag",
    "VerificationStatus",
    "VerifiedClaim",
    "build_research_brief",
    "extract_claims",
    "verify_claims",
]
