"""Conservative lexical corroboration, not semantic or authoritative fact checking.

Source independence is approximated by distinct names and hostnames. Ownership,
syndication, paraphrases, negation scope, and factual truth cannot be inferred.
Two *other* independent sources are required for supported status. Conflicts
take precedence over uncertainty, which takes precedence over corroboration.
"""

import re
from typing import Literal
from urllib.parse import urlsplit

from fomo_labs.models import ContentItem
from fomo_labs.research.extractor import HEDGES, extract_claims, words
from fomo_labs.research.schemas import (
    ClaimType,
    EvidenceReference,
    ExtractedClaim,
    UncertaintyFlag,
    VerificationStatus,
    VerifiedClaim,
)
from fomo_labs.trends.dedup import canonicalize_url, jaccard_similarity

_STOPWORDS = frozenset(
    [
        "a",
        "an",
        "the",
        "is",
        "are",
        "was",
        "were",
        "be",
        "been",
        "being",
        "and",
        "or",
        "of",
        "to",
        "in",
        "on",
        "at",
        "for",
        "by",
        "with",
        "has",
        "have",
        "had",
        "do",
        "does",
        "did",
        "it",
        "its",
        "that",
        "this",
    ]
)
_NEGATIONS = frozenset({"not", "no", "never", "neither", "without"})
_OPPOSITES = (
    (
        frozenset(
            [
                "increase",
                "increases",
                "increased",
                "rise",
                "rises",
                "rose",
                "grew",
                "growth",
                "higher",
            ]
        ),
        frozenset(
            [
                "decrease",
                "decreases",
                "decreased",
                "fall",
                "falls",
                "fell",
                "decline",
                "lower",
            ]
        ),
    ),
    (
        frozenset(["approve", "approves", "approved", "accept", "accepts", "accepted"]),
        frozenset(["reject", "rejects", "rejected", "deny", "denies", "denied"]),
    ),
    (
        frozenset({"true", "successful", "success"}),
        frozenset({"false", "unsuccessful", "failure"}),
    ),
)


def _tokens(text: str) -> frozenset[str]:
    tokens = set(words(text) - _STOPWORDS - HEDGES - _NEGATIONS)
    tokens = {token for token in tokens if not token.endswith("n't")}
    for index, (positive, negative) in enumerate(_OPPOSITES):
        if tokens & (positive | negative):
            tokens -= positive | negative
            tokens.add(f"polarity_{index}")
    return frozenset(tokens)


def _opposes(left: str, right: str) -> bool:
    a, b = words(left), words(right)
    neg_a = bool(a & _NEGATIONS) or any(w.endswith("n't") for w in a)
    neg_b = bool(b & _NEGATIONS) or any(w.endswith("n't") for w in b)
    if neg_a != neg_b:
        return True
    if any((a & p and b & n) or (a & n and b & p) for p, n in _OPPOSITES):
        return True
    numbers_a = re.findall(r"\d+(?:[.,]\d+)*%?", left)
    numbers_b = re.findall(r"\d+(?:[.,]\d+)*%?", right)
    return bool(numbers_a and numbers_b and numbers_a != numbers_b)


def _host(claim: ExtractedClaim) -> str:
    return (urlsplit(str(claim.source_url)).hostname or "").removeprefix("www.")


