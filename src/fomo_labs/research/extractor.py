"""Deterministic English sentence extraction without models or network access."""

import hashlib
import json
import re

from fomo_labs.models import ContentItem
from fomo_labs.research.schemas import ClaimType, ExtractedClaim

_WORDS = re.compile(r"\b\w+(?:['’]\w+)?\b", re.UNICODE)
_SENTENCES = re.compile(r"(?<=[.!?])\s+|[\r\n]+")
HEDGES = frozenset({"may", "might", "reportedly", "rumor", "rumour", "estimated"})


def words(text: str) -> frozenset[str]:
    """Return case-insensitive whole words, including contractions."""
    return frozenset(_WORDS.findall(text.casefold().replace("’", "'")))


def _classify(text: str) -> ClaimType:
    tokens = words(text)
    if tokens & {"opinion", "believe", "think", "best", "worst"}:
        return ClaimType.OPINION
    if tokens & {"will", "predict", "predicts", "predicted", "forecast", "expected"}:
        return ClaimType.PREDICTION
    if tokens & {
        "announce",
        "announces",
        "announced",
        "launch",
        "launches",
        "launched",
        "release",
        "releases",
        "released",
        "unveiled",
    }:
        return ClaimType.ANNOUNCEMENT
    if tokens & {"than", "versus", "vs", "compared", "outperforms"}:
        return ClaimType.COMPARISON
    if re.search(r"\d", text):
        return ClaimType.STATISTIC
    return ClaimType.FACT


def extract_claims(items: list[ContentItem]) -> list[ExtractedClaim]:
    """Extract title/description sentences in input order, deduplicating IDs.

    Questions and non-word fragments are ignored. Unclassified declarative text
    is a candidate fact, not a verified fact. Decimal points remain intact.
    IDs depend only on provenance and normalized sentence text, never timestamps.
    """
    if not isinstance(items, list) or any(
        not isinstance(i, ContentItem) for i in items
    ):
        raise ValueError("items must be a list of ContentItem instances.")
    claims: list[ExtractedClaim] = []
    seen: set[str] = set()
    for item in items:
        for part in (item.title, item.description or ""):
            for sentence in _SENTENCES.split(part):
                sentence = " ".join(sentence.split())
                if not words(sentence) or sentence.endswith("?"):
                    continue
                identity = json.dumps(
                    [
                        item.id,
                        str(item.source_url),
                        item.source_name.casefold(),
                        sentence.casefold().rstrip(".!?"),
                    ],
                    ensure_ascii=False,
                )
                claim_id = hashlib.sha256(identity.encode()).hexdigest()
                if claim_id in seen:
                    continue
                seen.add(claim_id)
                claims.append(
                    ExtractedClaim(
                        id=claim_id,
                        text=sentence,
                        claim_type=_classify(sentence),
                        source_item_id=item.id,
                        source_url=item.source_url,
                        source_name=item.source_name,
                    )
                )
    return claims
