"""Repository for deterministic, transactional discovery persistence."""

import hashlib
import time
import unicodedata
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from fomo_labs.core.logging import get_logger
from fomo_labs.database.models import (
    MAX_SOURCE_NAME_LENGTH,
    DiscoveredItem,
    DiscoveredItemSource,
    is_sqlite_lock_error,
)
from fomo_labs.models import ContentCategory, ContentItem, ContentType, SourceType

MAX_DESCRIPTION_LENGTH = 1000
FINGERPRINT_VERSION = "v1"
MAX_LOCK_RETRY_ATTEMPTS = 3
LOCK_RETRY_BACKOFFS: tuple[float, ...] = (0.02, 0.05)
MAX_SEEN_HISTORY_LIMIT = 500

_CONTENT_TYPE_RANK: dict[ContentType, int] = {
    ContentType.OTHER: 0,
    ContentType.ARTICLE: 1,
    ContentType.DISCUSSION: 2,
    ContentType.NEWS: 3,
    ContentType.PRODUCT: 4,
    ContentType.VIDEO: 5,
    ContentType.MODEL: 6,
    ContentType.DATASET: 7,
    ContentType.REPOSITORY: 8,
    ContentType.RESEARCH_PAPER: 9,
}

ItemDiscoveryStatus = Literal["new", "seen", "updated"]

logger = get_logger("database.repository")


class PersistenceError(Exception):
    """Sanitized exception raised when discovery persistence fails safely."""


class DiscoveryRecord(BaseModel):
    """A discovered ContentItem paired with its originating SourceType."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    item: ContentItem
    source_type: SourceType


class PersistenceSummary(BaseModel):
    """Deterministic per-run accounting returned by record_discoveries()."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    persisted: bool
    input_record_count: int = Field(ge=0)
    unique_item_count: int = Field(ge=0)
    new_item_count: int = Field(ge=0)
    seen_item_count: int = Field(ge=0)
    updated_item_count: int = Field(ge=0)
    new_source_sighting_count: int = Field(ge=0)
    updated_source_sighting_count: int = Field(ge=0)

    @model_validator(mode="after")
    def _validate_invariants(self) -> "PersistenceSummary":
        item_sum = self.new_item_count + self.seen_item_count + self.updated_item_count
        sighting_sum = (
            self.new_source_sighting_count + self.updated_source_sighting_count
        )
        if not self.persisted:
            if self.unique_item_count != 0 or item_sum != 0 or sighting_sum != 0:
                raise ValueError(
                    "Non-persisted summary must have zero unique, item, and "
                    "sighting counts."
                )
            return self
        if item_sum != self.unique_item_count:
            raise ValueError(
                "new_item_count + seen_item_count + updated_item_count must equal "
                "unique_item_count."
            )
        if not (1 <= self.unique_item_count <= self.input_record_count):
            raise ValueError(
                "unique_item_count must be between 1 and input_record_count."
            )
        if not (self.unique_item_count <= sighting_sum <= self.input_record_count):
            raise ValueError(
                "Source sighting counts must be between unique_item_count and "
                "input_record_count."
            )
        return self


def _empty_summary() -> PersistenceSummary:
    return PersistenceSummary(
        persisted=False,
        input_record_count=0,
        unique_item_count=0,
        new_item_count=0,
        seen_item_count=0,
        updated_item_count=0,
        new_source_sighting_count=0,
        updated_source_sighting_count=0,
    )


def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _ensure_utc(value: datetime, *, field_name: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise PersistenceError(f"{field_name} must be timezone-aware.")
    return value.astimezone(UTC)


def _validate_strict_int(
    value: object,
    *,
    name: str,
    minimum: int,
    maximum: int,
) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or value < minimum
        or value > maximum
    ):
        raise ValueError(f"{name} must be an integer between {minimum} and {maximum}.")
    return value


def normalize_stored_description(description: str | None) -> str | None:
    """Strip, normalize empty values to None, and cap description length."""
    if description is None:
        return None
    cleaned = description.strip()
    if not cleaned:
        return None
    return cleaned[:MAX_DESCRIPTION_LENGTH]


def _normalize_for_fingerprint(text: str) -> str:
    normalized = unicodedata.normalize("NFKC", text)
    collapsed = " ".join(normalized.split())
    return collapsed.casefold()


