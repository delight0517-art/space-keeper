"""Fail-closed policy for external build volume handoffs.

This module evaluates fresh platform observations supplied by the native
security-scoped picker and the build coordinator. It never discovers or mounts
volumes, creates disk images, moves source, or deletes artifacts itself.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import PurePosixPath
from typing import Any, Mapping

GIB = 1024 ** 3
METADATA_FILESYSTEMS = {"apfs", "hfs", "hfs+", "mac os extended"}


@dataclass(frozen=True)
class Decision:
    status: str
    reason: str
    target_path: str | None = None
    strategy: str | None = None
    remaining_bytes: int | None = None

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "reason": self.reason,
            "targetPath": self.target_path,
            "strategy": self.strategy,
            "remainingBytes": self.remaining_bytes,
        }


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamps must include a timezone")
    return parsed.astimezone(timezone.utc)


def _path_is_within(path: str, root: str) -> bool:
    candidate = PurePosixPath(path)
    base = PurePosixPath(root)
    return candidate == base or base in candidate.parents


def evaluate_build_target(
    record: Mapping[str, Any], *, now: datetime | None = None
) -> Decision:
    """Choose a target only when the exact volume, grant, path, and reserves pass."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        volume = record["volume"]
        grant = record["authorization"]
        capacity = record["capacity"]
        target = record["buildTarget"]
        if record.get("schemaVersion") != 1:
            return Decision("blocked", "unsupported_contract")
        if not volume.get("connected"):
            return Decision("blocked", "volume_disconnected")
        if volume.get("uuid") != grant.get("volumeUuid"):
            return Decision("blocked", "volume_identity_changed")
        if not grant.get("bookmarkValid"):
            return Decision("blocked", "folder_access_unavailable")
        if grant.get("revokedAt"):
            return Decision("blocked", "authorization_revoked")
        if grant.get("purpose") != "build-output":
            return Decision("blocked", "purpose_not_authorized")
        granted_at = _time(grant.get("grantedAt"))
        expires_at = _time(grant.get("expiresAt"))
        if not granted_at or granted_at > now or (expires_at and expires_at <= now):
            return Decision("blocked", "authorization_expired_or_not_yet_valid")
        root = grant.get("path")
        target_path = target.get("path")
        mount = volume.get("mountPoint")
        if not all(isinstance(value, str) and value.startswith("/") for value in (root, target_path, mount)):
            return Decision("blocked", "invalid_authorized_path")
        if not _path_is_within(root, mount) or not _path_is_within(target_path, root):
            return Decision("blocked", "path_outside_authorization")
        if volume.get("freeBytes", -1) > volume.get("totalBytes", -1):
            return Decision("blocked", "invalid_volume_capacity")
        peak = int(capacity["expectedPeakBytes"])
        side_effects = int(capacity["internalSideEffectBytes"])
        volume_remaining = int(volume["freeBytes"]) - int(capacity["reservedBytes"]) - peak
        internal_remaining = int(capacity["internalFreeBytes"]) - side_effects
        if volume_remaining < int(capacity["volumeReserveBytes"]):
            return Decision("blocked", "external_volume_reserve_would_be_breached", remaining_bytes=volume_remaining)
        if internal_remaining < int(capacity["internalReserveBytes"]):
            return Decision("blocked", "internal_reserve_would_be_breached", remaining_bytes=internal_remaining)
        max_bytes = grant.get("maxBytes")
        if max_bytes is not None and peak > int(max_bytes):
            return Decision("blocked", "authorization_capacity_exceeded")

        fs = str(volume.get("filesystem", "")).strip().casefold()
        strategy = target.get("strategy")
        needs_metadata = bool(target.get("requiresMetadataFilesystem"))
        if needs_metadata and fs not in METADATA_FILESYSTEMS:
            if fs != "exfat" or strategy != "apfs-disk-image":
                return Decision("blocked", "metadata_filesystem_required")
            image_mount = target.get("diskImageMountPoint")
            image_uuid = target.get("diskImageUuid")
            if not image_uuid or not image_mount or not _path_is_within(image_mount, root):
                return Decision("blocked", "approved_apfs_image_not_mounted")
            return Decision("ready", "authorized_apfs_image", image_mount, strategy, volume_remaining)
        if strategy != "direct":
            return Decision("blocked", "build_target_strategy_mismatch")
        return Decision("ready", "authorized_direct_target", target_path, strategy, volume_remaining)
    except (KeyError, TypeError, ValueError, OverflowError):
        return Decision("blocked", "incomplete_or_invalid_observation")


def evaluate_retention_candidate(
    record: Mapping[str, Any], *, now: datetime | None = None
) -> Decision:
    """Allow expiry only for the same idle, disposable external build artifact."""
    now = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    try:
        volume = record["volume"]
        grant = record["authorization"]
        candidate = record["candidateSafety"]
        if not volume.get("connected") or not grant.get("bookmarkValid"):
            return Decision("deferred", "volume_or_folder_access_unavailable")
        if candidate.get("kind") != "external-build-output" or candidate.get("artifactOnly") is not True:
            return Decision("blocked", "candidate_not_disposable_build_output")
        if candidate.get("volumeUuid") != volume.get("uuid") or candidate.get("volumeUuid") != grant.get("volumeUuid"):
            return Decision("deferred", "volume_identity_changed")
        if grant.get("purpose") != "build-output" or grant.get("revokedAt"):
            return Decision("blocked", "build_output_authorization_missing")
        checks = ("identityValid", "fingerprintValid", "taskLeaseIdle", "activeProcessesAbsent", "openFilesAbsent")
        if not all(candidate.get(check) is True for check in checks):
            return Decision("deferred", "fresh_artifact_safety_check_failed")
        expiry = _time(candidate.get("expiresAt"))
        if expiry is None:
            return Decision("blocked", "expiry_not_configured")
        if expiry > now:
            return Decision("deferred", "expiry_not_reached")
        return Decision("eligible", "expired_verified_external_build_output")
    except (KeyError, TypeError, ValueError, OverflowError):
        return Decision("blocked", "incomplete_or_invalid_observation")
