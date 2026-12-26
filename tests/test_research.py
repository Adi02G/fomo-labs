"""Offline tests for deterministic extraction, corroboration, and validation."""

import pytest
from pydantic import ValidationError

from fomo_labs.models import ContentItem
from fomo_labs.research import (
    ClaimType,
    EvidenceReference,
    ExtractedClaim,
    ResearchBrief,
    ResearchVerifyRequest,
    UncertaintyFlag,
    VerifiedClaim,
    build_research_brief,
    extract_claims,
    verify_claims,
)


def item(
    text: str = "Atlas supports local inference.", index: int = 0, **updates: object
) -> ContentItem:
    """Build source fixtures with distinct publisher hosts and names."""
    data = {
        "id": str(index),
        "title": text,
        "source_name": f"Publisher {index}",
        "source_url": f"https://publisher{index}.example/story",
        "category": "ai",
        "content_type": "article",
    }
    data.update(updates)
    return ContentItem.model_validate(data)


@pytest.mark.parametrize(
    ("text", "kind"),
    [
        ("Atlas has 3.5 million users.", ClaimType.STATISTIC),
        ("Atlas announced a local model.", ClaimType.ANNOUNCEMENT),
        ("Atlas is faster than Nova.", ClaimType.COMPARISON),
        ("Atlas will reach 20 million users.", ClaimType.PREDICTION),
        ("I think Atlas is the best model.", ClaimType.OPINION),
        ("Atlas supports local inference.", ClaimType.FACT),
    ],
)
def test_claim_categories(text: str, kind: ClaimType) -> None:
    claims = extract_claims([item(text)])
    assert len(claims) == 1
    assert claims[0].claim_type == kind
    assert claims[0].text == text


def test_sentence_splitting_deduplication_and_provenance() -> None:
    source = item(
        "Atlas supports local inference.",
        description=(
            "Atlas supports local inference. Revenue reached 3.5 million.\n"
            "Atlas announced a model! Is it available? ..."
        ),
    )
    claims = extract_claims([source, source])
    assert len(claims) == 3
    assert "3.5" in claims[1].text
    assert all(c.source_item_id == source.id for c in claims)
    assert all(c.source_url == source.source_url for c in claims)
    assert len({c.id for c in claims}) == 3


def test_ids_are_stable_across_order_and_discovery_times() -> None:
    a, b = item(), item(index=1)
    before = extract_claims([a, b])
    after = extract_claims([b, item()])
    assert {c.id for c in before} == {c.id for c in after}
    assert before[0].id != before[1].id
    assert extract_claims([item(id=None)])[0].source_item_id is None


@pytest.mark.parametrize(
    ("count", "status"),
    [
        (1, "unverified"),
        (2, "partially_supported"),
        (3, "supported"),
    ],
)
def test_independent_evidence_threshold(count: int, status: str) -> None:
    sources = [item(index=n) for n in range(count)]
    result = build_research_brief("Atlas", sources, max_claims=1).claims[0]
    assert result.status == status
    assert len(result.evidence) == count - 1
    for evidence in result.evidence:
        assert evidence.excerpt == sources[0].title
        assert evidence.similarity == 1.0
        assert evidence.relationship == "supporting"
        assert evidence.source_item_id != sources[0].id
    assert bool(result.uncertainty_flags) == (count < 3)


@pytest.mark.parametrize(
    "updates",
    [
        {"source_name": "  PUBLISHER 0  "},
        {"source_url": "https://publisher0.example/other"},
        {"source_url": "https://www.publisher0.example/other"},
        {"source_url": "https://publisher0.example/story?utm_source=feed#part"},
        {"id": "0"},
    ],
)
def test_origin_cannot_corroborate_itself(updates: dict[str, object]) -> None:
    sources = [item(), item(index=1, **updates)]
    result = build_research_brief("Atlas", sources, 1).claims[0]
    assert result.status == "unverified"
    assert result.evidence == []


@pytest.mark.parametrize(
    "updates",
    [
        {"source_name": "Publisher 1"},
        {"source_url": "https://publisher1.example/other"},
        {"id": "1"},
    ],
)
def test_repeated_evidence_source_counts_once(updates: dict[str, object]) -> None:
    result = build_research_brief(
        "Atlas", [item(), item(index=1), item(index=2, **updates)], 1
    ).claims[0]
    assert result.status == "partially_supported"


def test_evidence_matches_description_sentence_and_ignores_unrelated_text() -> None:
    sources = [
        item(),
        item(
            "Daily bulletin",
            1,
            description=(
                "Weather is sunny. Atlas supports local inference. Gardens need water."
            ),
        ),
        item("Bananas contain potassium.", 2),
    ]
    result = build_research_brief("Atlas", sources, 1).claims[0]
    assert result.status == "partially_supported"
    assert [e.excerpt for e in result.evidence] == ["Atlas supports local inference."]


@pytest.mark.parametrize("cue", ["may", "might", "reportedly", "rumor", "estimated"])
def test_hedges_in_origin_and_evidence(cue: str) -> None:
    uncertain = item(f"Atlas {cue} supports local inference.")
    other = item(index=1)
    for sources in ([uncertain, other], [other, uncertain]):
        result = build_research_brief("Atlas", sources, 1).claims[0]
        assert result.status == "uncertain"
        assert any(f.code == "hedging" for f in result.uncertainty_flags)