def compute_content_fingerprint(title: str, description: str | None) -> str:
    """Compute a versioned, length-prefixed UTF-8 SHA-256 content fingerprint.

    Truncates ``description`` using ``normalize_stored_description()`` before
    NFKC normalization, whitespace collapsing, and casefolding so recomputing
    from persisted database columns always yields the exact same digest.
    """
    norm_title = _normalize_for_fingerprint(title)
    stored_desc = normalize_stored_description(description)
    norm_desc = "" if stored_desc is None else _normalize_for_fingerprint(stored_desc)

    title_bytes = norm_title.encode("utf-8")
    desc_bytes = norm_desc.encode("utf-8")
    payload = (
        f"{FINGERPRINT_VERSION}\0"
        f"{len(title_bytes)}:{norm_title}\0"
        f"{len(desc_bytes)}:{norm_desc}"
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True)
class _PreparedRecord:
    record: DiscoveryRecord
    canonical_url: str
    canonical_url_hash: str
    original_url: str
    original_url_hash: str
    norm_source_name: str
    title: str
    description: str | None
    published_at: datetime | None
    discovered_at: datetime
    sort_key: tuple[Any, ...]


@dataclass(frozen=True)
class _MergedSighting:
    source_name: str
    normalized_source_name: str
    source_type: str
    original_url_hash: str
    original_url: str
    first_seen_at: datetime
    last_seen_at: datetime


@dataclass(frozen=True)
class _MergedItem:
    canonical_url_hash: str
    canonical_url: str
    original_url: str
    title: str
    description: str | None
    first_source_name: str
    first_source_type: str
    category: ContentCategory
    content_type: ContentType
    published_at: datetime | None
    first_seen_at: datetime
    last_seen_at: datetime
    content_fingerprint: str
    records: tuple[_PreparedRecord, ...]
    sightings: tuple[_MergedSighting, ...]


def _select_best_title(records: Sequence[_PreparedRecord]) -> str:
    """Select best non-empty title deterministically across prepared records."""
    winner = min(
        records,
        key=lambda rec: (
            0 if rec.published_at is not None else 1,
            0 if rec.description is not None else 1,
            -len(rec.title),
            rec.sort_key,
        ),
    )
    return winner.title


def _select_best_description(
    records: Sequence[_PreparedRecord],
    *,
    anchor_norm_source: str | None = None,
) -> str | None:
    """Select longest non-None normalized description with deterministic tie-break."""
    candidates = [rec for rec in records if rec.description is not None]
    if not candidates:
        return None
    winner = min(
        candidates,
        key=lambda rec: (
            -len(rec.description or ""),
            (
                0
                if (
                    anchor_norm_source is not None
                    and rec.norm_source_name == anchor_norm_source
                )
                else 1
            ),
            rec.sort_key,
        ),
    )
    return winner.description


