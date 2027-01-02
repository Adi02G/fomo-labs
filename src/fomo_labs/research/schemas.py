"""Strict, traceable schemas for offline research heuristics."""

from enum import StrEnum
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, HttpUrl, StringConstraints

Text = Annotated[
    str, StringConstraints(strict=True, strip_whitespace=True, min_length=1)
]


class ClaimType(StrEnum):
    """Sentence categories recognized by the deterministic extractor."""

    STATISTIC = "statistic"
    FACT = "fact"
    COMPARISON = "comparison"
    PREDICTION = "prediction"
    OPINION = "opinion"
    ANNOUNCEMENT = "announcement"


class VerificationStatus(StrEnum):
    """Evidence assessments, never guarantees that a claim is true."""

    SUPPORTED = "supported"
    PARTIALLY_SUPPORTED = "partially_supported"
    UNVERIFIED = "unverified"
    UNCERTAIN = "uncertain"
    CONFLICTING = "conflicting"


class _ResearchSchema(BaseModel):
    """Reject unknown fields throughout research output."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class ExtractedClaim(_ResearchSchema):
    """One source sentence with stable identity and original provenance."""

    id: Text
    text: Text
    claim_type: ClaimType
    source_item_id: Text | None = None
    source_url: HttpUrl
    source_name: Text


class EvidenceReference(_ResearchSchema):
    """A matching source sentence and its lexical similarity to the claim."""

    source_item_id: Text | None = None
    source_url: HttpUrl
    source_name: Text
    excerpt: Text
    similarity: float = Field(strict=True, ge=0.0, le=1.0, allow_inf_nan=False)
    relationship: Literal["supporting", "conflicting", "uncertain"]


class UncertaintyFlag(_ResearchSchema):
    """Explain an assessment using a claim ID and, when available, a source."""

    claim_id: Text
    code: Literal[
        "hedging", "subjective", "prediction", "conflict", "insufficient_evidence"
    ]
    message: Text
    source_url: HttpUrl | None = None


class VerifiedClaim(_ResearchSchema):
    """A claim paired with evidence and explicit limitations."""

    claim: ExtractedClaim
    status: VerificationStatus
    evidence: list[EvidenceReference] = Field(default_factory=list)
    uncertainty_flags: list[UncertaintyFlag] = Field(default_factory=list)


class ResearchBrief(_ResearchSchema):
    """Deterministic research results; topic is a label, not a retrieval query."""

    topic: Text
    claims: list[VerifiedClaim] = Field(default_factory=list)
    uncertainty_flags: list[UncertaintyFlag] = Field(default_factory=list)
