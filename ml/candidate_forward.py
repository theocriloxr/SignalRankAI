"""Forward-proof governance for ML challenger models.

This module never changes serving decisions while collecting evidence. It reads
candidate_shadow observations, counts only tracked outcomes as resolved, and
decides whether the active candidate has enough evidence for promotion review.
"""

from __future__ import annotations

import logging
import math
import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from typing import Any

from utils.timeutils import now_utc_naive
from ml.artifact_store import artifact_review_hash


def _candidate_db_priority():
    from db.priority import DBPriority

    role = str(os.getenv("DB_ROLE") or os.getenv("RUN_MODE") or os.getenv("SERVICE_ROLE") or "").strip().lower()
    return DBPriority.ANALYTICS if role == "analytics" or role.startswith("analytics-") else DBPriority.BACKGROUND


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _env_int(name: str, default: int) -> int:
    try:
        return int(float(os.getenv(name, str(default)) or default))
    except (TypeError, ValueError):
        return int(default)


def _env_float(name: str, default: float) -> float:
    try:
        return float(os.getenv(name, str(default)) or default)
    except (TypeError, ValueError):
        return float(default)


def _parse_dt(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        dt = value
    else:
        raw = str(value or "").strip()
        if not raw:
            return None
        try:
            dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        except Exception:
            return None
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc).replace(tzinfo=None)
    return dt


def _outcome_class(value: Any) -> str | None:
    raw = str(value or "").strip().lower()
    if raw in {"win", "tp", "tp1", "tp2", "tp3", "partial_tp"} or raw.startswith("tp"):
        return "win"
    if raw in {"loss", "sl", "stop", "stop_loss"}:
        return "loss"
    return None


def _boolish(value: Any) -> bool:
    if isinstance(value, bool):
        return value
    return str(value or "").strip().lower() in {"1", "true", "yes", "on", "pass", "passed"}


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        numeric = float(value)
        return numeric if math.isfinite(numeric) else float(default)
    except Exception:
        return float(default)


def _row_r_multiple(row: Any, outcome: str) -> float | None:
    entry = _safe_float(getattr(row, "entry", 0.0))
    stop = _safe_float(getattr(row, "stop_loss", 0.0))
    target = _safe_float(getattr(row, "take_profit", None))
    direction = str(getattr(row, "direction", "") or "").strip().lower()
    if not (entry > 0 and stop > 0 and target > 0):
        return None
    if direction in {"long", "buy"}:
        if not stop < entry < target:
            return None
    elif direction in {"short", "sell"}:
        if not target < entry < stop:
            return None
    else:
        return None
    risk = abs(entry - stop)
    reward = abs(target - entry)
    if risk <= 0.0 or reward <= 0.0:
        return None
    return reward / risk if outcome == "win" else -1.0


def _decision_stats(rows: list[tuple[Any, dict[str, Any], str]], key: str) -> dict[str, Any]:
    selected = [(row, features, outcome) for row, features, outcome in rows if _boolish(features.get(key))]
    valid = [(value, outcome) for row, _, outcome in selected
             if (value := _row_r_multiple(row, outcome)) is not None]
    usable = [value for value, _ in valid]
    wins = sum(1 for _, outcome in valid if outcome == "win")
    losses = sum(1 for _, outcome in valid if outcome == "loss")
    resolved = wins + losses
    gross_profit = sum(value for value in usable if value > 0.0)
    gross_loss = abs(sum(value for value in usable if value < 0.0))
    expectancy = (sum(usable) / len(usable)) if usable else 0.0
    profit_factor = gross_profit / gross_loss if gross_loss > 0.0 else None
    if len(usable) > 1:
        variance = sum((value - expectancy) ** 2 for value in usable) / (len(usable) - 1)
        lower95 = expectancy - 1.96 * (variance / len(usable)) ** 0.5
    else:
        lower95 = None
    return {
        "expected_r_lower95": lower95,
        "resolved": resolved,
        "wins": wins,
        "losses": losses,
        "win_rate": (wins / resolved) if resolved else 0.0,
        "expected_r": expectancy,
        "profit_factor": profit_factor,
        "invalid_geometry": len(selected) - len(valid),
    }