def _prepare_and_merge_batch(
    records: Sequence[DiscoveryRecord],
) -> tuple[_MergedItem, ...]:
    """Validate, collapse, and deterministically merge records per canonical URL."""
    # Deferred imports prevent a circular import between trends.__init__ (which
    # imports trends.pipeline -> database.repository) and database.__init__.
    from fomo_labs.trends.dedup import (
        canonicalize_url,
        item_sort_key,
        normalize_source_name,
    )

    groups: dict[str, list[_PreparedRecord]] = {}
    for record in records:
        item = record.item
        original_url = str(item.source_url)
        try:
            canonical_url = canonicalize_url(original_url)
        except ValueError as exc:
            raise PersistenceError("Record contains an invalid canonical URL.") from exc

        canon_hash = _sha256_hex(canonical_url)
        orig_hash = _sha256_hex(original_url)
        norm_source = normalize_source_name(item.source_name)
        if (
            len(item.source_name) > MAX_SOURCE_NAME_LENGTH
            or len(norm_source) > MAX_SOURCE_NAME_LENGTH
        ):
            raise PersistenceError(
                f"Source name must be at most {MAX_SOURCE_NAME_LENGTH} characters."
            )
        published_utc = (
            _ensure_utc(item.published_at, field_name="published_at")
            if item.published_at is not None
            else None
        )
        discovered_utc = _ensure_utc(item.discovered_at, field_name="discovered_at")
        sort_key = (
            item_sort_key(item),
            record.source_type.value,
            original_url,
        )
        prepared = _PreparedRecord(
            record=record,
            canonical_url=canonical_url,
            canonical_url_hash=canon_hash,
            original_url=original_url,
            original_url_hash=orig_hash,
            norm_source_name=norm_source,
            title=item.title.strip(),
            description=normalize_stored_description(item.description),
            published_at=published_utc,
            discovered_at=discovered_utc,
            sort_key=sort_key,
        )

        existing_group = groups.get(canon_hash)
        if existing_group is not None:
            if existing_group[0].canonical_url != canonical_url:
                raise PersistenceError(
                    "Canonical URL hash collision detected within discovery batch."
                )
            existing_group.append(prepared)
        else:
            groups[canon_hash] = [prepared]

    merged_items: list[_MergedItem] = []
    for canon_hash in sorted(groups):
        ordered = sorted(groups[canon_hash], key=lambda rec: rec.sort_key)
        anchor = ordered[0]

        first_seen_at = min(rec.discovered_at for rec in ordered)
        last_seen_at = max(rec.discovered_at for rec in ordered)
        pub_candidates = [
            rec.published_at for rec in ordered if rec.published_at is not None
        ]
        published_at = min(pub_candidates) if pub_candidates else None

        title = _select_best_title(ordered)
        description = _select_best_description(
            ordered,
            anchor_norm_source=anchor.norm_source_name,
        )
        category = min(
            ordered,
            key=lambda rec: (
                0 if rec.record.item.category != ContentCategory.OTHER else 1,
                rec.sort_key,
            ),
        ).record.item.category
        content_type = max(
            (rec.record.item.content_type for rec in ordered),
            key=lambda ct: _CONTENT_TYPE_RANK[ct],
        )
        fingerprint = compute_content_fingerprint(title, description)

        sighting_groups: dict[tuple[str, str], list[_PreparedRecord]] = {}
        for rec in ordered:
            sighting_key = (rec.norm_source_name, rec.original_url_hash)
            bucket = sighting_groups.get(sighting_key)
            if bucket is not None:
                if bucket[0].original_url != rec.original_url:
                    raise PersistenceError(
                        "Original URL hash collision detected within discovery batch."
                    )
                bucket.append(rec)
            else:
                sighting_groups[sighting_key] = [rec]

        merged_sightings: list[_MergedSighting] = []
        for sighting_key in sorted(sighting_groups):
            s_ordered = sorted(sighting_groups[sighting_key], key=lambda r: r.sort_key)
            s_anchor = s_ordered[0]
            merged_sightings.append(
                _MergedSighting(
                    source_name=s_anchor.record.item.source_name,
                    normalized_source_name=s_anchor.norm_source_name,
                    source_type=s_anchor.record.source_type.value,
                    original_url_hash=s_anchor.original_url_hash,
                    original_url=s_anchor.original_url,
                    first_seen_at=min(r.discovered_at for r in s_ordered),
                    last_seen_at=max(r.discovered_at for r in s_ordered),
                )
            )

        merged_items.append(
            _MergedItem(
                canonical_url_hash=canon_hash,
                canonical_url=anchor.canonical_url,
                original_url=anchor.original_url,
                title=title,
                description=description,
                first_source_name=anchor.record.item.source_name,
                first_source_type=anchor.record.source_type.value,
                category=category,
                content_type=content_type,
                published_at=published_at,
                first_seen_at=first_seen_at,
                last_seen_at=last_seen_at,
                content_fingerprint=fingerprint,
                records=tuple(ordered),
                sightings=tuple(merged_sightings),
            )
        )

    return tuple(merged_items)