@pytest.mark.parametrize(
    ("left", "right"),
    [
        ("Atlas supports local inference.", "Atlas does not support local inference."),
        ("Atlas supports local inference.", "Atlas doesn't support local inference."),
        ("Atlas revenue increased sharply.", "Atlas revenue decreased sharply."),
        (
            "Regulators approved the Atlas merger.",
            "Regulators rejected the Atlas merger.",
        ),
        ("Atlas has 20 million users.", "Atlas has 30 million users."),
    ],
)
def test_opposing_claims_override_corroboration(left: str, right: str) -> None:
    sources = [item(left), item(left, 1), item(left, 2), item(right, 3)]
    result = build_research_brief("Atlas", sources, 1).claims[0]
    assert result.status == "conflicting"
    assert any(e.relationship == "conflicting" for e in result.evidence)
    assert any(f.code == "conflict" for f in result.uncertainty_flags)


def test_matching_negative_claims_are_not_conflicting() -> None:
    sources = [item("Atlas does not support local inference.", n) for n in range(3)]
    assert build_research_brief("Atlas", sources, 1).claims[0].status == "supported"


@pytest.mark.parametrize(
    "text", ["I think Atlas is best.", "Atlas will support inference."]
)
def test_subjectivity_and_predictions_remain_uncertain(text: str) -> None:
    result = build_research_brief("Atlas", [item(text, n) for n in range(3)], 1)
    assert result.claims[0].status == "uncertain"


def test_empty_inputs_and_nonclaims() -> None:
    assert extract_claims([]) == []
    assert verify_claims([], []) == []
    brief = build_research_brief("  Atlas  ", [])
    assert brief.topic == "Atlas"
    assert brief.claims == brief.uncertainty_flags == []
    assert extract_claims([item("...", description="Is Atlas available?")]) == []


def test_pipeline_cap_repeatability_flags_and_json_roundtrip() -> None:
    sources = [item(description="Revenue reached 3.5 million.")]
    brief = build_research_brief("Atlas", sources, 1)
    assert len(brief.claims) == 1
    assert brief == build_research_brief("Atlas", sources, 1)
    assert brief.uncertainty_flags == brief.claims[0].uncertainty_flags
    assert ResearchBrief.model_validate_json(brief.model_dump_json()) == brief


@pytest.mark.parametrize("limit", [True, False, 0, -1, 101, 1.5, "20", None])
def test_invalid_limits(limit: object) -> None:
    with pytest.raises(ValidationError):
        build_research_brief("Atlas", [], limit)


@pytest.mark.parametrize("topic", ["", "  ", 5, True, None, "x" * 501])
def test_invalid_topics(topic: object) -> None:
    with pytest.raises(ValidationError):
        build_research_brief(topic, [])


@pytest.mark.parametrize("items", [None, "text", (), [None], [{}]])
def test_invalid_items(items: object) -> None:
    with pytest.raises(ValidationError):
        build_research_brief("Atlas", items)
    with pytest.raises(ValueError):
        extract_claims(items)


def test_research_schemas_forbid_unknown_fields() -> None:
    claim = extract_claims([item()])[0]
    evidence = {
        "source_url": str(claim.source_url),
        "source_name": "Publisher",
        "excerpt": "Atlas supports inference.",
        "similarity": 0.8,
        "relationship": "supporting",
    }
    cases = [
        (ExtractedClaim, claim.model_dump()),
        (EvidenceReference, evidence),
        (UncertaintyFlag, {"claim_id": claim.id, "code": "hedging", "message": "May"}),
        (VerifiedClaim, {"claim": claim, "status": "unverified"}),
        (ResearchBrief, {"topic": "Atlas"}),
        (ResearchVerifyRequest, {"topic": "Atlas", "items": []}),
    ]
    for schema, payload in cases:
        with pytest.raises(ValidationError):
            schema.model_validate({**payload, "unexpected": True})
    for bad_score in (True, "0.5", float("nan"), float("inf"), -0.1, 1.1):
        with pytest.raises(ValidationError):
            EvidenceReference.model_validate({**evidence, "similarity": bad_score})


def test_evidence_requires_shared_content_tokens() -> None:
    sources = [item("Atlas is here."), item("Atlas is there.", 1)]
    assert build_research_brief("Atlas", sources, 1).claims[0].status == "unverified"


def test_conflict_precedes_hedging() -> None:
    sources = [
        item("Atlas may support local inference."),
        item("Atlas does not support local inference.", 1),
    ]
    assert build_research_brief("Atlas", sources, 1).claims[0].status == "conflicting"


def test_default_claim_limit_and_no_input_mutation() -> None:
    sources = [item(description=" ".join(f"Atlas has {n} users." for n in range(25)))]
    original = sources[0].model_dump()
    assert len(build_research_brief("Atlas", sources).claims) == 20
    assert len(build_research_brief("Atlas", sources, 100).claims) == 26
    assert sources[0].model_dump() == original