logger = logging.getLogger(__name__)

MIN_FORWARD_DAYS = 3

# One row per setup and hour, summed per day: R of the setups the candidate approved.
_DAILY_R_SQL = """
WITH setups AS (
  SELECT DISTINCT ON (asset, timeframe, meta->>'direction', meta->'features'->>'strategy_name',
                      date_trunc('hour', created_at))
         created_at, meta->>'actual_outcome' AS outcome, meta->>'direction' AS side,
         CAST(meta->>'entry' AS DOUBLE PRECISION) AS entry,
         CAST(meta->>'stop_loss' AS DOUBLE PRECISION) AS stop,
         CAST(substring(meta->>'take_profit' from '[0-9]+\\.?[0-9]*(?:[eE][-+]?[0-9]+)?') AS DOUBLE PRECISION) AS target
  FROM decision_log
  WHERE decision = 'rejected' AND meta->>'layer' = 'ml'
    AND meta->'features'->>'rejection_type' = 'candidate_shadow'
    AND meta->'features'->>'candidate_artifact_hash_sha256' = :artifact_hash
    AND created_at >= :cutoff AND created_at <= :observation_cutoff
    AND lower(meta->'features'->>'candidate_passed') IN ('true', '1')
    AND (meta->>'actual_outcome' LIKE 'tp%' OR meta->>'actual_outcome' IN ('win', 'loss', 'sl'))
  ORDER BY asset, timeframe, meta->>'direction', meta->'features'->>'strategy_name',
           date_trunc('hour', created_at), created_at
)
SELECT date_trunc('day', created_at) AS day, count(*) AS n,
       sum(CASE WHEN outcome IN ('sl', 'loss') THEN -1.0 ELSE abs(target - entry) / abs(entry - stop) END) AS r
FROM setups
WHERE (side IN ('long', 'buy') AND stop < entry AND entry < target)
   OR (side IN ('short', 'sell') AND target < entry AND entry < stop)
GROUP BY 1 ORDER BY 1
"""


# Reasons that only time can settle: the challenger keeps collecting instead of failing.
_IMMATURE = {"insufficient_forward_span", "insufficient_forward_days", "forward_proof_unavailable"}


def forward_edge_proof(daily: list[tuple[int, float]] | None) -> tuple[dict[str, Any], str | None]:
    """(statistics, reason it is not proof yet) from per-day (trades, total R)."""
    if daily is None:
        return {"trades": None, "days": None, "pooled_r": None, "lower_r": None}, "forward_proof_unavailable"
    from ml.edge_model import _clustered

    stats = {"trades": int(sum(n for n, _ in daily)), **_clustered([r for _, r in daily], [n for n, _ in daily])}
    if stats["days"] < MIN_FORWARD_DAYS or stats["lower_r"] is None:
        return stats, "insufficient_forward_days"
    if float(stats["lower_r"]) <= 0.0:
        return stats, "candidate_edge_not_proven"
    return stats, None


def high_pass_rate_proven(stats: dict[str, Any], *, min_resolved: int, min_lower_r: float,
                          min_profit_factor: float) -> bool:
    """Proof that a candidate passing most setups still makes money on the ones it passes."""
    lower = stats.get("expected_r_lower95")
    pf = stats.get("profit_factor")
    return (int(stats.get("resolved") or 0) >= min_resolved and lower is not None and float(lower) > min_lower_r
            and pf is not None and float(pf) >= min_profit_factor)