def _apply_cross_run_merge(
    existing: DiscoveredItem,
    merged: _MergedItem,
    *,
    now_utc: datetime,
    normalize_source_name: Any,
) -> ItemDiscoveryStatus:
    """Apply deterministic cross-run metadata merge onto an existing row."""
    if existing.canonical_url != merged.canonical_url:
        raise PersistenceError("Canonical URL hash collision detected in storage.")

    updated = False
    norm_first_source = normalize_source_name(existing.first_source_name)
    first_source_records = [
        rec for rec in merged.records if rec.norm_source_name == norm_first_source
    ]

    # Title: authoritative updates only from the normalized first source.
    if first_source_records:
        best_fs_title = _select_best_title(first_source_records)
        if best_fs_title != existing.title:
            existing.title = best_fs_title
            updated = True

    # Description: fill when missing; never wipe with None; never downgrade length.
    if existing.description is None and merged.description is not None:
        existing.description = merged.description
        updated = True
    elif existing.description is not None and first_source_records:
        best_fs_desc = _select_best_description(first_source_records)
        if (
            best_fs_desc is not None
            and best_fs_desc != existing.description
            and len(best_fs_desc) >= len(existing.description)
        ):
            existing.description = best_fs_desc
            updated = True

    # Published timestamp: fill when missing, otherwise retain earliest valid UTC.
    if (existing.published_at is None and merged.published_at is not None) or (
        existing.published_at is not None
        and merged.published_at is not None
        and merged.published_at < existing.published_at
    ):
        existing.published_at = merged.published_at
        updated = True

    # Category: upgrade "other" -> non-"other" only.
    if (
        existing.category == ContentCategory.OTHER.value
        and merged.category != ContentCategory.OTHER
    ):
        existing.category = merged.category.value
        updated = True

    # Content type: upgrade strictly by specificity rank.
    existing_rank = _CONTENT_TYPE_RANK[ContentType(existing.content_type)]
    incoming_rank = _CONTENT_TYPE_RANK[merged.content_type]
    if incoming_rank > existing_rank:
        existing.content_type = merged.content_type.value
        updated = True

    # Keep fingerprint synchronized with final persisted (title, description).
    existing.content_fingerprint = compute_content_fingerprint(
        existing.title,
        existing.description,
    )
    existing.last_seen_at = max(existing.last_seen_at, merged.last_seen_at)
    existing.discovery_count += 1
    existing.updated_at = now_utc

    return "updated" if updated else "seen"