def verify_claims(
    claims: list[ExtractedClaim], items: list[ContentItem]
) -> list[VerifiedClaim]:
    """Match each claim against other source sentences using Jaccard >= 0.5.

    Require two shared content tokens. Same URL, item ID, source name, or host
    cannot corroborate the origin. Preserve every matching excerpt, but count
    each independent source only once. Hedged evidence never establishes support.
    """
    if not isinstance(claims, list) or any(
        not isinstance(claim, ExtractedClaim) for claim in claims
    ):
        raise ValueError("claims must be a list of ExtractedClaim instances.")
    candidates = extract_claims(items)
    prepared = [
        (c, _tokens(c.text), canonicalize_url(str(c.source_url))) for c in candidates
    ]
    results: list[VerifiedClaim] = []
    for claim in claims:
        evidence: list[EvidenceReference] = []
        flags: list[UncertaintyFlag] = []
        origin_url = canonicalize_url(str(claim.source_url))
        origin_name = claim.source_name.casefold()
        origin_host = _host(claim)
        claim_tokens = _tokens(claim.text)
        if words(claim.text) & HEDGES:
            flags.append(
                UncertaintyFlag(
                    claim_id=claim.id,
                    code="hedging",
                    message="Claim contains hedging cues.",
                    source_url=claim.source_url,
                )
            )
        if claim.claim_type in {ClaimType.OPINION, ClaimType.PREDICTION}:
            flags.append(
                UncertaintyFlag(
                    claim_id=claim.id,
                    code="subjective"
                    if claim.claim_type == ClaimType.OPINION
                    else "prediction",
                    message="Opinions and predictions cannot establish verified facts.",
                    source_url=claim.source_url,
                )
            )
        for candidate, tokens, url in prepared:
            if (
                url == origin_url
                or candidate.source_name.casefold() == origin_name
                or _host(candidate) == origin_host
                or (
                    claim.source_item_id is not None
                    and candidate.source_item_id == claim.source_item_id
                )
            ):
                continue
            similarity, shared = jaccard_similarity(claim_tokens, tokens)
            if similarity < 0.5 or shared < 2:
                continue
            relationship: Literal["supporting", "conflicting", "uncertain"] = (
                "supporting"
            )
            if _opposes(claim.text, candidate.text):
                relationship = "conflicting"
            elif words(candidate.text) & HEDGES or candidate.claim_type in {
                ClaimType.OPINION,
                ClaimType.PREDICTION,
            }:
                relationship = "uncertain"
            evidence.append(
                EvidenceReference(
                    source_item_id=candidate.source_item_id,
                    source_url=candidate.source_url,
                    source_name=candidate.source_name,
                    excerpt=candidate.text,
                    similarity=similarity,
                    relationship=relationship,
                )
            )
            if relationship != "supporting":
                flags.append(
                    UncertaintyFlag(
                        claim_id=claim.id,
                        code="conflict" if relationship == "conflicting" else "hedging",
                        message=(
                            "Matching evidence contains opposing polarity or numbers."
                            if relationship == "conflicting"
                            else "Matching evidence is uncertain or subjective."
                        ),
                        source_url=candidate.source_url,
                    )
                )
        evidence.sort(key=lambda e: (str(e.source_url), e.source_name, e.excerpt))
        names: set[str] = set()
        hosts: set[str] = set()
        source_ids: set[str] = set()
        for reference in evidence:
            name = reference.source_name.casefold()
            host = (urlsplit(str(reference.source_url)).hostname or "").removeprefix(
                "www."
            )
            if (
                reference.relationship != "supporting"
                or name in names
                or host in hosts
                or (
                    reference.source_item_id is not None
                    and reference.source_item_id in source_ids
                )
            ):
                continue
            names.add(name)
            hosts.add(host)
            if reference.source_item_id is not None:
                source_ids.add(reference.source_item_id)
        if any(flag.code == "conflict" for flag in flags):
            status = VerificationStatus.CONFLICTING
        elif flags:
            status = VerificationStatus.UNCERTAIN
        elif len(names) >= 2:
            status = VerificationStatus.SUPPORTED
        else:
            status = (
                VerificationStatus.PARTIALLY_SUPPORTED
                if names
                else VerificationStatus.UNVERIFIED
            )
            flags.append(
                UncertaintyFlag(
                    claim_id=claim.id,
                    code="insufficient_evidence",
                    message=(
                        "Fewer than two other independent sources "
                        "corroborate this claim."
                    ),
                )
            )
        results.append(
            VerifiedClaim(
                claim=claim,
                status=status,
                evidence=evidence,
                uncertainty_flags=flags,
            )
        )
    return results