async def load_active_candidate() -> dict[str, Any] | None:
    from db.models import MLModelArtifact
    from db.session import get_session
    from sqlalchemy import desc, select

    async with get_session(
        priority=_candidate_db_priority(),
        label="ml_candidate_forward_active_artifact",
        timeout_seconds=_env_float("ML_TRAINING_DB_TIMEOUT_SECONDS", 30.0),
        drop_if_busy=False,
    ) as session:
        row = (
            (
                await session.execute(
                    select(MLModelArtifact)
                    .where(
                        MLModelArtifact.model_name == "candidate",
                        MLModelArtifact.is_active.is_(True),
                    )
                    .order_by(desc(MLModelArtifact.created_at), desc(MLModelArtifact.id))
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            await session.rollback()
            return None
        payload = dict(getattr(row, "payload", {}) or {})
        snapshot = {
            "id": int(getattr(row, "id", 0) or 0),
            "registry_review_hash": artifact_review_hash(row),
            "artifact_hash_sha256": str(getattr(row, "artifact_hash_sha256", "") or ""),
            "model_version": str(getattr(row, "model_version", "") or ""),
            "feature_schema_version": str(getattr(row, "feature_schema_version", "") or ""),
            "schema_version": int(payload.get("schema_version") or 1),
            "feature_schema_hash_sha256": str(payload.get("feature_schema_hash_sha256") or ""),
            "training_run_id": str(payload.get("training_run_id") or ""),
            "trained_at": (getattr(row, "trained_at", None) or _parse_dt(payload.get("trained_at"))),
            "created_at": getattr(row, "created_at", None),
            "metrics": dict(getattr(row, "metrics", {}) or payload.get("metrics") or {}),
            "payload": payload,
        }
        await session.rollback()
        return snapshot


async def load_active_primary() -> dict[str, Any] | None:
    from db.models import MLModelArtifact
    from db.session import get_session
    from sqlalchemy import desc, select

    async with get_session(
        priority=_candidate_db_priority(),
        label="ml_candidate_forward_active_primary",
        timeout_seconds=_env_float("ML_TRAINING_DB_TIMEOUT_SECONDS", 30.0),
        drop_if_busy=False,
    ) as session:
        row = (
            (
                await session.execute(
                    select(MLModelArtifact)
                    .where(
                        MLModelArtifact.model_name == "primary",
                        MLModelArtifact.is_active.is_(True),
                    )
                    .order_by(desc(MLModelArtifact.created_at), desc(MLModelArtifact.id))
                    .limit(1)
                )
            )
            .scalars()
            .first()
        )
        if row is None:
            await session.rollback()
            return None
        payload = dict(getattr(row, "payload", {}) or {})
        snapshot = {
            "id": int(getattr(row, "id", 0) or 0),
            "registry_review_hash": artifact_review_hash(row),
            "artifact_hash_sha256": str(getattr(row, "artifact_hash_sha256", "") or ""),
            "model_version": str(getattr(row, "model_version", "") or ""),
            "feature_schema_version": str(getattr(row, "feature_schema_version", "") or ""),
            "schema_version": int(payload.get("schema_version") or 1),
            "trained_at": getattr(row, "trained_at", None),
            "metrics": dict(getattr(row, "metrics", {}) or payload.get("metrics") or {}),
        }
        await session.rollback()
        return snapshot


async def evaluate_candidate_forward_evidence(
    candidate: dict[str, Any] | None = None,
) -> dict[str, Any]:
    from db.session import get_session

    candidate = dict(candidate or (await load_active_candidate()) or {})
    artifact_hash = str(candidate.get("artifact_hash_sha256") or "").strip().lower()
    if not artifact_hash:
        return {
            "eligible": False,
            "status": "no_candidate",
            "reasons": ["active_candidate_missing"],
            "candidate": candidate,
        }

    trained_at = _parse_dt(candidate.get("trained_at")) or now_utc_naive()
    max_age_hours = max(1.0, _env_float("ML_CANDIDATE_FORWARD_MAX_AGE_HOURS", 48.0))
    cutoff = trained_at - timedelta(minutes=1)
    observation_cutoff = now_utc_naive()
    max_rows = max(100, min(20000, _env_int("ML_CANDIDATE_FORWARD_MAX_ROWS", 5000)))

    async with get_session(
        priority=_candidate_db_priority(),
        label="ml_candidate_forward_evidence",
        timeout_seconds=_env_float("ML_TRAINING_DB_TIMEOUT_SECONDS", 30.0),
        drop_if_busy=False,
    ) as session:
        # Literal JSON keys so ix_ml_rejected_candidate_shadow (migration 0062) serves this;
        # the ORM form bound the keys as parameters and scanned the table (/ml_candidate
        # timed out in production, 9 Nov 2026).
        from sqlalchemy import text as _sql_text

        rows = [SimpleNamespace(**dict(row)) for row in (
            await session.execute(
                _sql_text(
                    # Same columns as the ml_rejected_signals view, read from decision_log
                    # with the exact expressions of ix_ml_rejected_candidate_shadow.
                    "SELECT id, CAST(meta->>'entry' AS DOUBLE PRECISION) AS entry, "
                    "CAST(meta->>'stop_loss' AS DOUBLE PRECISION) AS stop_loss, meta->>'direction' AS direction, "
                    "meta->>'take_profit' AS take_profit, COALESCE(meta->'features', '{}'::jsonb) AS features, "
                    "meta->>'actual_outcome' AS actual_outcome, "
                    "CAST(meta->>'outcome_tracked_at' AS TIMESTAMP) AS outcome_tracked_at, created_at "
                    "FROM decision_log "
                    "WHERE decision = 'rejected' AND meta->>'layer' = 'ml' "
                    "AND meta->'features'->>'rejection_type' = 'candidate_shadow' "
                    "AND meta->'features'->>'candidate_artifact_hash_sha256' = :artifact_hash "
                    "AND created_at >= :cutoff AND created_at <= :observation_cutoff "
                    # Newest observations first: a challenger that has been shadow-tested for
                    # days has more than ML_CANDIDATE_FORWARD_MAX_ROWS, and the old ascending
                    # read failed closed forever with candidate_observation_limit_exceeded
                    # (production 10 Nov 2026, challenger trained 28 Oct). Judge the newest window.
                    "ORDER BY created_at DESC LIMIT :limit"
                ),
                {"artifact_hash": artifact_hash, "cutoff": cutoff, "observation_cutoff": observation_cutoff,
                 "limit": max_rows + 1},
            )
        ).mappings().all()]
        daily: list[tuple[int, float]] | None = None
        try:
            daily = [(int(row["n"]), float(row["r"])) for row in (
                await session.execute(_sql_text(_DAILY_R_SQL),
                                      {"artifact_hash": artifact_hash, "cutoff": cutoff,
                                       "observation_cutoff": observation_cutoff})
            ).mappings().all()]
        except Exception as exc:  # no proof read means no promotion, not a failed challenger
            logger.warning("[ml_candidate_forward] daily proof read failed: %s", type(exc).__name__)
        await session.rollback()

    truncated = len(rows) > max_rows
    rows = list(reversed(rows[:max_rows]))  # oldest first for the forward-span and dedup logic below

    unique: dict[str, Any] = {}
    for row in rows:
        features = dict(getattr(row, "features", {}) or {})
        if str(features.get("rejection_type") or "").strip().lower() != "candidate_shadow":
            continue
        if str(features.get("candidate_artifact_hash_sha256") or "").strip().lower() != artifact_hash:
            continue
        key = str(features.get("candidate_observation_key") or "").strip()
        if not key:
            key = f"row:{getattr(row, 'id', 0)}"
        unique.setdefault(key, row)

    all_rows = list(unique.values())
    resolved_rows: list[tuple[Any, dict[str, Any], str]] = []
    asset_classes: set[str] = set()
    for row in all_rows:
        features = dict(getattr(row, "features", {}) or {})
        outcome = _outcome_class(getattr(row, "actual_outcome", None))
        asset_class_raw = features.get("asset_class_enc")
        tracked_at = getattr(row, "outcome_tracked_at", None)
        if outcome is not None and isinstance(tracked_at, datetime) and row.created_at <= tracked_at <= observation_cutoff:
            resolved_rows.append((row, features, outcome))
            if asset_class_raw is not None and str(asset_class_raw).strip() != "":
                asset_classes.add(str(asset_class_raw).strip())

    candidate_stats = _decision_stats(resolved_rows, "candidate_passed")
    champion_stats = _decision_stats(resolved_rows, "champion_passed")
    candidate_passed_all = sum(
        1 for row in all_rows if _boolish((getattr(row, "features", {}) or {}).get("candidate_passed"))
    )
    champion_passed_all = sum(
        1 for row in all_rows if _boolish((getattr(row, "features", {}) or {}).get("champion_passed"))
    )
    candidate_pass_rate = candidate_passed_all / len(all_rows) if all_rows else 0.0
    champion_pass_rate = champion_passed_all / len(all_rows) if all_rows else 0.0

    observation_times = [
        stamp for row in all_rows if isinstance(stamp := getattr(row, "created_at", None), datetime)
    ]
    if observation_times:
        first_at = min(observation_times)
        last_at = max(observation_times)
        forward_span_hours = max(
            0.0,
            (last_at - first_at).total_seconds() / 3600.0,
        )
    else:
        first_at = None
        last_at = None
        forward_span_hours = 0.0

    min_observations = max(10, _env_int("ML_CANDIDATE_FORWARD_MIN_OBSERVATIONS", 100))
    min_resolved = max(10, _env_int("ML_CANDIDATE_FORWARD_MIN_RESOLVED", 50))
    min_passed_resolved = max(5, _env_int("ML_CANDIDATE_FORWARD_MIN_PASSED_RESOLVED", 20))
    min_span_hours = max(0.0, _env_float("ML_CANDIDATE_FORWARD_MIN_SPAN_HOURS", 2.0))
    min_asset_classes = max(1, _env_int("ML_CANDIDATE_FORWARD_MIN_ASSET_CLASSES", 3))
    min_pass_rate = max(0.0, _env_float("ML_CANDIDATE_FORWARD_MIN_PASS_RATE", 0.01))
    max_pass_rate = min(1.0, _env_float("ML_CANDIDATE_FORWARD_MAX_PASS_RATE", 0.50))
    min_expected_r = _env_float("ML_CANDIDATE_FORWARD_MIN_EXPECTED_R", 0.05)
    min_profit_factor = max(0.0, _env_float("ML_CANDIDATE_FORWARD_MIN_PROFIT_FACTOR", 1.10))
    champion_min_compare = max(5, _env_int("ML_CANDIDATE_FORWARD_CHAMPION_COMPARE_MIN", 20))
    max_expected_r_regression = max(
        0.0,
        _env_float("ML_CANDIDATE_FORWARD_MAX_EXPECTED_R_REGRESSION", 0.10),
    )

    reasons: list[str] = []
    if len(all_rows) < min_observations:
        reasons.append("insufficient_observations")
    if len(resolved_rows) < min_resolved:
        reasons.append("insufficient_resolved_outcomes")
    if candidate_stats["resolved"] < min_passed_resolved:
        reasons.append("insufficient_candidate_passed_outcomes")
    if forward_span_hours < min_span_hours:
        reasons.append("insufficient_forward_span")
    if len(asset_classes) < min_asset_classes:
        reasons.append("insufficient_asset_class_coverage")
    if candidate_stats["invalid_geometry"]:
        reasons.append("candidate_geometry_invalid")
    if candidate_pass_rate < min_pass_rate:
        reasons.append("candidate_pass_rate_too_low")
    # 24 Nov 2026 (owner decision): passing more than ML_CANDIDATE_FORWARD_MAX_PASS_RATE of setups
    # is allowed only with proof that the passed setups make money: at least
    # ML_CANDIDATE_FORWARD_HIGH_PASS_MIN_RESOLVED resolved forward trades, the lower 95 % bound of
    # their R per trade above ML_CANDIDATE_FORWARD_HIGH_PASS_MIN_LOWER_R and profit factor at least
    # min_profit_factor. Every other check below still applies.
    high_pass_min_resolved = max(50, _env_int("ML_CANDIDATE_FORWARD_HIGH_PASS_MIN_RESOLVED", 500))
    high_pass_min_lower_r = _env_float("ML_CANDIDATE_FORWARD_HIGH_PASS_MIN_LOWER_R", 0.05)
    high_pass_proven = high_pass_rate_proven(candidate_stats, min_resolved=high_pass_min_resolved,
                                             min_lower_r=high_pass_min_lower_r, min_profit_factor=min_profit_factor)
    if candidate_pass_rate > max_pass_rate and not high_pass_proven:
        reasons.append("candidate_pass_rate_too_high")
    if candidate_stats["resolved"] >= min_passed_resolved:
        if float(candidate_stats["expected_r"]) < min_expected_r:
            reasons.append("candidate_expected_r_below_floor")
        if candidate_stats["profit_factor"] is None:
            reasons.append("candidate_profit_factor_undefined")
        elif float(candidate_stats["profit_factor"]) < min_profit_factor:
            reasons.append("candidate_profit_factor_below_floor")
    if champion_stats["resolved"] >= champion_min_compare:
        if float(candidate_stats["expected_r"]) < (float(champion_stats["expected_r"]) - max_expected_r_regression):
            reasons.append("candidate_expected_r_materially_below_champion")

    # 30 Dec 2026: two hours and 20 trades could pass every check above on one market move, and the
    # rows read here cover only the newest hours of a busy day. The proof covers every day.
    edge_proof, edge_reason = forward_edge_proof(daily)
    if edge_reason:
        reasons.append(edge_reason)

    age_hours = max(
        0.0,
        (now_utc_naive() - trained_at).total_seconds() / 3600.0,
    )
    eligible = not reasons
    status = "eligible" if eligible else "collecting"
    if (
        not eligible
        and age_hours >= max_age_hours
        and (
            len(all_rows) < min_observations
            or len(resolved_rows) < min_resolved
            or candidate_stats["resolved"] < min_passed_resolved
        )
    ):
        status = "expired"
    elif (
        not eligible
        and not set(reasons) <= _IMMATURE
        and len(all_rows) >= min_observations
        and len(resolved_rows) >= min_resolved
        and candidate_stats["resolved"] >= min_passed_resolved
    ):
        status = "failed"

    return {
        "eligible": eligible,
        "statistics_scope": "shadow_barrier_labels_gross_of_costs",
        "status": status,
        "reasons": reasons,
        "observations": len(all_rows),
        "observations_window_truncated": truncated,
        "resolved": len(resolved_rows),
        "candidate_pass_rate": candidate_pass_rate,
        "champion_pass_rate": champion_pass_rate,
        "candidate": {
            **{key: value for key, value in candidate.items() if key != "payload"},
            "decision_stats": candidate_stats,
        },
        "champion": {
            "decision_stats": champion_stats,
        },
        "asset_class_count": len(asset_classes),
        "asset_classes": sorted(asset_classes),
        "forward_span_hours": forward_span_hours,
        "forward_edge_proof": edge_proof,
        "candidate_age_hours": age_hours,
        "first_observation_at": first_at.isoformat() if first_at else None,
        "last_observation_at": last_at.isoformat() if last_at else None,
        "requirements": {
            "min_observations": min_observations,
            "min_resolved": min_resolved,
            "min_passed_resolved": min_passed_resolved,
            "min_span_hours": min_span_hours,
            "min_forward_days": MIN_FORWARD_DAYS,
            "min_asset_classes": min_asset_classes,
            "min_pass_rate": min_pass_rate,
            "max_pass_rate": max_pass_rate,
            "high_pass_min_resolved": high_pass_min_resolved,
            "high_pass_min_lower_r": high_pass_min_lower_r,
            "high_pass_proven": high_pass_proven,
            "min_expected_r": min_expected_r,
            "min_profit_factor": min_profit_factor,
            "champion_compare_min": champion_min_compare,
            "max_expected_r_regression": max_expected_r_regression,
            "max_age_hours": max_age_hours,
        },
    }


async def candidate_replacement_lease() -> dict[str, Any]:
    """Decide whether production retraining may replace the active challenger.

    A candidate created by the forward-proof workflow owns a bounded lease while
    it is collecting evidence or awaiting an explicit promotion decision. This
    prevents scheduled/drift retraining from continually resetting the
    candidate identity and its live-forward evidence window.
    """
    if not _env_bool("ML_PRODUCTION_CANDIDATE_FIRST", True):
        return {
            "blocked": False,
            "reason": "candidate_first_disabled",
        }
    if _env_bool("ML_ALLOW_ACTIVE_CANDIDATE_REPLACEMENT", False):
        return {
            "blocked": False,
            "reason": "explicit_replacement_override",
        }

    candidate = await load_active_candidate()
    if not candidate:
        return {
            "blocked": False,
            "reason": "active_candidate_missing",
        }

    payload = dict(candidate.get("payload") or {})
    training_meta = dict(payload.get("training_meta") or {})
    forward_gate = dict(training_meta.get("candidate_forward_gate") or {})
    if not _boolish(forward_gate.get("required")):
        return {
            "blocked": False,
            "reason": "legacy_candidate_without_forward_lease",
            "candidate_artifact_hash_sha256": str(candidate.get("artifact_hash_sha256") or ""),
        }

    parent_hash = (
        str(payload.get("parent_model_hash_sha256") or training_meta.get("parent_model_hash_sha256") or "")
        .strip()
        .lower()
    )
    primary = await load_active_primary()
    primary_hash = str((primary or {}).get("artifact_hash_sha256") or "").strip().lower()
    if primary_hash and parent_hash != primary_hash:
        return {
            "blocked": False,
            "reason": "candidate_parent_no_longer_current",
            "candidate_artifact_hash_sha256": str(candidate.get("artifact_hash_sha256") or ""),
            "candidate_parent_hash_sha256": parent_hash,
            "current_primary_hash_sha256": primary_hash,
        }

    evidence = await evaluate_candidate_forward_evidence(candidate)
    status = str(evidence.get("status") or "collecting").strip().lower()
    blocked = status in {"collecting", "eligible"}
    return {
        "blocked": blocked,
        "reason": ("active_candidate_forward_lease" if blocked else f"candidate_forward_status_{status or 'unknown'}"),
        "candidate_artifact_hash_sha256": str(candidate.get("artifact_hash_sha256") or ""),
        "candidate_status": status,
        "candidate_age_hours": evidence.get("candidate_age_hours"),
        "observations": evidence.get("observations"),
        "resolved": evidence.get("resolved"),
        "reasons": list(evidence.get("reasons") or []),
    }


async def promote_candidate_from_forward_proof(
    *,
    authorization_id: str | None = None,
) -> dict[str, Any]:
    """Promote only an eligible forward-tested candidate.

    Automatic promotion is disabled by default. A caller can provide an
    explicit authorization ID (for example from an owner approval workflow).
    Feature-schema changes additionally retain the dedicated schema migration
    authorization and certification gate.
    """
    candidate = await load_active_candidate()
    if not candidate:
        return {"ok": False, "reason": "active_candidate_missing"}

    primary = await load_active_primary()
    candidate_hash = str(candidate.get("artifact_hash_sha256") or "").strip()
    primary_hash = str((primary or {}).get("artifact_hash_sha256") or "").strip()
    if candidate_hash and candidate_hash == primary_hash:
        return {
            "ok": True,
            "reason": "candidate_already_primary",
            "artifact_hash_sha256": candidate_hash,
        }

    payload = dict(candidate.get("payload") or {})
    training_meta = dict(payload.get("training_meta") or {})
    candidate_metrics = dict(candidate.get("metrics") or payload.get("metrics") or training_meta.get("metrics") or {})
    offline_quality = dict(training_meta.get("offline_quality_gate") or {})
    if offline_quality.get("passed") is not True:
        return {
            "ok": False,
            "reason": "offline_quality_evidence_missing_or_failed",
            "offline_quality_gate": offline_quality,
        }

    forward_gate = dict(training_meta.get("candidate_forward_gate") or {})
    if forward_gate.get("required") is not True:
        return {
            "ok": False,
            "reason": "candidate_not_admitted_to_forward_proof",
            "candidate_forward_gate": forward_gate,
        }

    champion_comparison = dict(training_meta.get("champion_comparison") or {})
    comparison_reason = "noninferior" if primary else "no_existing_champion"
    if (champion_comparison.get("enabled") is not True
            or champion_comparison.get("reason") != comparison_reason):
        return {
            "ok": False,
            "reason": "candidate_offline_noninferiority_failed",
            "champion_comparison": champion_comparison,
        }

    calibration = dict(candidate_metrics.get("calibration") or {})
    if _env_bool("ML_PROMOTION_REQUIRES_VALID_CALIBRATION", True) and calibration.get("validated") is not True:
        return {
            "ok": False,
            "reason": "candidate_calibration_unvalidated",
            "calibration": calibration,
        }

    lineage = dict(training_meta.get("lineage") or {})
    if lineage.get("eligible") is not True:
        return {
            "ok": False,
            "reason": "candidate_lineage_invalid",
            "lineage": lineage,
        }

    parent_hash = (
        str(payload.get("parent_model_hash_sha256") or training_meta.get("parent_model_hash_sha256") or "")
        .strip()
        .lower()
    )
    if primary_hash and parent_hash != primary_hash.lower():
        return {
            "ok": False,
            "reason": "candidate_parent_champion_changed",
            "candidate_parent_hash_sha256": parent_hash,
            "current_primary_hash_sha256": primary_hash.lower(),
        }

    evidence = await evaluate_candidate_forward_evidence(candidate)
    if evidence.get("eligible") is not True:
        return {
            "ok": False,
            "reason": "forward_proof_not_eligible",
            "evidence": evidence,
        }

    explicit_authorization = str(authorization_id or "").strip()
    auto_enabled = _env_bool(
        "ML_CANDIDATE_FORWARD_AUTO_PROMOTION_ENABLED",
        False,
    )
    if not auto_enabled and not explicit_authorization:
        return {
            "ok": False,
            "reason": "promotion_authorization_required",
            "evidence": evidence,
        }

    candidate_schema = int(candidate.get("schema_version") or 1)
    primary_schema = int((primary or {}).get("schema_version") or 1)
    if primary and candidate_schema != primary_schema:
        # Same defaults as ml/train_model (owner authorization, 11 Nov 2026). This copy
        # defaulted to off with no certification, so even the owner's CONFIRM was refused
        # for a newer-schema candidate (15 Nov 2026). An explicit 0 / empty value revokes it.
        schema_allowed = _env_bool(
            "ML_ALLOW_SCHEMA_VERSION_PROMOTION",
            True,
        )
        schema_certification = str(os.getenv("ML_SCHEMA_PROMOTION_CERTIFICATION_ID",
                                              "owner-authorized-20261111")).strip()
        if not (schema_allowed and schema_certification):
            return {
                "ok": False,
                "reason": "schema_migration_requires_authorization",
                "candidate_schema_version": candidate_schema,
                "primary_schema_version": primary_schema,
                "schema_authorized": schema_allowed,
                "schema_certification_present": bool(schema_certification),
                "evidence": evidence,
            }

    from ml.artifact_store import (
        promote_active_candidate_artifact,
        restore_active_model_artifact_from_database_sync,
    )

    promoted = await promote_active_candidate_artifact(
        expected_artifact_hash_sha256=candidate_hash,
        expected_candidate_id=candidate.get("id"),
        expected_primary_hash_sha256=primary_hash,
        expected_primary_id=primary.get("id") if primary else None,
        expected_candidate_review_hash=candidate.get("registry_review_hash"),
        expected_primary_review_hash=primary.get("registry_review_hash") if primary else "",
    )
    if not promoted.get("ok"):
        return {
            "ok": False,
            "reason": "durable_promotion_failed",
            "promotion": promoted,
            "evidence": evidence,
        }

    # Refresh the local primary artifact in the promoting role. Other serving
    # roles consume the durable primary through their bounded hot-sync path.
    try:
        from pathlib import Path
        import asyncio
        from engine import ml as engine_ml

        primary_path = Path(os.getenv("ML_MODEL_PATH") or (Path(__file__).parent / "model.json"))
        restored = await asyncio.to_thread(
            restore_active_model_artifact_from_database_sync,
            primary_path,
            model_name="primary",
            connect_timeout_seconds=int(
                os.getenv(
                    "ML_DURABLE_ARTIFACT_DB_CONNECT_TIMEOUT_SECONDS",
                    "5",
                )
                or 5
            ),
        )
        reload_status = (
            await asyncio.to_thread(
                engine_ml.reload_model,
                sync_durable=False,
            )
            if restored
            else {"loaded": False, "error": "primary_restore_failed"}
        )
    except Exception as exc:
        reload_status = {
            "loaded": False,
            "error": type(exc).__name__,
        }

    return {
        "ok": True,
        "reason": "candidate_promoted",
        "authorization_id": (explicit_authorization or "automatic_forward_proof"),
        "promotion": promoted,
        "reload": reload_status,
        "evidence": evidence,
    }