class DiscoveryRepository:
    """Transactional persistence repository for discovered content and sightings."""

    def __init__(self, session: Session) -> None:
        """Bind the repository to a caller-managed SQLAlchemy Session."""
        self._session = session

    def _assert_idle_session(self) -> None:
        if (
            self._session.in_transaction()
            or self._session.new
            or self._session.dirty
            or self._session.deleted
        ):
            raise PersistenceError(
                "DiscoveryRepository.record_discoveries() requires an idle session "
                "with no active transaction or pending changes."
            )

    def _load_existing_items(
        self,
        hashes: Sequence[str],
        *,
        is_postgres: bool,
    ) -> dict[str, DiscoveredItem]:
        stmt = (
            select(DiscoveredItem)
            .where(DiscoveredItem.canonical_url_hash.in_(hashes))
            .order_by(DiscoveredItem.canonical_url_hash.asc())
        )
        if is_postgres:
            stmt = stmt.with_for_update()
        return {
            row.canonical_url_hash: row for row in self._session.scalars(stmt).all()
        }

    def _load_existing_sightings(
        self,
        item_ids: Sequence[int],
        *,
        is_postgres: bool,
    ) -> dict[tuple[int, str, str], DiscoveredItemSource]:
        if not item_ids:
            return {}
        stmt = (
            select(DiscoveredItemSource)
            .where(DiscoveredItemSource.item_id.in_(item_ids))
            .order_by(
                DiscoveredItemSource.item_id.asc(),
                DiscoveredItemSource.normalized_source_name.asc(),
                DiscoveredItemSource.original_url_hash.asc(),
            )
        )
        if is_postgres:
            stmt = stmt.with_for_update()
        return {
            (row.item_id, row.normalized_source_name, row.original_url_hash): row
            for row in self._session.scalars(stmt).all()
        }

    def _execute_attempt(
        self,
        merged_items: tuple[_MergedItem, ...],
        *,
        input_record_count: int,
        now_utc: datetime,
    ) -> PersistenceSummary:
        from fomo_labs.trends.dedup import normalize_source_name

        conn = self._session.connection()
        dialect_name = conn.dialect.name
        is_sqlite = dialect_name == "sqlite"
        is_postgres = dialect_name == "postgresql"

        if is_sqlite:
            conn.exec_driver_sql("BEGIN IMMEDIATE")

        hashes = [item.canonical_url_hash for item in merged_items]
        existing_items = self._load_existing_items(hashes, is_postgres=is_postgres)

        new_item_count = 0
        seen_item_count = 0
        updated_item_count = 0
        item_rows: dict[str, DiscoveredItem] = {}

        for merged in merged_items:
            existing = existing_items.get(merged.canonical_url_hash)
            if existing is not None:
                status = _apply_cross_run_merge(
                    existing,
                    merged,
                    now_utc=now_utc,
                    normalize_source_name=normalize_source_name,
                )
                if status == "updated":
                    updated_item_count += 1
                else:
                    seen_item_count += 1
                item_rows[merged.canonical_url_hash] = existing
                continue

            new_row = DiscoveredItem(
                canonical_url_hash=merged.canonical_url_hash,
                canonical_url=merged.canonical_url,
                original_url=merged.original_url,
                title=merged.title,
                description=merged.description,
                first_source_name=merged.first_source_name,
                first_source_type=merged.first_source_type,
                category=merged.category.value,
                content_type=merged.content_type.value,
                published_at=merged.published_at,
                first_seen_at=merged.first_seen_at,
                last_seen_at=merged.last_seen_at,
                discovery_count=1,
                content_fingerprint=merged.content_fingerprint,
                created_at=now_utc,
                updated_at=now_utc,
            )
            if is_postgres:
                try:
                    with self._session.begin_nested():
                        self._session.add(new_row)
                        self._session.flush()
                except IntegrityError:
                    winner_stmt = (
                        select(DiscoveredItem)
                        .where(
                            DiscoveredItem.canonical_url_hash
                            == merged.canonical_url_hash
                        )
                        .with_for_update()
                    )
                    winner = self._session.scalars(winner_stmt).one_or_none()
                    if winner is None:
                        raise
                    status = _apply_cross_run_merge(
                        winner,
                        merged,
                        now_utc=now_utc,
                        normalize_source_name=normalize_source_name,
                    )
                    if status == "updated":
                        updated_item_count += 1
                    else:
                        seen_item_count += 1
                    item_rows[merged.canonical_url_hash] = winner
                    continue
            else:
                self._session.add(new_row)
                self._session.flush()

            new_item_count += 1
            item_rows[merged.canonical_url_hash] = new_row

        existing_ids = [row.id for row in existing_items.values()]
        if is_postgres:
            # Also load any rows resolved via savepoint conflict recovery.
            existing_ids = [row.id for row in item_rows.values()]
        existing_sightings = self._load_existing_sightings(
            sorted(set(existing_ids)),
            is_postgres=is_postgres,
        )

        new_sighting_count = 0
        updated_sighting_count = 0

        for merged in merged_items:
            parent = item_rows[merged.canonical_url_hash]
            for sighting in merged.sightings:
                s_key = (
                    parent.id,
                    sighting.normalized_source_name,
                    sighting.original_url_hash,
                )
                existing_sighting = existing_sightings.get(s_key)
                if existing_sighting is not None:
                    if existing_sighting.original_url != sighting.original_url:
                        raise PersistenceError(
                            "Original URL hash collision detected in storage."
                        )
                    existing_sighting.last_seen_at = max(
                        existing_sighting.last_seen_at,
                        sighting.last_seen_at,
                    )
                    existing_sighting.discovery_count += 1
                    updated_sighting_count += 1
                    continue

                new_sighting = DiscoveredItemSource(
                    item_id=parent.id,
                    source_name=sighting.source_name,
                    normalized_source_name=sighting.normalized_source_name,
                    source_type=sighting.source_type,
                    original_url_hash=sighting.original_url_hash,
                    original_url=sighting.original_url,
                    first_seen_at=sighting.first_seen_at,
                    last_seen_at=sighting.last_seen_at,
                    discovery_count=1,
                )
                if is_postgres:
                    try:
                        with self._session.begin_nested():
                            self._session.add(new_sighting)
                            self._session.flush()
                    except IntegrityError:
                        winner_s_stmt = (
                            select(DiscoveredItemSource)
                            .where(
                                DiscoveredItemSource.item_id == parent.id,
                                DiscoveredItemSource.normalized_source_name
                                == sighting.normalized_source_name,
                                DiscoveredItemSource.original_url_hash
                                == sighting.original_url_hash,
                            )
                            .with_for_update()
                        )
                        winner_s = self._session.scalars(winner_s_stmt).one_or_none()
                        if winner_s is None:
                            raise
                        if winner_s.original_url != sighting.original_url:
                            raise PersistenceError(
                                "Original URL hash collision detected in storage."
                            ) from None
                        winner_s.last_seen_at = max(
                            winner_s.last_seen_at,
                            sighting.last_seen_at,
                        )
                        winner_s.discovery_count += 1
                        updated_sighting_count += 1
                        existing_sightings[s_key] = winner_s
                        continue
                else:
                    self._session.add(new_sighting)
                    self._session.flush()

                new_sighting_count += 1
                existing_sightings[s_key] = new_sighting

        self._session.commit()

        return PersistenceSummary(
            persisted=True,
            input_record_count=input_record_count,
            unique_item_count=len(merged_items),
            new_item_count=new_item_count,
            seen_item_count=seen_item_count,
            updated_item_count=updated_item_count,
            new_source_sighting_count=new_sighting_count,
            updated_source_sighting_count=updated_sighting_count,
        )

    def record_discoveries(
        self,
        records: Sequence[DiscoveryRecord],
    ) -> PersistenceSummary:
        """Persist a discovery batch atomically with deterministic merging.

        Returns an empty ``PersistenceSummary(persisted=False, ...)`` without
        touching the database or opening a transaction when ``records`` is empty.

        For non-empty batches, requires an idle session with no active
        transaction or pending ORM state. On SQLite, acquires ``BEGIN IMMEDIATE``
        on the exact connection enlisted in ``self._session`` and retries
        transient lock failures up to ``MAX_LOCK_RETRY_ATTEMPTS`` times.
        """
        if not records:
            return _empty_summary()

        self._assert_idle_session()
        merged_items = _prepare_and_merge_batch(records)
        now_utc = datetime.now(UTC)
        input_record_count = len(records)

        for attempt in range(1, MAX_LOCK_RETRY_ATTEMPTS + 1):
            try:
                return self._execute_attempt(
                    merged_items,
                    input_record_count=input_record_count,
                    now_utc=now_utc,
                )
            except PersistenceError:
                self._session.rollback()
                logger.warning(
                    "Persistence rejected due to validation/collision error."
                )
                raise
            except SQLAlchemyError as exc:
                self._session.rollback()
                if is_sqlite_lock_error(exc) and attempt < MAX_LOCK_RETRY_ATTEMPTS:
                    logger.warning(
                        "Retrying discovery persistence after SQLite lock "
                        "(attempt=%d/%d).",
                        attempt,
                        MAX_LOCK_RETRY_ATTEMPTS,
                    )
                    time.sleep(LOCK_RETRY_BACKOFFS[attempt - 1])
                    continue
                logger.warning(
                    "Discovery persistence failed (%s).",
                    type(exc).__name__,
                )
                raise PersistenceError("Failed to persist discovery records.") from exc

        raise PersistenceError("Failed to persist discovery records.")

    def get_recent_seen_history(
        self,
        *,
        limit: int = MAX_SEEN_HISTORY_LIMIT,
    ) -> list[ContentItem]:
        """Return up to ``limit`` most recently seen items as detached schemas.

        Releases its own read snapshot on exit when called on an idle session so
        subsequent ``record_discoveries()`` calls succeed on the same session.
        Leaves caller-owned active transactions untouched.
        """
        validated_limit = _validate_strict_int(
            limit,
            name="limit",
            minimum=1,
            maximum=MAX_SEEN_HISTORY_LIMIT,
        )
        started_tx = not self._session.in_transaction()
        try:
            stmt = (
                select(DiscoveredItem)
                .order_by(
                    DiscoveredItem.last_seen_at.desc(),
                    DiscoveredItem.canonical_url_hash.asc(),
                )
                .limit(validated_limit)
            )
            rows = self._session.scalars(stmt).all()
            return [
                ContentItem(
                    title=row.title,
                    description=row.description,
                    source_name=row.first_source_name,
                    source_url=row.canonical_url,
                    category=ContentCategory(row.category),
                    content_type=ContentType(row.content_type),
                    published_at=row.published_at,
                    discovered_at=row.last_seen_at,
                )
                for row in rows
            ]
        except SQLAlchemyError as exc:
            if started_tx:
                self._session.rollback()
            logger.warning(
                "Failed to load stored seen history (%s).",
                type(exc).__name__,
            )
            raise PersistenceError("Failed to load stored seen history.") from exc
        finally:
            if started_tx and self._session.in_transaction():
                self._session.rollback()
