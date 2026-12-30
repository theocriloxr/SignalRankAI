#!/usr/bin/env python
"""
Train XGBoost model from existing signal history.
Loads signals + outcomes from Postgres, builds feature matrix, trains model.
"""

from utils.timeutils import now_utc_naive

import os
import asyncio
import hashlib
import sys
import json
import logging
import math
import tempfile
from bisect import bisect_right
from pathlib import Path
from datetime import datetime, timedelta
from typing import Any

import numpy as np
import pandas as pd
import xgboost as xgb
from sklearn.isotonic import IsotonicRegression
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import roc_auc_score, accuracy_score, confusion_matrix, classification_report

from ml.schema_version import CURRENT_SCHEMA_VERSION

# Add parent dir to path
sys.path.insert(0, str(Path(__file__).parent.parent))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _training_db_priority() -> str:
    explicit = str(os.getenv("ML_TRAINING_DB_PRIORITY") or "").strip().lower()
    if explicit in {"interactive", "critical", "background", "analytics"}:
        return explicit
    role = str(os.getenv("DB_ROLE") or os.getenv("RUN_MODE") or "").strip().lower()
    # Dedicated analytics workers should not contend in the generic background
    # lane. They own the analytics lane and may wait boundedly for it.
    if role == "analytics" or role.startswith("analytics-"):
        return "analytics"
    return "background"


def _training_db_timeout() -> float:
    try:
        return max(5.0, float(os.getenv("ML_TRAINING_DB_TIMEOUT_SECONDS", "30") or 30))
    except Exception:
        return 30.0


def _training_query_timeout() -> float:
    try:
        return max(5.0, float(os.getenv("ML_TRAIN_QUERY_TIMEOUT_SECONDS", "20") or 20))
    except Exception:
        return 20.0


def _training_dataset_timeout() -> float:
    try:
        return max(30.0, float(os.getenv("ML_TRAIN_DATASET_TIMEOUT_SECONDS", "120") or 120))
    except Exception:
        return 120.0


def _normalize_shadow_outcome(value: object) -> str | None:
    """Map shadow-tracker barrier vocabulary into the trainer's binary label."""
    outcome = str(value or "").lower().strip()
    if outcome in {"win", "tp", "tp1", "tp2", "tp3", "partial_tp"}:
        return "win"
    if outcome in {"loss", "sl", "stop", "stop_loss"}:
        return "loss"
    return None


def _training_session_kwargs(label: str) -> dict:
    return {
        "priority": _training_db_priority(),
        "label": label,
        "timeout_seconds": _training_db_timeout(),
        # ML snapshots are durable maintenance work. They may wait for the
        # non-reserved pool portion but can never consume foreground-reserved
        # sessions used by Telegram commands and delivery writes.
        "drop_if_busy": False,
    }


def _is_production_runtime() -> bool:
    """Return True where synthetic ML artefacts are unsafe."""
    app_env = (
        str(
            os.getenv("APP_ENV")
            or os.getenv("ENVIRONMENT")
            or os.getenv("RAILWAY_ENVIRONMENT_NAME")
            or os.getenv("RAILWAY_ENVIRONMENT")
            or ""
        )
        .strip()
        .lower()
    )
    if app_env in {"production", "prod", "staging", "stage"}:
        return True
    return any(
        bool((os.getenv(name) or "").strip())
        for name in (
            "RAILWAY_SERVICE_ID",
            "RAILWAY_DEPLOYMENT_ID",
            "RAILWAY_PROJECT_ID",
            "RAILWAY_SERVICE_NAME",
        )
    )


def _qualification_number(value: Any, *, minimum: float | None = None,
                          maximum: float | None = None) -> float:
    if isinstance(value, bool):
        raise ValueError("boolean_is_not_qualification_metric")
    number = float(value)
    if (not math.isfinite(number) or (minimum is not None and number < minimum)
            or (maximum is not None and number > maximum)):
        raise ValueError("invalid_qualification_metric")
    return number


def _promotion_quality_gate(
    metrics: dict,
    *,
    deployed_runtime: bool | None = None,
) -> tuple[bool, float, float]:
    """Return whether a fitted candidate clears minimum predictive quality.

    Deployed staging/production services use conservative defaults. Explicit
    environment overrides remain possible for controlled experiments, while
    the public/live calibration gate is evaluated separately.
    """
    if deployed_runtime is None:
        deployed_runtime = _is_production_runtime()
    default_min_auc = "0.60" if deployed_runtime else "0.52"
    default_min_accuracy = "0.55" if deployed_runtime else "0.50"
    min_auc, min_accuracy = float(default_min_auc), float(default_min_accuracy)
    try:
        min_auc = _qualification_number(os.getenv("ML_MIN_PROMOTION_AUC", default_min_auc) or default_min_auc, minimum=0, maximum=1)
        min_accuracy = _qualification_number(os.getenv("ML_MIN_PROMOTION_ACCURACY", default_min_accuracy) or default_min_accuracy, minimum=0, maximum=1)
        accuracy = _qualification_number(metrics.get("accuracy", 0.0), minimum=0, maximum=1)
        auc = _qualification_number(metrics.get("auc", 0.0), minimum=0, maximum=1)
        balanced_acc = _qualification_number(metrics.get("balanced_accuracy", accuracy), minimum=0, maximum=1)
        positive_recall = _qualification_number(metrics.get("positive_recall", 0.0), minimum=0, maximum=1)
        pr_auc = _qualification_number(metrics.get("pr_auc", auc), minimum=0, maximum=1)
        positive_rate = _qualification_number(metrics.get("positive_rate", 0.0), minimum=0, maximum=1)
        expected_r = _qualification_number(metrics.get("expected_r", 0.0))
        min_pr_auc = _qualification_number(os.getenv("ML_MIN_PR_AUC", "0.35") or 0.35, minimum=0, maximum=1)
        min_pr_auc_floor = _qualification_number(os.getenv("ML_MIN_PR_AUC_FLOOR", "0.25") or 0.25, minimum=0, maximum=1)
        min_pr_auc_lift = _qualification_number(os.getenv("ML_MIN_PR_AUC_LIFT", "2.0") or 2.0, minimum=0)
        min_balanced_acc = _qualification_number(os.getenv("ML_MIN_BALANCED_ACCURACY", "0.55") or 0.55, minimum=0, maximum=1)
        min_positive_recall = _qualification_number(os.getenv("ML_MIN_POSITIVE_RECALL", "0.20") or 0.20, minimum=0, maximum=1)
        min_expected_r = _qualification_number(os.getenv("ML_MIN_EXPECTED_R", "0.05") or 0.05)
    except (TypeError, ValueError, OverflowError):
        return False, min_accuracy, min_auc
    # Imbalance-aware promotion gate (staging-certification requirement): raw
    # accuracy is never trading accuracy.  A majority-class model (e.g. the
    # staging candidate [[56,0],[13,2]]) must fail on the gates below.
    pr_auc_lift = (pr_auc / positive_rate) if positive_rate > 0 else 0.0
    # PR-AUC is prevalence-sensitive. Keep the existing strong absolute gate,
    # but also recognize a candidate that clears a conservative absolute floor
    # while materially outperforming the random/prevalence baseline. This is
    # stricter than accepting raw accuracy on an imbalanced dataset.
    pr_auc_ok = bool(
        pr_auc >= min_pr_auc or (positive_rate > 0 and pr_auc >= min_pr_auc_floor and pr_auc_lift >= min_pr_auc_lift)
    )

    # Do not require raw accuracy to beat the majority-class baseline. On an
    # imbalanced outcome set that condition rewards predicting the dominant
    # class and can reject a genuinely useful minority-class model. The
    # imbalance-aware gates below plus expected-R are the actual protection
    # against majority collapse.
    # Overfitting gate (10 Nov 2026): a candidate that fits its training window far
    # better than the untouched validation window has memorised noise.
    try:
        max_gap = float(os.getenv("ML_MAX_OVERFIT_GAP", "0.15") or 0.15)
    except ValueError:
        max_gap = 0.15
    gap = metrics.get("overfit_gap")
    overfit_ok = gap is None or float(gap) <= max_gap
    # Leakage and label-noise audit (ml/data_audit.py, 11 Nov 2026).
    from ml.data_audit import blocks_promotion

    data_blocks = blocks_promotion(metrics.get("data_audit"))
    if data_blocks:
        logger.warning("[ml_quality_data] promotion blocked by data audit: %s", data_blocks)
    # Walk-forward stability (11 Nov 2026): the folds on average, not one window.
    wf = metrics.get("walk_forward") or {}
    wf_ok = True
    if len(wf.get("folds") or []) >= 2:
        wf_ok = (float(wf.get("mean_auc") or 0) >= float(os.getenv("ML_WF_MIN_MEAN_AUC", "0.55") or 0.55)
                 and float(wf.get("mean_expected_r") or 0) >= float(os.getenv("ML_WF_MIN_MEAN_EXPECTED_R", "0.0") or 0.0))
        if not wf_ok:
            logger.warning("[ml_quality_walk_forward] rejected mean_auc=%s mean_expected_r=%s",
                           wf.get("mean_auc"), wf.get("mean_expected_r"))
    from ml.edge_model import edge_gate, is_edge_model

    if is_edge_model(metrics):
        # Edge model (15 Nov 2026): judged on realised R across purged walk-forward folds,
        # plus the leakage/label-noise audit and the overfitting gap; not on accuracy.
        edge_ok, edge_reason = edge_gate(metrics)
        if not edge_ok:
            logger.warning("[ml_quality_edge] rejected %s", edge_reason)
        return (not data_blocks and overfit_ok and edge_ok), min_accuracy, min_auc
    ok = (
        not data_blocks
        and wf_ok
        and overfit_ok
        and accuracy >= min_accuracy
        and auc >= min_auc
        and balanced_acc >= min_balanced_acc
        and positive_recall >= min_positive_recall
        and pr_auc_ok
        and expected_r >= min_expected_r
    )
    return ok, min_accuracy, min_auc


def _champion_comparison_gate(
    candidate_metrics: dict,
    primary_path: str | Path,
    *,
    deployed_runtime: bool | None = None,
    champion_metrics: dict[str, Any] | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Require a new candidate to be non-inferior to the active champion.

    Absolute promotion gates answer "is this model usable?". This comparison
    separately answers "is it safe to replace what is already serving?".
    Missing champion evidence never blocks a first model, but a material
    regression in any comparable core metric keeps the new model as challenger.
    """
    if deployed_runtime is None:
        deployed_runtime = _is_production_runtime()
    if not _env_bool("ML_CHAMPION_COMPARISON_ENABLED", deployed_runtime):
        return True, {"enabled": False, "reason": "disabled"}
    source = "durable_registry" if champion_metrics else "local_primary"
    champion_metrics = dict(champion_metrics or {})
    if not champion_metrics:
        path = Path(primary_path)
        if not path.exists():
            return True, {"enabled": True, "reason": "no_existing_champion", "source": source}
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            champion_metrics = dict(payload.get("metrics") or (payload.get("training_meta") or {}).get("metrics") or {})
        except Exception as exc:
            return False, {
                "enabled": True,
                "reason": "champion_metrics_unreadable",
                "source": source,
                "error": type(exc).__name__,
            }

    try:
        tolerances = {
            "auc": _qualification_number(os.getenv("ML_CHAMPION_MAX_AUC_REGRESSION", "0.01") or 0.01, minimum=0, maximum=1),
            "pr_auc": _qualification_number(os.getenv("ML_CHAMPION_MAX_PR_AUC_REGRESSION", "0.02") or 0.02, minimum=0, maximum=1),
            "balanced_accuracy": _qualification_number(os.getenv("ML_CHAMPION_MAX_BALANCED_ACCURACY_REGRESSION", "0.02") or 0.02, minimum=0, maximum=1),
            "expected_r": _qualification_number(os.getenv("ML_CHAMPION_MAX_EXPECTED_R_REGRESSION", "0.15") or 0.15, minimum=0),
        }
    except (TypeError, ValueError, OverflowError):
        return False, {"enabled": True, "reason": "invalid_champion_comparison_configuration", "source": source}
    regressions: dict[str, dict[str, float]] = {}
    compared: dict[str, dict[str, float]] = {}
    skipped_basis: dict[str, str] | None = None
    if str(candidate_metrics.get("decision_rule") or "") != str(champion_metrics.get("decision_rule") or ""):
        # Different decision rules (edge vs probability threshold) are not comparable metric by
        # metric; the forward proof compares them on the same live setups instead (15 Nov 2026).
        return True, {"enabled": True, "reason": "decision_rule_differs", "source": source,
                      "candidate_rule": candidate_metrics.get("decision_rule"),
                      "champion_rule": champion_metrics.get("decision_rule")}
    for key, tolerance in tolerances.items():
        if candidate_metrics.get(key) is None or champion_metrics.get(key) is None:
            continue
        if key == "expected_r":
            # A champion scored on the legacy fixed +2R payoff is not comparable
            # with a candidate scored on each signal's TP1 geometry (10 Nov 2026).
            candidate_basis = str(candidate_metrics.get("expected_r_basis") or EXPECTED_R_BASIS_FIXED)
            champion_basis = str(champion_metrics.get("expected_r_basis") or EXPECTED_R_BASIS_FIXED)
            if candidate_basis != champion_basis:
                skipped_basis = {"candidate": candidate_basis, "champion": champion_basis}
                continue
        try:
            candidate = _qualification_number(candidate_metrics[key], minimum=0 if key != "expected_r" else None,
                                              maximum=1 if key != "expected_r" else None)
            champion = _qualification_number(champion_metrics[key], minimum=0 if key != "expected_r" else None,
                                             maximum=1 if key != "expected_r" else None)
        except (TypeError, ValueError, OverflowError):
            return False, {"enabled": True, "reason": "invalid_champion_comparison_metric", "source": source, "metric": key}
        if key == "pr_auc":
            # PR-AUC scales with each validation window's own win rate (11 Nov 2026:
            # 0.57 at a 19 % win rate was rejected against 0.84 measured on another
            # window), so compare lift over the base rate; without both base rates the
            # values are not comparable. AUC, balanced accuracy and calibration, which
            # do not depend on the base rate, are still compared.
            try:
                cand_rate = float(candidate_metrics.get("positive_rate") or 0.0)
                champ_rate = float(champion_metrics.get("positive_rate") or 0.0)
            except (TypeError, ValueError):
                cand_rate = champ_rate = 0.0
            if not (math.isfinite(cand_rate) and math.isfinite(champ_rate)) or cand_rate <= 0 or champ_rate <= 0:
                logger.info("[ml_champion_compare] pr_auc not compared: base rate missing")
                continue
            cand_lift = candidate / cand_rate
            champ_lift = champion / champ_rate
            lift_tolerance = float(os.getenv("ML_CHAMPION_MAX_PR_AUC_LIFT_REGRESSION", "0.10") or 0.10)
            compared["pr_auc_lift"] = {"candidate": round(cand_lift, 4), "champion": round(champ_lift, 4),
                                       "tolerance": lift_tolerance}
            if cand_lift < champ_lift * (1.0 - lift_tolerance):
                regressions["pr_auc_lift"] = compared["pr_auc_lift"]
            continue
        compared[key] = {"candidate": candidate, "champion": champion, "tolerance": tolerance}
        if candidate < champion - tolerance:
            regressions[key] = compared[key]

    candidate_cal = dict(candidate_metrics.get("calibration") or {})
    champion_cal = dict(champion_metrics.get("calibration") or {})
    for key, env_name, default in (
        ("calibrated_ece", "ML_CHAMPION_MAX_ECE_REGRESSION", 0.02),
        ("calibrated_brier", "ML_CHAMPION_MAX_BRIER_REGRESSION", 0.02),
    ):
        try:
            tolerance = _qualification_number(os.getenv(env_name, str(default)) or default, minimum=0, maximum=1)
        except (TypeError, ValueError, OverflowError):
            return False, {"enabled": True, "reason": "invalid_champion_comparison_configuration", "source": source}
        if candidate_cal.get(key) is None or champion_cal.get(key) is None:
            continue
        try:
            candidate = _qualification_number(candidate_cal[key], minimum=0, maximum=1)
            champion = _qualification_number(champion_cal[key], minimum=0, maximum=1)
        except (TypeError, ValueError, OverflowError):
            return False, {"enabled": True, "reason": "invalid_champion_comparison_metric", "source": source, "metric": key}
        compared[key] = {"candidate": candidate, "champion": champion, "tolerance": tolerance}
        if candidate > champion + tolerance:
            regressions[key] = compared[key]

    try:
        minimum_value = _qualification_number(os.getenv("ML_CHAMPION_MIN_COMPARABLE_METRICS", "2") or 2, minimum=1, maximum=6)
        if not minimum_value.is_integer():
            raise ValueError("noninteger_comparison_count")
        minimum_comparable = int(minimum_value)
    except (TypeError, ValueError, OverflowError):
        return False, {"enabled": True, "reason": "invalid_champion_comparison_configuration", "source": source}
    if len(compared) < minimum_comparable:
        return False, {
            "enabled": True,
            "reason": "insufficient_comparable_champion_metrics",
            "source": source,
            "compared": compared,
            "required": minimum_comparable,
        }
    result = {
        "enabled": True,
        "reason": "noninferior" if not regressions else "material_regression",
        "source": source,
        "compared": compared,
        "regressions": regressions,
    }
    if skipped_basis is not None:
        result["expected_r_not_compared"] = {"reason": "expected_r_basis_mismatch", **skipped_basis}
    return not regressions, result


def _schema_promotion_gate(
    candidate_schema_version: int,
    primary_path: str | Path,
    *,
    deployed_runtime: bool | None = None,
    champion_schema_version: int | None = None,
) -> tuple[bool, dict[str, Any]]:
    """Fail closed on production feature-schema migrations until explicitly certified."""
    if deployed_runtime is None:
        deployed_runtime = _is_production_runtime()

    champion_schema = champion_schema_version
    source = "durable_registry" if champion_schema is not None else "local_primary"
    if champion_schema is None:
        path = Path(primary_path)
        if not path.exists():
            return True, {
                "enabled": bool(deployed_runtime),
                "reason": "no_existing_champion",
                "candidate_schema_version": int(candidate_schema_version),
                "champion_schema_version": None,
                "source": source,
            }
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            champion_schema = int(payload.get("schema_version") or 1)
        except Exception as exc:
            if not deployed_runtime:
                return True, {
                    "enabled": False,
                    "reason": "champion_schema_unreadable_nonproduction",
                    "candidate_schema_version": int(candidate_schema_version),
                    "champion_schema_version": None,
                    "source": source,
                    "error": type(exc).__name__,
                }
            return False, {
                "enabled": True,
                "reason": "champion_schema_unreadable",
                "candidate_schema_version": int(candidate_schema_version),
                "champion_schema_version": None,
                "source": source,
                "error": type(exc).__name__,
            }

    candidate_schema = int(candidate_schema_version)
    champion_schema = int(champion_schema)
    if candidate_schema == champion_schema:
        return True, {
            "enabled": bool(deployed_runtime),
            "reason": "same_schema",
            "candidate_schema_version": candidate_schema,
            "champion_schema_version": champion_schema,
            "source": source,
        }

    requires_authorization = _env_bool(
        "ML_SCHEMA_PROMOTION_REQUIRES_AUTHORIZATION",
        bool(deployed_runtime),
    )
    if not requires_authorization:
        return True, {
            "enabled": False,
            "reason": "authorization_not_required",
            "candidate_schema_version": candidate_schema,
            "champion_schema_version": champion_schema,
            "source": source,
        }

    # Owner authorization (11 Nov 2026): a candidate on the newer feature schema (v4/v5) may
    # replace the v3 champion. It still has to clear the quality gate, the champion
    # comparison, the forward proof and the owner's /ml_candidate_promote CONFIRM.
    authorized = _env_bool("ML_ALLOW_SCHEMA_VERSION_PROMOTION", True)
    certification_id = str(os.getenv("ML_SCHEMA_PROMOTION_CERTIFICATION_ID", "owner-authorized-20261111")).strip()
    if authorized and certification_id:
        return True, {
            "enabled": True,
            "reason": "schema_migration_certified",
            "candidate_schema_version": candidate_schema,
            "champion_schema_version": champion_schema,
            "source": source,
            "certification_id": certification_id,
        }

    return False, {
        "enabled": True,
        "reason": "schema_migration_requires_authorization",
        "candidate_schema_version": candidate_schema,
        "champion_schema_version": champion_schema,
        "source": source,
        "authorization_enabled": authorized,
        "certification_present": bool(certification_id),
    }


async def _load_durable_champion_metrics() -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Load the serving champion evidence from the durable model registry.

    Analytics containers may start from a repository-bundled model file that is
    older than the database champion. Promotion comparisons must therefore use
    the durable active artifact whenever it is available.
    """
    try:
        from sqlalchemy import text
        from db.session import get_session

        async with get_session(**_training_session_kwargs("ml_champion_compare")) as session:
            result = await asyncio.wait_for(
                session.execute(
                    text(
                        """
                        SELECT artifact_hash_sha256, trained_at, metrics, payload
                        FROM ml_model_artifacts
                        WHERE model_name='primary' AND is_active IS TRUE
                        ORDER BY created_at DESC
                        LIMIT 1
                        """
                    )
                ),
                timeout=_training_query_timeout(),
            )
            row = result.mappings().first()
            await session.rollback()
        if not row:
            return None, {"source": "durable_registry", "reason": "no_active_primary"}
        payload = dict(row.get("payload") or {})
        metrics = dict(
            row.get("metrics") or payload.get("metrics") or (payload.get("training_meta") or {}).get("metrics") or {}
        )
        return metrics or None, {
            "source": "durable_registry",
            "artifact_hash_sha256": str(row.get("artifact_hash_sha256") or ""),
            "trained_at": str(row.get("trained_at") or payload.get("trained_at") or ""),
            "metric_count": len(metrics),
            "schema_version": int(payload.get("schema_version") or 1),
            "feature_schema_hash_sha256": str(payload.get("feature_schema_hash_sha256") or ""),
        }
    except Exception as exc:
        logger.warning("[ml_champion_compare] durable lookup unavailable error=%s", type(exc).__name__)
        return None, {
            "source": "durable_registry",
            "reason": "lookup_failed",
            "error": type(exc).__name__,
        }


def _offline_bootstrap_allowed() -> bool:
    """Synthetic rows are opt-in and can never replace a Railway model."""
    explicit = os.getenv("ML_OFFLINE_BOOTSTRAP_ENABLED")
    if explicit is not None:
        requested = _env_bool("ML_OFFLINE_BOOTSTRAP_ENABLED", False)
    else:
        app_env = str(os.getenv("APP_ENV") or os.getenv("ENVIRONMENT") or "").strip().lower()
        requested = app_env in {"local", "development", "dev", "test", "testing"}
    return bool(requested and not _is_production_runtime())


def _candle_availability_times(open_times_ms, close_times_ms, bar_seconds: int) -> list[int]:
    """Millisecond time at which each stored bar became fully known (its close).

    Uses the stored close_time_ms when it is sane, otherwise open + one bar. The
    result is made non-decreasing so it can be bisected. Setting
    ML_TRAINING_CLOSED_CANDLES_ONLY=false restores the legacy open-time cutoff.
    """
    opens = [int(value or 0) for value in open_times_ms]
    if not _env_bool("ML_TRAINING_CLOSED_CANDLES_ONLY", True):
        return opens
    bar_ms = max(1, int(bar_seconds or 3600)) * 1000
    available: list[int] = []
    running = 0
    for index, opened in enumerate(opens):
        raw_close = close_times_ms[index] if index < len(close_times_ms) else None
        try:
            closed = int(raw_close) if raw_close is not None else 0
        except (TypeError, ValueError):
            closed = 0
        if closed <= opened or closed > opened + 2 * bar_ms:
            closed = opened + bar_ms - 1
        running = max(running, closed)
        available.append(running)
    return available


def _point_in_time_slice(available_ms, cutoff_ms: int, limit: int) -> tuple[int, int]:
    """[start, stop) of the newest ``limit`` bars fully closed at ``cutoff_ms``."""
    stop = bisect_right(available_ms, int(cutoff_ms))
    return max(0, stop - max(1, int(limit))), stop


def _safe_float(val):
    """Coerce numbers that may be stored as strings or single-item lists."""
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    if isinstance(val, (list, tuple)):
        return _safe_float(val[0]) if val else 0.0
    try:
        s = str(val).strip()
        if not s:
            return 0.0
        return float(s)
    except Exception:
        try:
            import json

            parsed = json.loads(str(val))
            if isinstance(parsed, (list, tuple)):
                return _safe_float(parsed[0]) if parsed else 0.0
            if isinstance(parsed, (int, float)):
                return float(parsed)
        except Exception:
            pass
    return 0.0


def _generate_offline_bootstrap_data(num_samples: int = 1200) -> pd.DataFrame:
    """Generate synthetic-but-structured training rows when DB is unavailable.

    The generator is deterministic by default and encodes realistic relationships
    between score, RR, trend alignment, macro pressure, and outcome likelihood.
    """
    seed = int(os.getenv("ML_OFFLINE_BOOTSTRAP_SEED", "42") or 42)
    rng = np.random.default_rng(seed)
    now = now_utc_naive()

    assets = ["BTCUSDT", "ETHUSDT", "EURUSD", "GBPUSD", "XAUUSD", "AAPL", "SPY", "US30"]
    timeframes = ["15m", "1h", "4h", "1d"]
    strategies = ["ATR Breakout", "EMA Trend", "Structure Bull", "RSI Momentum", "fibonacci_confluence"]
    regimes = ["TRENDING", "RANGING", "VOLATILE"]

    rows = []
    for i in range(max(50, int(num_samples))):
        asset = str(rng.choice(assets))
        tf = str(rng.choice(timeframes, p=[0.25, 0.35, 0.25, 0.15]))
        strategy = str(rng.choice(strategies))
        regime = str(rng.choice(regimes, p=[0.42, 0.33, 0.25]))
        direction = "long" if float(rng.random()) > 0.47 else "short"

        asset_class_enc = (
            0.0
            if asset.endswith(("USDT", "USDC", "BUSD"))
            else 1.0
            if len(asset) == 6 and asset.isalpha()
            else 2.0
            if asset.startswith("XAU")
            else 3.0
        )

        score = float(np.clip(rng.normal(66.0, 11.0), 25.0, 95.0))
        rr_ratio = float(np.clip(rng.normal(1.75, 0.55), 0.6, 4.0))
        strength = float(np.clip(score + rng.normal(0.0, 8.0), 10.0, 100.0))

        price_velocity_3 = float(np.clip(rng.normal(0.0, 0.02), -0.08, 0.08))
        price_velocity_5 = float(np.clip(price_velocity_3 + rng.normal(0.0, 0.01), -0.08, 0.08))
        price_velocity_10 = float(np.clip(rng.normal(0.0, 0.02), -0.08, 0.08))
        price_acceleration = float(price_velocity_3 - price_velocity_10)
        atr_rel = float(np.clip(abs(rng.normal(0.01, 0.007)), 0.001, 0.06))
        atr_regime = float(np.clip(rng.normal(1.0, 0.35), 0.2, 3.5))
        relative_volume = float(np.clip(rng.normal(1.05, 0.45), 0.2, 5.0))
        mtf_4h_trend = float(rng.choice([-1.0, 0.0, 1.0], p=[0.27, 0.22, 0.51]))
        mtf_1d_trend = float(rng.choice([-1.0, 0.0, 1.0], p=[0.29, 0.24, 0.47]))

        funding_rate = float(np.clip(rng.normal(0.0, 0.003), -0.02, 0.02))
        open_interest_change = float(np.clip(rng.normal(0.0, 0.04), -0.2, 0.2))
        dxy_trend = float(np.clip(rng.normal(0.0, 0.02), -0.08, 0.08))
        vix_trend = float(np.clip(rng.normal(0.0, 0.03), -0.12, 0.12))
        us10y_trend = float(np.clip(rng.normal(0.0, 0.015), -0.06, 0.06))
        yield_spread = float(np.clip(rng.normal(0.015, 0.008), -0.02, 0.04))
        minutes_since_news = float(np.clip(rng.exponential(180.0), 0.0, 1440.0))
        minutes_until_news = float(np.clip(rng.exponential(210.0), 0.0, 1440.0))
        news_event_impact_score = float(
            np.clip(max(0.0, 1.0 - (min(minutes_since_news, minutes_until_news) / 90.0)), 0.0, 1.0)
        )
        spx_trend = float(np.clip(rng.normal(0.0, 0.018), -0.07, 0.07))
        btc_corr = float(np.clip(rng.normal(0.2 if asset_class_enc in (0.0, 3.0) else 0.05, 0.25), -0.85, 0.95))

        trend_alignment = 0.5 * mtf_4h_trend + 0.7 * mtf_1d_trend
        directional_bias = 0.35 if direction == "long" else -0.25
        macro_penalty = 0.8 * max(vix_trend, 0.0) + 0.9 * news_event_impact_score
        macro_support = 0.35 * spx_trend - 0.25 * dxy_trend + 0.2 * yield_spread
        z = (
            -0.9
            + 0.055 * (score - 60.0)
            + 0.85 * (rr_ratio - 1.0)
            + 0.012 * (strength - 50.0)
            + 0.6 * trend_alignment
            + 0.45 * price_acceleration
            + 0.25 * open_interest_change
            + 0.18 * relative_volume
            + directional_bias
            + macro_support
            - macro_penalty
            + float(rng.normal(0.0, 0.45))
        )
        p_win = 1.0 / (1.0 + math.exp(-z))
        target = 1 if float(rng.random()) < p_win else 0

        barrier_type = "upper" if target == 1 else "lower"
        false_breakout = int(float(rng.random()) < (0.22 if target == 0 else 0.07))
        partial_tp_progress = 0
        if target == 1:
            partial_tp_progress = int(rng.choice([1, 2, 3], p=[0.45, 0.35, 0.20]))
        elif float(rng.random()) < 0.17:
            partial_tp_progress = 1

        sample_weight = 1.0
        if target == 1 and rr_ratio >= 2.0:
            sample_weight *= 1.15
        if target == 0 and false_breakout:
            sample_weight *= 0.72

        entry = float(np.clip(rng.uniform(1.0, 50000.0), 1.0, 50000.0))
        risk_pct = float(np.clip(rng.normal(0.012, 0.006), 0.002, 0.04))
        if direction == "long":
            stop_loss = entry * (1.0 - risk_pct)
            take_profit = entry * (1.0 + risk_pct * rr_ratio)
        else:
            stop_loss = entry * (1.0 + risk_pct)
            take_profit = entry * (1.0 - risk_pct * rr_ratio)

        created_at = now - timedelta(hours=float(rng.uniform(1.0, 24.0 * 120.0)))
        row = {
            "signal_id": f"bootstrap_{i}",
            "asset": asset,
            "timeframe": tf,
            "direction": direction,
            "score": score,
            "entry": float(entry),
            "stop_loss": float(stop_loss),
            "take_profit": float(take_profit),
            "rr_ratio": rr_ratio,
            "strategy_name": strategy,
            "regime": regime,
            "strength": strength,
            "ml_probability": float(p_win),
            "price_velocity_3": price_velocity_3,
            "price_velocity_5": price_velocity_5,
            "price_velocity_10": price_velocity_10,
            "price_acceleration_3_10": price_acceleration,
            "atr_rel": atr_rel,
            "atr_regime": atr_regime,
            "relative_volume": relative_volume,
            "mtf_4h_trend": mtf_4h_trend,
            "mtf_1d_trend": mtf_1d_trend,
            "funding_rate": funding_rate,
            "open_interest_change": open_interest_change,
            "asset_class_enc": asset_class_enc,
            "dxy_trend": dxy_trend,
            "vix_trend": vix_trend,
            "us10y_trend": us10y_trend,
            "yield_spread": yield_spread,
            "minutes_since_high_impact_news": minutes_since_news,
            "minutes_until_high_impact_news": minutes_until_news,
            "news_event_impact_score": news_event_impact_score,
            "spx_trend": spx_trend,
            "btc_corr": btc_corr,
            "partial_tp_progress": int(partial_tp_progress),
            "false_breakout": int(false_breakout),
            "barrier_type": barrier_type,
            "sample_weight": float(sample_weight),
            "created_at": created_at,
            "target": int(target),
        }
        rows.append(row)

    out = pd.DataFrame(rows)
    logger.warning(
        "Using offline bootstrap data: rows=%s seed=%s class_dist=%s",
        len(out),
        seed,
        out["target"].value_counts().to_dict() if "target" in out.columns else {},
    )
    return out


async def load_training_data(lookback_days: int = 90):
    """Load signals + outcomes from Postgres."""
    try:
        from db.session import get_session

        from db.models import Signal, Outcome, SignalDelivery, MarketCandle, PaperPosition
        from sqlalchemy import select, desc, exists, func

        def _parse_tp(raw_tp):
            if raw_tp is None:
                return 0.0
            if isinstance(raw_tp, (int, float)):
                return float(raw_tp)
            if isinstance(raw_tp, (list, tuple)):
                vals = []
                for item in raw_tp:
                    try:
                        if isinstance(item, dict):
                            vals.append(float(item.get("price") or item.get("tp") or item.get("target")))
                        else:
                            vals.append(float(item))
                    except Exception:
                        continue
                return float(vals[0]) if vals else 0.0
            try:
                txt = str(raw_tp)
                parsed = json.loads(txt)
                return _parse_tp(parsed)
            except Exception:
                try:
                    return float(raw_tp)
                except Exception:
                    return 0.0

        candle_cache: dict[tuple[str, str], tuple[list[int], list[object]]] = {}
        training_lookback_days = max(1, int(lookback_days or 90))
        training_now = now_utc_naive()

        def _timeframe_seconds(raw_timeframe: str) -> int:
            text = str(raw_timeframe or "").strip().lower()
            aliases = {"d": "1d", "day": "1d", "daily": "1d", "h": "1h", "hour": "1h"}
            text = aliases.get(text, text)
            try:
                if text.endswith("m"):
                    return max(60, int(float(text[:-1] or 1) * 60))
                if text.endswith("h"):
                    return max(3600, int(float(text[:-1] or 1) * 3600))
                if text.endswith("d"):
                    return max(86400, int(float(text[:-1] or 1) * 86400))
            except (TypeError, ValueError):
                pass
            return 3600

        def _candle_cache_bounds(timeframe: str) -> tuple[int, int]:
            bar_seconds = _timeframe_seconds(timeframe)
            # Retain the full evidence window plus enough pre-window bars for
            # ATR/SMA/velocity features on the earliest training observation.
            feature_buffer_bars = max(
                160,
                int(os.getenv("ML_CANDLE_FEATURE_BUFFER_BARS", "180") or 180),
            )
            span_seconds = training_lookback_days * 86400 + feature_buffer_bars * bar_seconds
            floor_ms = int((training_now - timedelta(seconds=span_seconds)).timestamp() * 1000)
            expected_rows = int(span_seconds / max(1, bar_seconds)) + 32
            hard_cap = max(
                500,
                min(
                    150000,
                    int(os.getenv("ML_CANDLE_CACHE_MAX_ROWS_PER_SERIES", "40000") or 40000),
                ),
            )
            return floor_ms, max(500, min(hard_cap, expected_rows))

        async def _load_candles(symbol: str, timeframe: str, created_at: datetime, limit: int = 80):
            if not symbol or not timeframe or not created_at:
                return []
            key = (str(symbol).upper(), str(timeframe).lower())
            cached = candle_cache.get(key)
            if cached is None:
                floor_ms, max_rows = _candle_cache_bounds(key[1])
                async with get_session(**_training_session_kwargs("ml_training_candle_read")) as candle_session:
                    # Training only needs compact OHLCV evidence. Pulling full
                    # ORM entities (including provider/finality/update metadata)
                    # for tens of thousands of bars inflated DB hold time and
                    # repeatedly hit the analytics query timeout. The unique
                    # (symbol,timeframe,open_time_ms) index can serve this range
                    # efficiently; keep the result as lightweight SQLAlchemy rows.
                    q = (
                        select(
                            MarketCandle.open_time_ms,
                            MarketCandle.close_time_ms,
                            MarketCandle.open,
                            MarketCandle.high,
                            MarketCandle.low,
                            MarketCandle.close,
                            MarketCandle.volume,
                        )
                        .where(
                            MarketCandle.symbol == key[0],
                            MarketCandle.timeframe == key[1],
                            MarketCandle.open_time_ms >= floor_ms,
                        )
                        .order_by(desc(MarketCandle.open_time_ms))
                        .limit(max_rows)
                    )
                    res = await asyncio.wait_for(
                        candle_session.execute(q),
                        timeout=_training_query_timeout(),
                    )
                    all_rows = list(res.all())
                all_rows.reverse()
                # Point-in-time cutoff (10 Nov 2026): index each bar by the time it
                # CLOSED, not when it opened. market_candles stores forming bars and
                # later overwrites them with final OHLCV (is_final/updated_at), so an
                # open-time cutoff handed training the bar that was still forming at
                # signal time, complete with its post-signal close, high, low and
                # volume. Live scoring only sees closed bars (wait_for_candle_close).
                availability_ms = _candle_availability_times(
                    [int(getattr(row, "open_time_ms", 0) or 0) for row in all_rows],
                    [getattr(row, "close_time_ms", None) for row in all_rows],
                    _timeframe_seconds(key[1]),
                )
                cached = (availability_ms, all_rows)
                candle_cache[key] = cached
                logger.info(
                    "[ml_candle_cache] symbol=%s timeframe=%s rows=%s max_rows=%s lookback_days=%s",
                    key[0],
                    key[1],
                    len(all_rows),
                    max_rows,
                    training_lookback_days,
                )
            availability_ms, all_rows = cached
            cutoff_ms = int(created_at.timestamp() * 1000)
            start, stop = _point_in_time_slice(availability_ms, cutoff_ms, limit)
            return all_rows[start:stop]

        def _atr(highs, lows, closes, period=14):
            if len(closes) < period + 1:
                return 0.0
            trs = []
            for i in range(1, len(closes)):
                h = float(highs[i])
                l = float(lows[i])
                pc = float(closes[i - 1])
                trs.append(max(h - l, abs(h - pc), abs(l - pc)))
            tail = trs[-period:] if len(trs) >= period else trs
            return (sum(tail) / len(tail)) if tail else 0.0

        def _pct(closes, n):
            if len(closes) <= n:
                return 0.0
            prev = float(closes[-(n + 1)])
            cur = float(closes[-1])
            if prev <= 0:
                return 0.0
            return (cur - prev) / prev

        def _trend_from_closes(closes):
            if len(closes) < 50:
                return 0.0
            sma20 = sum(closes[-20:]) / 20.0
            sma50 = sum(closes[-50:]) / 50.0
            if sma20 > sma50:
                return 1.0
            if sma20 < sma50:
                return -1.0
            return 0.0

        def _adx_from_ohlc(highs, lows, closes):
            try:
                from engine.regime_filter import calculate_adx_from_candles

                size = min(len(highs), len(lows), len(closes))
                if size < 14:
                    return 0.0
                candles = [
                    {
                        "high": float(highs[idx]),
                        "low": float(lows[idx]),
                        "close": float(closes[idx]),
                    }
                    for idx in range(size)
                ]
                return _safe_float(calculate_adx_from_candles(candles), 0.0)
            except Exception:
                return 0.0

        async with get_session(**_training_session_kwargs("ml_training_live_outcomes_read")) as session:
            # Get signals delivered in the requested lookback window with outcomes
            cutoff_days = max(1, int(lookback_days or 90))
            cutoff = now_utc_naive() - timedelta(days=cutoff_days)

            delivered_proof = exists().where(
                SignalDelivery.signal_id == Signal.signal_id,
                SignalDelivery.sent_ok.is_(True),
                SignalDelivery.delivery_state.in_(
                    (
                        "sent",
                        "delivered",
                        "confirmed",
                        "reconciled",
                        "SENT",
                        "DELIVERED",
                        "CONFIRMED",
                        "RECONCILED",
                    )
                ),
                SignalDelivery.telegram_chat_id.is_not(None),
                SignalDelivery.telegram_message_id.is_not(None),
            )
            stmt = (
                select(Signal, Outcome)
                .join(Outcome, Outcome.signal_id == Signal.signal_id)
                .where(Signal.created_at >= cutoff, delivered_proof)
            )
            try:
                res = await asyncio.wait_for(
                    session.execute(stmt),
                    timeout=_training_query_timeout(),
                )
                rows = list(res.all())
            except Exception as exc:
                # Live proof is the strongest source, but a temporary query or
                # schema issue must not prevent archive, shadow, and paper
                # evidence from producing a candidate model. Promotion remains
                # gated by ML_MIN_LIVE_PROOF_ROWS below.
                logger.warning(
                    "Live ML data unavailable; continuing with secondary evidence: %s",
                    exc,
                )
                rows = []

        if not rows:
            logger.warning("No delivery-proof-backed live outcomes found; loading archive, shadow, and paper evidence")

        live_proof_rows = len(rows)
        logger.info(
            "[ml_dataset_stage] stage=live_proof_loaded rows=%s lookback_days=%s",
            live_proof_rows,
            training_lookback_days,
        )
        data = []
        for sig, outcome in rows:
            status = str(getattr(outcome, "status", "") or "").lower()
            meta = getattr(outcome, "meta", None) or {}
            if not isinstance(meta, dict):
                meta = {}
            macro = dict(meta.get("macro") or {})

            created_at = getattr(sig, "created_at", None) or now_utc_naive()
            candles = await _load_candles(
                str(getattr(sig, "asset", "") or ""),
                str(getattr(sig, "timeframe", "") or ""),
                created_at,
                limit=120,
            )
            closes = [float(getattr(c, "close", 0.0) or 0.0) for c in candles]
            highs = [float(getattr(c, "high", 0.0) or 0.0) for c in candles]
            lows = [float(getattr(c, "low", 0.0) or 0.0) for c in candles]
            vols = [float(getattr(c, "volume", 0.0) or 0.0) for c in candles]

            vel3 = _pct(closes, 3)
            vel5 = _pct(closes, 5)
            vel10 = _pct(closes, 10)
            atr14 = _atr(highs, lows, closes, period=14)
            atr50 = _atr(highs, lows, closes, period=50)
            atr_rel = (atr14 / closes[-1]) if closes and closes[-1] > 0 else 0.0
            atr_regime = (atr14 / atr50) if atr50 > 0 else 0.0
            rel_vol = 0.0
            if len(vols) >= 21:
                ma20v = sum(vols[-21:-1]) / 20.0
                rel_vol = (vols[-1] / ma20v) if ma20v > 0 else 0.0
            adx_value = _adx_from_ohlc(highs, lows, closes)

            candles_4h = await _load_candles(str(getattr(sig, "asset", "") or ""), "4h", created_at, limit=60)
            closes_4h = [float(getattr(c, "close", 0.0) or 0.0) for c in candles_4h]
            candles_1d = await _load_candles(str(getattr(sig, "asset", "") or ""), "1d", created_at, limit=60)
            closes_1d = [float(getattr(c, "close", 0.0) or 0.0) for c in candles_1d]
            mtf_4h_trend = _trend_from_closes(closes_4h)
            mtf_1d_trend = _trend_from_closes(closes_1d)

            # Capture partial TP progression even when final status is SL.
            tp_progress = 0
            for key in ("tp_progress", "max_tp_hit", "tp_hit_count", "highest_tp_reached"):
                try:
                    tp_progress = max(tp_progress, int(meta.get(key) or 0))
                except Exception:
                    continue

            false_breakout = 0
            for k in ("false_breakout", "volatility_stopout", "sl_then_tp1", "post_sl_reversal_to_tp1"):
                try:
                    if bool(meta.get(k)):
                        false_breakout = 1
                        break
                except Exception:
                    continue

            if status in ("tp", "tp1", "tp2", "tp3", "partial_tp"):
                barrier = "upper"
            elif status in ("expired", "timeout", "time", "time_expired"):
                barrier = "time"
            else:
                barrier = "lower"

            # Binary target + sample-weight shaping.
            target = 1 if barrier == "upper" else 0
            sample_weight = 1.0
            if status in ("tp", "tp3"):
                sample_weight = 1.30
                tp_progress = max(tp_progress, 3)
            elif status == "tp2":
                sample_weight = 1.15
                tp_progress = max(tp_progress, 2)
            elif status in ("tp1", "partial_tp"):
                sample_weight = 1.05
                tp_progress = max(tp_progress, 1)
            elif barrier == "time":
                sample_weight = 0.85
            elif status == "sl":
                if tp_progress >= 2:
                    sample_weight = 0.55
                elif tp_progress >= 1:
                    sample_weight = 0.70

            if false_breakout:
                # Keep the sample, but reduce SL penalty so model learns stop-hunt contexts.
                sample_weight *= 0.65

            rr_raw = _safe_float(getattr(sig, "rr_estimate", 0))
            rr_eff = min(4.0, max(0.5, rr_raw))
            sample_weight *= 0.75 + (rr_eff / 4.0)

            row = {
                "signal_id": sig.signal_id,
                "asset": sig.asset,
                "timeframe": sig.timeframe,
                "direction": sig.direction,
                "score": _safe_float(getattr(sig, "score", 0)),
                "entry": _safe_float(getattr(sig, "entry", 0)),
                "stop_loss": _safe_float(getattr(sig, "stop_loss", 0)),
                "take_profit": _parse_tp(getattr(sig, "take_profit", 0)),
                "rr_ratio": _safe_float(getattr(sig, "rr_estimate", 0)),
                "strategy_name": sig.strategy_name or "unknown",
                "regime": sig.regime or "unknown",
                "strength": _safe_float(getattr(sig, "strength", 0)),
                "ml_probability": _safe_float(getattr(sig, "ml_probability", 0)),
                "price_velocity_3": float(vel3),
                "price_velocity_5": float(vel5),
                "price_velocity_10": float(vel10),
                "price_acceleration_3_10": float(vel3 - vel10),
                "atr_rel": float(atr_rel),
                "atr_regime": float(atr_regime),
                "relative_volume": float(rel_vol),
                "mtf_4h_trend": float(mtf_4h_trend),
                "mtf_1d_trend": float(mtf_1d_trend),
                "funding_rate": _safe_float(meta.get("funding_rate", 0.0)),
                "open_interest_change": _safe_float(meta.get("open_interest_change", 0.0)),
                "asset_class_enc": _safe_float(meta.get("asset_class_enc", 0.0)),
                "adx": float(adx_value),
                "dxy_trend": _safe_float(macro.get("dxy_trend", meta.get("dxy_trend", 0.0))),
                "vix_trend": _safe_float(macro.get("vix_trend", meta.get("vix_trend", 0.0))),
                "us10y_trend": _safe_float(macro.get("us10y_trend", meta.get("us10y_trend", 0.0))),
                "yield_spread": _safe_float(macro.get("yield_spread", meta.get("yield_spread", 0.0))),
                "minutes_since_high_impact_news": _safe_float(
                    macro.get("minutes_since_high_impact_news", meta.get("minutes_since_high_impact_news", 0.0))
                ),
                "minutes_until_high_impact_news": _safe_float(
                    macro.get("minutes_until_high_impact_news", meta.get("minutes_until_high_impact_news", 0.0))
                ),
                "news_event_impact_score": _safe_float(
                    macro.get("news_event_impact_score", meta.get("news_event_impact_score", 0.0))
                ),
                "spx_trend": _safe_float(macro.get("spx_trend", meta.get("spx_trend", 0.0))),
                "btc_corr": _safe_float(macro.get("btc_corr", meta.get("btc_corr", 0.0))),
                "partial_tp_progress": float(tp_progress),
                "false_breakout": int(false_breakout),
                "barrier_type": barrier,
                "sample_weight": float(sample_weight),
                "source_type": "live_delivery",
                "source_weight": 1.0,
                "created_at": created_at,
                "target": target,
            }
            data.append(row)

        # Also include persisted historical archive samples so training can
        # blend legacy and fresh post-reset outcomes.
        try:
            from db.models import MLPastTrainingData
            from sqlalchemy import text

            async with get_session(**_training_session_kwargs("ml_training_archive_read")) as session:
                # Defensive bootstrap for environments where bot schema ensure
                # has not run yet (e.g. webhook startup race).
                await asyncio.wait_for(
                    session.execute(
                        text(
                            """
                    CREATE TABLE IF NOT EXISTS ml_past_training_data (
                        id SERIAL PRIMARY KEY,
                        signal_id VARCHAR(36) UNIQUE NOT NULL,
                        asset VARCHAR(32) NOT NULL,
                        timeframe VARCHAR(8) NOT NULL,
                        direction VARCHAR(8) NOT NULL,
                        entry DOUBLE PRECISION NOT NULL,
                        stop_loss DOUBLE PRECISION NOT NULL,
                        take_profit TEXT NOT NULL,
                        rr_estimate DOUBLE PRECISION NULL,
                        score DOUBLE PRECISION NULL,
                        strength DOUBLE PRECISION NULL,
                        regime VARCHAR(32) NULL,
                        strategy_name VARCHAR(64) NULL,
                        ml_probability DOUBLE PRECISION NULL,
                        outcome_status VARCHAR(16) NOT NULL,
                        outcome_r_multiple DOUBLE PRECISION NULL,
                        outcome_percent DOUBLE PRECISION NULL,
                        outcome_meta JSONB NOT NULL DEFAULT '{}'::jsonb,
                        signal_created_at TIMESTAMP NULL,
                        outcome_closed_at TIMESTAMP NULL,
                        archived_at TIMESTAMP NOT NULL DEFAULT NOW()
                    )
                    """
                        )
                    ),
                    timeout=_training_query_timeout(),
                )
                archive_rows = (
                    (
                        await asyncio.wait_for(
                            session.execute(
                                select(MLPastTrainingData).where(MLPastTrainingData.signal_created_at >= cutoff)
                            ),
                            timeout=_training_query_timeout(),
                        )
                    )
                    .scalars()
                    .all()
                )
                await session.commit()

            for a in archive_rows:
                status = str(getattr(a, "outcome_status", "") or "").lower()
                meta = getattr(a, "outcome_meta", None) or {}
                if not isinstance(meta, dict):
                    meta = {}
                macro = dict(meta.get("macro") or {})

                tp_progress = 0
                for key in ("tp_progress", "max_tp_hit", "tp_hit_count", "highest_tp_reached"):
                    try:
                        tp_progress = max(tp_progress, int(meta.get(key) or 0))
                    except Exception:
                        continue

                false_breakout = 0
                for k in ("false_breakout", "volatility_stopout", "sl_then_tp1", "post_sl_reversal_to_tp1"):
                    try:
                        if bool(meta.get(k)):
                            false_breakout = 1
                            break
                    except Exception:
                        continue

                if status in ("tp", "tp1", "tp2", "tp3", "partial_tp"):
                    barrier = "upper"
                elif status in ("expired", "timeout", "time", "time_expired"):
                    barrier = "time"
                else:
                    barrier = "lower"

                target = 1 if barrier == "upper" else 0
                sample_weight = 1.0
                if status in ("tp", "tp3"):
                    sample_weight = 1.30
                    tp_progress = max(tp_progress, 3)
                elif status == "tp2":
                    sample_weight = 1.15
                    tp_progress = max(tp_progress, 2)
                elif status in ("tp1", "partial_tp"):
                    sample_weight = 1.05
                    tp_progress = max(tp_progress, 1)
                elif barrier == "time":
                    sample_weight = 0.85
                elif status == "sl":
                    if tp_progress >= 2:
                        sample_weight = 0.55
                    elif tp_progress >= 1:
                        sample_weight = 0.70

                if false_breakout:
                    sample_weight *= 0.65

                rr_raw = _safe_float(getattr(a, "rr_estimate", 0))
                rr_eff = min(4.0, max(0.5, rr_raw))
                sample_weight *= 0.75 + (rr_eff / 4.0)

                a_take_profit = _parse_tp(getattr(a, "take_profit", 0))
                a_entry = _safe_float(getattr(a, "entry", 0))
                a_sl = _safe_float(getattr(a, "stop_loss", 0))
                archive_proof = bool(getattr(a, "delivery_proof_backed", False))
                archive_source_weight = 0.80 if archive_proof else 0.25
                sample_weight *= archive_source_weight

                data.append(
                    {
                        "signal_id": getattr(a, "signal_id", None),
                        "asset": getattr(a, "asset", "UNKNOWN") or "UNKNOWN",
                        "timeframe": getattr(a, "timeframe", "1h") or "1h",
                        "direction": getattr(a, "direction", "long") or "long",
                        "score": _safe_float(getattr(a, "score", 0)),
                        "entry": a_entry,
                        "stop_loss": a_sl,
                        "take_profit": a_take_profit,
                        "rr_ratio": _safe_float(getattr(a, "rr_estimate", 0)),
                        "strategy_name": getattr(a, "strategy_name", "unknown") or "unknown",
                        "regime": getattr(a, "regime", "unknown") or "unknown",
                        "strength": _safe_float(getattr(a, "strength", 0)),
                        "ml_probability": _safe_float(getattr(a, "ml_probability", 0)),
                        "price_velocity_3": _safe_float(meta.get("price_velocity_3", 0.0)),
                        "price_velocity_5": _safe_float(meta.get("price_velocity_5", 0.0)),
                        "price_velocity_10": _safe_float(meta.get("price_velocity_10", 0.0)),
                        "price_acceleration_3_10": _safe_float(meta.get("price_acceleration_3_10", 0.0)),
                        "atr_rel": _safe_float(meta.get("atr_rel", 0.0)),
                        "atr_regime": _safe_float(meta.get("atr_regime", 0.0)),
                        "relative_volume": _safe_float(meta.get("relative_volume", 0.0)),
                        "mtf_4h_trend": _safe_float(meta.get("mtf_4h_trend", 0.0)),
                        "mtf_1d_trend": _safe_float(meta.get("mtf_1d_trend", 0.0)),
                        "funding_rate": _safe_float(meta.get("funding_rate", 0.0)),
                        "open_interest_change": _safe_float(meta.get("open_interest_change", 0.0)),
                        "asset_class_enc": _safe_float(meta.get("asset_class_enc", 0.0)),
                        "adx": _safe_float(meta.get("adx", meta.get("adx_value", meta.get("trend_adx", 0.0)))),
                        "dxy_trend": _safe_float(macro.get("dxy_trend", meta.get("dxy_trend", 0.0))),
                        "vix_trend": _safe_float(macro.get("vix_trend", meta.get("vix_trend", 0.0))),
                        "us10y_trend": _safe_float(macro.get("us10y_trend", meta.get("us10y_trend", 0.0))),
                        "yield_spread": _safe_float(macro.get("yield_spread", meta.get("yield_spread", 0.0))),
                        "minutes_since_high_impact_news": _safe_float(
                            macro.get("minutes_since_high_impact_news", meta.get("minutes_since_high_impact_news", 0.0))
                        ),
                        "minutes_until_high_impact_news": _safe_float(
                            macro.get("minutes_until_high_impact_news", meta.get("minutes_until_high_impact_news", 0.0))
                        ),
                        "news_event_impact_score": _safe_float(
                            macro.get("news_event_impact_score", meta.get("news_event_impact_score", 0.0))
                        ),
                        "spx_trend": _safe_float(macro.get("spx_trend", meta.get("spx_trend", 0.0))),
                        "btc_corr": _safe_float(macro.get("btc_corr", meta.get("btc_corr", 0.0))),
                        "partial_tp_progress": float(tp_progress),
                        "false_breakout": int(false_breakout),
                        "barrier_type": barrier,
                        "sample_weight": float(sample_weight),
                        "source_type": "archive_proof" if archive_proof else "archive_legacy",
                        "source_weight": float(archive_source_weight),
                        "created_at": getattr(a, "signal_created_at", None) or now_utc_naive(),
                        "target": target,
                    }
                )
        except Exception as _archive_err:
            logger.warning(f"Failed to load archive training rows: {_archive_err}")

        # Include threshold-rejected/non-issued signals that were later outcome-tracked.
        # This lets the model learn from decisions that did not pass issuance gates.
        shadow_load: dict[str, Any] = {}
        try:

            rejected_rows = await _load_tracked_rejections(cutoff, shadow_load)

            for rj in rejected_rows:
                outcome = str(getattr(rj, "actual_outcome", "") or "").lower().strip()
                # ShadowOutcomeWorker persists barrier outcomes (tp1/tp2/tp3/sl)
                # while older rows may use win/loss. Normalize both vocabularies
                # so rejected/non-issued decisions actually feed counterfactual learning.
                normalized_outcome = _normalize_shadow_outcome(outcome)
                if normalized_outcome is None:
                    # ambiguous/time-only outcomes do not prove which decision
                    # policy was correct and must stay out of binary training.
                    continue

                feat = getattr(rj, "features", None) or {}
                if not isinstance(feat, dict):
                    feat = {}
                # Candidate forward observations are evaluation evidence, not
                # training examples. Including them here would duplicate the
                # same market candidate and let a challenger train on its own
                # forward-proof ledger.
                if str(feat.get("rejection_type") or "").strip().lower() == "candidate_shadow":
                    continue
                macro = dict(feat.get("macro") or {})

                tp_progress = 0
                for key in ("tp_progress", "max_tp_hit", "tp_hit_count", "highest_tp_reached"):
                    try:
                        tp_progress = max(tp_progress, int(feat.get(key) or 0))
                    except Exception:
                        continue

                false_breakout = 0
                for k in ("false_breakout", "volatility_stopout", "sl_then_tp1", "post_sl_reversal_to_tp1"):
                    try:
                        if bool(feat.get(k)):
                            false_breakout = 1
                            break
                    except Exception:
                        continue

                barrier = "upper" if normalized_outcome == "win" else "lower"
                target = 1 if barrier == "upper" else 0
                sample_weight = (1.0 if target == 1 else 0.9) * 0.60
                if false_breakout:
                    sample_weight *= 0.75

                rr_raw = _safe_float(feat.get("rr_ratio"))
                if rr_raw <= 0:
                    rr_raw = _safe_float(feat.get("rr_estimate", 0))
                rr_eff = min(4.0, max(0.5, rr_raw)) if rr_raw > 0 else 1.0
                sample_weight *= 0.75 + (rr_eff / 4.0)

                data.append(
                    {
                        "signal_id": f"rejected_{int(getattr(rj, 'id', 0))}",
                        "asset": getattr(rj, "asset", "UNKNOWN") or "UNKNOWN",
                        "timeframe": getattr(rj, "timeframe", "1h") or "1h",
                        "direction": getattr(rj, "direction", "long") or "long",
                        "score": _safe_float(feat.get("score", 0)),
                        "entry": _safe_float(getattr(rj, "entry", 0)),
                        "stop_loss": _safe_float(getattr(rj, "stop_loss", 0)),
                        "take_profit": _parse_tp(getattr(rj, "take_profit", 0)),
                        "rr_ratio": rr_raw,
                        "strategy_name": str(feat.get("strategy_name") or "rejected"),
                        "regime": str(feat.get("regime") or "unknown"),
                        "strength": _safe_float(feat.get("strength", 0)),
                        "ml_probability": _safe_float(getattr(rj, "ml_probability", 0)),
                        "price_velocity_3": _safe_float(feat.get("price_velocity_3", 0.0)),
                        "price_velocity_5": _safe_float(feat.get("price_velocity_5", 0.0)),
                        "price_velocity_10": _safe_float(feat.get("price_velocity_10", 0.0)),
                        "price_acceleration_3_10": _safe_float(feat.get("price_acceleration_3_10", 0.0)),
                        "atr_rel": _safe_float(feat.get("atr_rel", 0.0)),
                        "atr_regime": _safe_float(feat.get("atr_regime", 0.0)),
                        "relative_volume": _safe_float(feat.get("relative_volume", 0.0)),
                        "mtf_4h_trend": _safe_float(feat.get("mtf_4h_trend", 0.0)),
                        "mtf_1d_trend": _safe_float(feat.get("mtf_1d_trend", 0.0)),
                        "funding_rate": _safe_float(feat.get("funding_rate", 0.0)),
                        "open_interest_change": _safe_float(feat.get("open_interest_change", 0.0)),
                        "asset_class_enc": _safe_float(feat.get("asset_class_enc", 0.0)),
                        "adx": _safe_float(feat.get("adx", feat.get("adx_value", feat.get("trend_adx", 0.0)))),
                        "dxy_trend": _safe_float(macro.get("dxy_trend", feat.get("dxy_trend", 0.0))),
                        "vix_trend": _safe_float(macro.get("vix_trend", feat.get("vix_trend", 0.0))),
                        "us10y_trend": _safe_float(macro.get("us10y_trend", feat.get("us10y_trend", 0.0))),
                        "yield_spread": _safe_float(macro.get("yield_spread", feat.get("yield_spread", 0.0))),
                        "minutes_since_high_impact_news": _safe_float(
                            macro.get("minutes_since_high_impact_news", feat.get("minutes_since_high_impact_news", 0.0))
                        ),
                        "minutes_until_high_impact_news": _safe_float(
                            macro.get("minutes_until_high_impact_news", feat.get("minutes_until_high_impact_news", 0.0))
                        ),
                        "news_event_impact_score": _safe_float(
                            macro.get("news_event_impact_score", feat.get("news_event_impact_score", 0.0))
                        ),
                        "spx_trend": _safe_float(macro.get("spx_trend", feat.get("spx_trend", 0.0))),
                        "btc_corr": _safe_float(macro.get("btc_corr", feat.get("btc_corr", 0.0))),
                        "partial_tp_progress": float(tp_progress),
                        "false_breakout": int(false_breakout),
                        "barrier_type": barrier,
                        "sample_weight": float(sample_weight),
                        "source_type": "shadow_rejected",
                        "source_weight": 0.60,
                        "created_at": getattr(rj, "created_at", None) or now_utc_naive(),
                        "target": target,
                    }
                )
        except Exception as rejected_err:
            logger.warning(f"Failed to load rejected-signal training rows: {rejected_err}")

        # Include one closed paper execution per signal only when the same
        # signal is not already represented by stronger live/archive evidence.
        # Paper fills are useful for execution-aware learning but remain
        # deliberately lower weight than confirmed live outcomes.
        try:
            existing_signal_ids = {str(item.get("signal_id") or "") for item in data}
            async with get_session(**_training_session_kwargs("ml_training_paper_read")) as session:
                paper_result = await asyncio.wait_for(
                    session.execute(
                        select(PaperPosition, Signal)
                        .join(Signal, Signal.signal_id == PaperPosition.signal_id)
                        .where(
                            PaperPosition.closed_at.is_not(None),
                            PaperPosition.closed_at >= cutoff,
                            func.lower(PaperPosition.status).in_(("closed", "complete", "completed")),
                        )
                        .order_by(desc(PaperPosition.closed_at))
                    ),
                    timeout=_training_query_timeout(),
                )
                paper_pairs = list(paper_result.all())

            paper_by_signal = {}
            for position, sig in paper_pairs:
                sid = str(getattr(position, "signal_id", "") or "")
                if not sid or sid in existing_signal_ids or sid in paper_by_signal:
                    continue
                paper_by_signal[sid] = (position, sig)

            for sid, (position, sig) in paper_by_signal.items():
                exit_reason = str(getattr(position, "exit_reason", "") or "").lower()
                r_multiple = _safe_float(getattr(position, "r_multiple", 0.0))
                if any(token in exit_reason for token in ("tp", "target", "take_profit")):
                    target = 1
                    barrier = "upper"
                elif any(token in exit_reason for token in ("sl", "stop")):
                    target = 0
                    barrier = "lower"
                elif r_multiple != 0:
                    target = 1 if r_multiple > 0 else 0
                    barrier = "upper" if target else "lower"
                else:
                    continue
                meta = getattr(position, "meta", None) or {}
                if not isinstance(meta, dict):
                    meta = {}
                rr_raw = _safe_float(getattr(sig, "rr_estimate", 0.0))
                paper_weight = 0.35 * min(1.25, max(0.50, 0.75 + min(4.0, max(0.5, rr_raw or 1.0)) / 4.0))
                data.append(
                    {
                        "signal_id": sid,
                        "asset": getattr(sig, "asset", None) or getattr(position, "asset", "UNKNOWN"),
                        "timeframe": getattr(sig, "timeframe", None) or getattr(position, "timeframe", "1h") or "1h",
                        "direction": getattr(sig, "direction", None) or getattr(position, "direction", "long"),
                        "score": _safe_float(getattr(sig, "score", 0)),
                        "entry": _safe_float(getattr(sig, "entry", getattr(position, "signal_entry", 0))),
                        "stop_loss": _safe_float(getattr(sig, "stop_loss", getattr(position, "stop_loss", 0))),
                        "take_profit": _parse_tp(getattr(sig, "take_profit", getattr(position, "take_profits", 0))),
                        "rr_ratio": rr_raw,
                        "strategy_name": getattr(sig, "strategy_name", "paper") or "paper",
                        "regime": getattr(sig, "regime", "unknown") or "unknown",
                        "strength": _safe_float(getattr(sig, "strength", 0)),
                        "ml_probability": _safe_float(getattr(sig, "ml_probability", 0)),
                        "price_velocity_3": _safe_float(meta.get("price_velocity_3", 0.0)),
                        "price_velocity_5": _safe_float(meta.get("price_velocity_5", 0.0)),
                        "price_velocity_10": _safe_float(meta.get("price_velocity_10", 0.0)),
                        "price_acceleration_3_10": _safe_float(meta.get("price_acceleration_3_10", 0.0)),
                        "atr_rel": _safe_float(meta.get("atr_rel", 0.0)),
                        "atr_regime": _safe_float(meta.get("atr_regime", 0.0)),
                        "relative_volume": _safe_float(meta.get("relative_volume", 0.0)),
                        "mtf_4h_trend": _safe_float(meta.get("mtf_4h_trend", 0.0)),
                        "mtf_1d_trend": _safe_float(meta.get("mtf_1d_trend", 0.0)),
                        "funding_rate": _safe_float(meta.get("funding_rate", 0.0)),
                        "open_interest_change": _safe_float(meta.get("open_interest_change", 0.0)),
                        "asset_class_enc": _safe_float(meta.get("asset_class_enc", 0.0)),
                        "adx": _safe_float(meta.get("adx", meta.get("adx_value", meta.get("trend_adx", 0.0)))),
                        "dxy_trend": _safe_float(meta.get("dxy_trend", 0.0)),
                        "vix_trend": _safe_float(meta.get("vix_trend", 0.0)),
                        "us10y_trend": _safe_float(meta.get("us10y_trend", 0.0)),
                        "yield_spread": _safe_float(meta.get("yield_spread", 0.0)),
                        "minutes_since_high_impact_news": _safe_float(meta.get("minutes_since_high_impact_news", 0.0)),
                        "minutes_until_high_impact_news": _safe_float(meta.get("minutes_until_high_impact_news", 0.0)),
                        "news_event_impact_score": _safe_float(meta.get("news_event_impact_score", 0.0)),
                        "spx_trend": _safe_float(meta.get("spx_trend", 0.0)),
                        "btc_corr": _safe_float(meta.get("btc_corr", 0.0)),
                        "partial_tp_progress": 0.0,
                        "false_breakout": 0,
                        "barrier_type": barrier,
                        "sample_weight": float(paper_weight),
                        "source_type": "paper_execution",
                        "source_weight": 0.35,
                        "created_at": getattr(sig, "created_at", None)
                        or getattr(position, "opened_at", None)
                        or now_utc_naive(),
                        "target": int(target),
                    }
                )
        except Exception as paper_err:
            logger.warning("Failed to load paper-execution training rows: %s", paper_err)

        # Users' checked trade ideas (10 Nov 2026), once resolved: low weight and
        # fit-only (see the mask in main), so they can teach the model but never
        # validate or promote it.
        try:
            if str(os.getenv("ML_TRAIN_USER_IDEAS_ENABLED", "1")).lower() in {"1", "true", "yes", "on"}:
                from sqlalchemy import text as _sql

                async with get_session(**_training_session_kwargs("ml_training_user_ideas_read")) as session:
                    idea_rows = (await asyncio.wait_for(session.execute(_sql(
                        "SELECT id, asset, timeframe, direction, entry, stop_loss, take_profit, probability, features, "
                        "outcome, created_at FROM user_trade_ideas WHERE status='resolved' "
                        "AND outcome IN ('tp1','tp2','tp3','sl') AND created_at >= :cutoff ORDER BY id DESC LIMIT :n"),
                        {"cutoff": cutoff, "n": int(os.getenv("ML_TRAIN_USER_IDEA_MAX_ROWS", "20000") or 20000)}),
                        timeout=_training_query_timeout())).mappings().all()
                for idea in idea_rows:
                    feat = idea["features"] if isinstance(idea["features"], dict) else json.loads(idea["features"] or "{}")
                    win = str(idea["outcome"]) != "sl"
                    data.append({
                        "signal_id": f"idea_{int(idea['id'])}", "asset": idea["asset"], "timeframe": idea["timeframe"],
                        "direction": idea["direction"], "score": 0.0, "entry": _safe_float(idea["entry"]),
                        "stop_loss": _safe_float(idea["stop_loss"]), "take_profit": _parse_tp(idea["take_profit"]),
                        "rr_ratio": _safe_float(feat.get("rr_ratio")), "strategy_name": "user_idea", "regime": "unknown",
                        "strength": 0.0, "ml_probability": _safe_float(idea["probability"]),
                        "price_velocity_3": 0.0, "price_velocity_5": 0.0,
                        "price_velocity_10": _safe_float(feat.get("price_velocity_10", 0.0)),
                        "price_acceleration_3_10": 0.0, "atr_rel": _safe_float(feat.get("atr_rel", 0.0)),
                        "atr_regime": 0.0, "relative_volume": 0.0,
                        "mtf_4h_trend": float(feat.get("trend") or 0.0), "mtf_1d_trend": 0.0, "funding_rate": 0.0,
                        "open_interest_change": 0.0, "asset_class_enc": 0.0, "adx": 0.0, "dxy_trend": 0.0,
                        "vix_trend": 0.0, "us10y_trend": 0.0, "yield_spread": 0.0,
                        "minutes_since_high_impact_news": 0.0, "minutes_until_high_impact_news": 0.0,
                        "news_event_impact_score": 0.0, "spx_trend": 0.0, "btc_corr": 0.0,
                        "partial_tp_progress": float(int(str(idea["outcome"])[-1])) if win else 0.0,
                        "false_breakout": 0, "barrier_type": "upper" if win else "lower",
                        "sample_weight": 0.3, "source_type": "user_idea", "source_weight": 0.3,
                        "created_at": idea["created_at"] or now_utc_naive(), "target": 1 if win else 0,
                    })
        except Exception as idea_err:
            logger.warning("[ml_dataset] user ideas unavailable error=%s", type(idea_err).__name__)

        df = pd.DataFrame(data)
        if not df.empty and "asset" in df.columns:
            # Same asset-class encoding as live scoring, from the symbol (10 Nov 2026).
            try:
                from ml.features import live_asset_class_enc

                classes = {a: live_asset_class_enc(a) for a in df["asset"].dropna().unique()}
                df["asset_class_enc"] = df["asset"].map(classes).fillna(df.get("asset_class_enc", 0.0))
            except Exception as class_err:
                logger.warning("[ml_dataset] asset class encoding skipped error=%s", type(class_err).__name__)
        df, pegged = _exclude_pegged_assets(df)
        df.attrs["pegged_assets_excluded"] = pegged
        df, focus = _restrict_to_focused_universe(df)
        df.attrs["focused_universe"] = focus
        source_counts = (
            df["source_type"].value_counts().to_dict() if not df.empty and "source_type" in df.columns else {}
        )
        df.attrs["read_status"] = "success"
        df.attrs["live_proof_rows"] = int(live_proof_rows)
        df.attrs["source_counts"] = {str(k): int(v) for k, v in source_counts.items()}
        df.attrs["candle_series_loaded"] = int(len(candle_cache))
        df.attrs["shadow_load"] = dict(shadow_load)
        logger.info(
            "[ml_dataset] status=success rows=%s live_proof=%s sources=%s candle_series=%s shadow_load=%s focus=%s",
            len(df),
            live_proof_rows,
            source_counts,
            len(candle_cache),
            shadow_load,
            {k: v for k, v in (focus or {}).items() if k != "instruments_kept"},
        )
        logger.info(f"Class distribution: {df['target'].value_counts().to_dict()}")
        return df

    except Exception as e:
        if type(e).__name__ in {"DatabaseWorkDeferred", "NoncriticalWriteDropped", "AnalyticsWorkDeferred"}:
            logger.warning("ML training data read deferred; current model preserved: %s", e)
            deferred = pd.DataFrame()
            deferred.attrs["read_status"] = "deferred"
            deferred.attrs["read_error"] = f"{type(e).__name__}: {e}"
            return deferred
        logger.error(f"Failed to load training data: {e}", exc_info=True)
        failed = pd.DataFrame()
        failed.attrs["read_status"] = "failed"
        failed.attrs["read_error"] = f"{type(e).__name__}: {e}"
        return failed


def _exclude_pegged_assets(df):
    """Drop stablecoin / tokenized-reserve rows: their outcomes say nothing about trends.

    Production on 1 Nov 2026 showed the serving model ranking USDS, PYUSD, RLUSD
    and PAXG at 0.87-0.93 and real coins at 0.05-0.64 because such rows dominated
    the rejected-candidate evidence (core/pegged_assets.py).
    """
    from core.pegged_assets import is_pegged_crypto

    if df is None or df.empty or "asset" not in df.columns:
        return df, {"applied": False, "rows_removed": 0}
    pegged = df["asset"].fillna("").astype(str).map(is_pegged_crypto)
    removed = int(pegged.sum())
    if removed == 0:
        return df, {"applied": True, "rows_removed": 0}
    kept = df[~pegged].copy()
    kept.attrs.update(df.attrs)
    return kept, {
        "applied": True,
        "rows_removed": removed,
        "assets_removed": sorted(set(df.loc[pegged, "asset"].astype(str)))[:50],
    }


async def _load_tracked_rejections(cutoff, diagnostics: dict) -> list:
    """Outcome-tracked rejected setups, newest first, in planner-proof batches.

    Production 10 Nov 2026: every retraining since 29 Sep ended
    "insufficient_total_rows" (320 of 667 rows): the shadow-evidence read timed
    out on its first batch, because the planner answered "rejected AND layer=ml
    AND tracked" with a bitmap scan of every rejected row (millions) instead of
    the tracked-rows index, and each row carried its whole JSON meta.

    Each batch is now two index-bound queries: a window of ids from
    ix_decision_log_tracked_id (index-only, newest first), then those rows by
    primary key with only the feature keys training reads. Batches stop at the
    lookback cutoff, the row cap or the time budget, and a failed batch keeps
    the rows already read.
    """
    import time
    from types import SimpleNamespace

    from db.session import get_session
    from sqlalchemy import bindparam
    from sqlalchemy import text as _sql

    max_rows = max(1000, int(os.getenv("ML_TRAIN_SHADOW_MAX_ROWS", "40000") or 40000))
    window = max(200, min(20000, int(os.getenv("ML_TRAIN_SHADOW_CHUNK_ROWS", "2000") or 2000)))
    # The whole dataset load has ML_TRAIN_DATASET_TIMEOUT_SECONDS (120); the other reads took ~70 s.
    # 11 Nov 2026: 35 s read 5 of 12 windows (1,607 rows). Rows are one per setup per
    # bar since then, so each window is mostly distinct setups; allow the full spread.
    budget = max(10.0, float(os.getenv("ML_TRAIN_SHADOW_BUDGET_SECONDS", "120") or 120))
    keys = ("score", "strategy_name", "regime", "strength", "rr_ratio", "rr_estimate", "rejection_type",
            "price_velocity_3", "price_velocity_5", "price_velocity_10", "price_acceleration_3_10", "atr_rel",
            "atr_regime", "relative_volume", "mtf_4h_trend", "mtf_1d_trend", "funding_rate", "open_interest_change",
            "asset_class_enc", "adx", "adx_value", "trend_adx", "macro", "tp_progress", "max_tp_hit", "tp_hit_count",
            "highest_tp_reached", "false_breakout", "volatility_stopout", "sl_then_tp1", "post_sl_reversal_to_tp1",
            "dxy_trend", "vix_trend", "us10y_trend", "yield_spread", "minutes_since_high_impact_news",
            "minutes_until_high_impact_news", "news_event_impact_score", "spx_trend", "btc_corr")
    feature_sql = "jsonb_build_object(" + ", ".join(f"'{k}', meta->'features'->'{k}'" for k in keys) + ")"
    ids_query = _sql(
        "SELECT id FROM decision_log WHERE meta->>'outcome_tracked_at' IS NOT NULL AND id < :before "
        "ORDER BY id DESC LIMIT :window"
    )
    rows_query = _sql(
        "SELECT id, signal_id, asset, timeframe, meta->>'direction' AS direction, meta->>'entry' AS entry, "
        "meta->>'stop_loss' AS stop_loss, meta->>'take_profit' AS take_profit, "
        "meta->>'ml_probability' AS ml_probability, meta->>'actual_outcome' AS actual_outcome, created_at, "
        f"{feature_sql} AS features FROM decision_log WHERE id = ANY(:ids) "
        "AND decision = 'rejected' AND meta->>'layer' = 'ml' ORDER BY id DESC"
    ).bindparams(bindparam("ids", expanding=False))
    rows: list = []
    seen: set = set()
    started = time.monotonic()
    diagnostics.update(batches=0, error=None, capped=False, budget_hit=False, scanned_ids=0, duplicates=0)

    _bar_seconds = {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}

    def _setup_key(r: dict) -> tuple:
        # The engine logs the same setup on every scan: one setup appeared hundreds of times,
        # the model memorised the repeats (production 10 Nov 2026: train AUC 0.92, validation
        # 0.44; with exact-entry de-duplication still 0.86 vs 0.56, because the entry drifts a
        # little between scans). One row per instrument, timeframe, side, strategy and bar.
        created = r.get("created_at")
        bar = _bar_seconds.get(str(r.get("timeframe") or "1h").lower(), 3600)
        bucket = int(created.timestamp() // bar) if hasattr(created, "timestamp") else 0
        strategy = str(((r.get("features") or {}) if isinstance(r.get("features"), dict) else {}).get("strategy_name") or "")
        return (r.get("asset"), r.get("timeframe"), r.get("direction"), strategy, bucket)

    async def _window(session, before: int) -> list[int]:
        return [int(r[0]) for r in (await asyncio.wait_for(
            session.execute(ids_query, {"before": before, "window": window}),
            timeout=_training_query_timeout())).all()]

    async def _id_at(session, created) -> int | None:
        # created_at grows with id; ~25 primary-key probes find the id at the lookback cutoff.
        lo, hi = 1, 2**31 - 1
        top = (await session.execute(_sql("SELECT MAX(id) FROM decision_log"))).scalar()
        if not top:
            return None
        hi = int(top)
        while lo < hi:
            mid = (lo + hi) // 2
            at = (await session.execute(_sql(
                "SELECT created_at FROM decision_log WHERE id >= :m ORDER BY id LIMIT 1"), {"m": mid})).scalar()
            if at is None or at >= created:
                hi = mid
            else:
                lo = mid + 1
        return lo

    try:
        async with get_session(**_training_session_kwargs("ml_training_rejections_read")) as session:
            first = await _window(session, 2**31 - 1)  # decision_log.id is int4
            floor = (await asyncio.wait_for(_id_at(session, cutoff), timeout=_training_query_timeout())
                     if cutoff is not None else 0) or 0
            await session.rollback()
    except Exception as exc:
        diagnostics["error"] = type(exc).__name__
        logger.warning("[ml_dataset] shadow batch failed after rows=0 error=%s", type(exc).__name__)
        first, floor = [], 0
    windows = max(1, int(os.getenv("ML_TRAIN_SHADOW_WINDOWS", "12") or 12))
    starts: list[int] = []
    if first:
        top = max(first) + 1
        span = max(0, top - floor)
        # Evenly spaced windows across the lookback, newest first, so training sees every period.
        starts = [top - (span * k) // windows for k in range(windows)] if span > window * windows else [top]
    diagnostics["windows"] = len(starts)
    for before in starts:
        if len(rows) >= max_rows:
            break
        if time.monotonic() - started > budget:
            diagnostics["budget_hit"] = True
            break
        try:
            async with get_session(**_training_session_kwargs("ml_training_rejections_read")) as session:
                ids = await _window(session, before)
                if not ids:
                    continue
                batch = [dict(r) for r in (await asyncio.wait_for(
                    session.execute(rows_query, {"ids": ids}),
                    timeout=_training_query_timeout())).mappings().all()]
                await session.rollback()
        except Exception as exc:  # keep what was read; training reports the partial load
            diagnostics["error"] = type(exc).__name__
            logger.warning("[ml_dataset] shadow batch failed after rows=%s error=%s", len(rows), type(exc).__name__)
            break
        diagnostics["batches"] += 1
        diagnostics["scanned_ids"] += len(ids)
        for r in batch:
            created = r.get("created_at")
            if cutoff is not None and created is not None and created < cutoff:
                continue
            key = _setup_key(r)
            if key in seen:
                diagnostics["duplicates"] += 1
                continue
            seen.add(key)
            features = r.get("features")
            if isinstance(features, str):
                try:
                    features = json.loads(features)
                except ValueError:
                    features = {}
            features = {k: v for k, v in (features or {}).items() if v is not None} if isinstance(features, dict) else {}
            rows.append(SimpleNamespace(
                id=r["id"], signal_id=r.get("signal_id"), asset=r.get("asset"), timeframe=r.get("timeframe"),
                direction=r.get("direction"), entry=_safe_float(r.get("entry")), stop_loss=_safe_float(r.get("stop_loss")),
                take_profit=r.get("take_profit"), ml_probability=_safe_float(r.get("ml_probability")),
                features=features, actual_outcome=r.get("actual_outcome"), created_at=created,
            ))
            if len(rows) >= max_rows:
                break
    diagnostics["rows"] = len(rows)
    diagnostics["capped"] = len(rows) >= max_rows
    diagnostics["seconds"] = round(time.monotonic() - started, 1)
    return rows

def _restrict_to_focused_universe(df, environment=None):
    """Train only on focused-shortlist instruments while that universe is enabled.

    The same membership source as every new-entry path (CX-ASSET-12). Disabled
    leaves the dataset untouched; an enable flag in production fails closed with
    an empty dataset, so training keeps the current model instead of learning
    from instruments the platform will not trade.
    """
    from core.focused_universe import focused_admission, focused_universe_enabled

    env = os.environ if environment is None else environment
    try:
        enabled = focused_universe_enabled(env)
    except (RuntimeError, ValueError) as exc:
        return df.iloc[0:0].copy(), {"applied": True, "status": "blocked", "reason": str(exc), "rows_removed": len(df)}
    if not enabled:
        return df, {"applied": False, "status": "disabled"}
    if df.empty or "asset" not in df.columns:
        return df, {"applied": True, "status": "empty", "rows_removed": 0}
    admitted = {asset: focused_admission(asset, env)[0] for asset in df["asset"].dropna().unique()}
    keep = df["asset"].map(lambda asset: bool(admitted.get(asset, False)))
    restricted = df[keep].copy()
    restricted.attrs.update(df.attrs)
    return restricted, {"applied": True, "status": "restricted", "rows_removed": int((~keep).sum()),
                        "instruments_kept": sorted(a for a, ok in admitted.items() if ok)}


def _govern_training_source_influence(df):
    """Bound shadow-rejected aggregate influence without discarding evidence.

    Counterfactual rejected outcomes are valuable, but their row volume can be
    orders of magnitude larger than proof-backed delivered outcomes. Preserve
    every row while scaling only the aggregate shadow-rejected sample weight so
    it cannot dominate the proof-backed evidence by an unbounded factor.
    """
    evidence = {
        "enabled": True,
        "applied": False,
        "proof_sources": ["live_delivery", "archive_proof"],
        "shadow_source": "shadow_rejected",
    }
    if df is None or len(df) == 0 or "source_type" not in df.columns:
        evidence["reason"] = "source_type_unavailable"
        return df, evidence

    governed = df.copy()
    try:
        governed.attrs.update(dict(getattr(df, "attrs", {}) or {}))
    except Exception:
        pass

    weights = (
        pd.to_numeric(
            governed.get(
                "sample_weight",
                pd.Series(1.0, index=governed.index, dtype=float),
            ),
            errors="coerce",
        )
        .fillna(1.0)
        .clip(lower=0.0)
    )
    source = governed["source_type"].fillna("").astype(str)
    proof_mask = source.isin(("live_delivery", "archive_proof"))
    shadow_mask = source.eq("shadow_rejected")

    proof_effective = float(weights.loc[proof_mask].sum())
    shadow_effective_before = float(weights.loc[shadow_mask].sum())
    proof_rows = int(proof_mask.sum())
    shadow_rows = int(shadow_mask.sum())

    try:
        max_ratio = max(
            0.0,
            float(
                os.getenv(
                    "ML_MAX_SHADOW_REJECTED_EFFECTIVE_RATIO",
                    "4.0",
                )
                or 4.0
            ),
        )
    except Exception:
        max_ratio = 4.0
    try:
        minimum_anchor = max(
            0.0,
            float(
                os.getenv(
                    "ML_SHADOW_INFLUENCE_MIN_PROOF_ANCHOR",
                    "25",
                )
                or 25
            ),
        )
    except Exception:
        minimum_anchor = 25.0

    proof_anchor = max(proof_effective, minimum_anchor)
    shadow_cap = proof_anchor * max_ratio
    scale = 1.0
    if shadow_effective_before > shadow_cap and shadow_effective_before > 0.0:
        scale = max(0.0, min(1.0, shadow_cap / shadow_effective_before))
        governed.loc[shadow_mask, "sample_weight"] = weights.loc[shadow_mask] * scale
        evidence["applied"] = True

    governed_weights = (
        pd.to_numeric(
            governed.get(
                "sample_weight",
                pd.Series(1.0, index=governed.index, dtype=float),
            ),
            errors="coerce",
        )
        .fillna(1.0)
        .clip(lower=0.0)
    )
    shadow_effective_after = float(governed_weights.loc[shadow_mask].sum())
    total_effective_after = float(governed_weights.sum())

    evidence.update(
        {
            "reason": "bounded" if evidence["applied"] else "within_limit",
            "proof_rows": proof_rows,
            "shadow_rows": shadow_rows,
            "proof_effective_weight": round(proof_effective, 6),
            "proof_anchor": round(proof_anchor, 6),
            "maximum_shadow_ratio": round(max_ratio, 6),
            "shadow_effective_weight_before": round(shadow_effective_before, 6),
            "shadow_effective_weight_after": round(shadow_effective_after, 6),
            "shadow_weight_scale": round(scale, 8),
            "total_effective_weight_after": round(total_effective_after, 6),
        }
    )
    governed.attrs["source_influence"] = dict(evidence)
    logger.info(
        "[ml_source_influence] proof_rows=%s proof_effective=%.2f "
        "shadow_rows=%s shadow_before=%.2f shadow_after=%.2f "
        "max_ratio=%.2f scale=%.6f applied=%s",
        proof_rows,
        proof_effective,
        shadow_rows,
        shadow_effective_before,
        shadow_effective_after,
        max_ratio,
        scale,
        evidence["applied"],
    )
    return governed, evidence


def engineer_features(df):
    """Build feature matrix with domain-specific features."""
    X = df.copy()

    # Deterministic categorical encoding shared with inference. Fitted
    # LabelEncoder mappings are dataset-dependent and cannot be reconstructed
    # reliably at serving time.
    from ml.features import (
        direction_to_int,
        regime_model_to_int,
        stable_category_to_int,
        strategy_model_to_int,
    )
    from ml.schema_version import get_feature_columns

    X["direction_enc"] = X["direction"].fillna("long").map(direction_to_int)
    X["regime_enc"] = X["regime"].fillna("neutral").map(regime_model_to_int)
    X["strategy_enc"] = X["strategy_name"].fillna("unknown").map(strategy_model_to_int)
    X["asset_enc"] = X["asset"].fillna("UNKNOWN").map(stable_category_to_int)
    X["timeframe_enc"] = X["timeframe"].fillna("1d").map(stable_category_to_int)

    # Domain features
    X["risk_reward_ratio"] = X["rr_ratio"].fillna(1.0)
    X["score_normalized"] = X["score"] / 100.0
    X["price_range"] = (X["take_profit"] - X["entry"]).abs() / (X["entry"] + 1e-6)
    X["risk_amount"] = (X["entry"] - X["stop_loss"]).abs() / (X["entry"] + 1e-6)
    X["spread_ratio"] = X["risk_amount"] / (X["price_range"] + 1e-6)
    X["strength_normalized"] = X["strength"] / 100.0 if X["strength"].max() > 1 else X["strength"]
    adx_series = X["adx"] if "adx" in X.columns else pd.Series(0.0, index=X.index, dtype=float)
    X["adx_normalized"] = pd.to_numeric(adx_series, errors="coerce").fillna(0.0).clip(lower=0.0, upper=100.0) / 100.0
    # FIX: Removed partial_tp_progress_norm - this feature leaks the trade outcome (whether TP was hit)
    # into training data, causing data leakage/lookahead bias and fake 100% accuracy
    # X['partial_tp_progress_norm'] = X['partial_tp_progress'].fillna(0.0) / 3.0
    X["velocity_abs_3"] = X["price_velocity_3"].abs()
    X["velocity_abs_10"] = X["price_velocity_10"].abs()
    X["atr_regime_clamped"] = X["atr_regime"].clip(lower=0.0, upper=5.0)
    X["relative_volume_clamped"] = X["relative_volume"].clip(lower=0.0, upper=10.0)

    # Score bins
    X["high_score"] = (X["score"] >= 75).astype(int)
    X["medium_score"] = ((X["score"] >= 60) & (X["score"] < 75)).astype(int)

    # Direction bias
    X["is_long"] = (X["direction"].str.lower() == "long").astype(int)

    # Feature selection for model
    # The versioned schema owns feature selection. V4 intentionally excludes
    # score_normalized/high_score/medium_score because persisted canonical
    # scores are computed after ML inference and are not semantically available
    # at the same point during live inference.
    feature_cols = get_feature_columns()
    from ml.alt_data import FEATURES as _ALT_FEATURES

    if any(col in feature_cols and col not in X.columns for col in _ALT_FEATURES):
        # Point-in-time public series (schema v5); each row sees only what was published by then.
        try:
            from ml.alt_data import fill_frame

            X = fill_frame(X)
        except Exception as alt_err:
            logger.warning("[ml_alt_data] fill failed error=%s; zeros used", type(alt_err).__name__)
        for col in _ALT_FEATURES:
            if col not in X.columns:
                X[col] = 0.0
    if any(col in feature_cols for col in ("segment_prior", "prior_edge")) and "target" in X.columns:
        # Edge model track record, point in time (earlier rows only; fit-only rows never count).
        from ml.edge_model import point_in_time_prior

        fit_only_rows = (X["source_type"].astype(str).isin(["external_replay", "user_idea"]).to_numpy()
                         if "source_type" in X.columns else None)
        X["segment_prior"], X["prior_edge"] = point_in_time_prior(X, fit_only=fit_only_rows)
    for col in ("segment_prior", "prior_edge"):
        if col in feature_cols and col not in X.columns:
            X[col] = 0.0
    from ml.regime_features import FEATURES as _REGIME_FEATURES, context_features as _context

    if any(col in feature_cols and col not in X.columns for col in _REGIME_FEATURES):
        # Context needs no candles; candle-based regime values stay 0 unless filled upstream.
        stamps = pd.to_datetime(X["created_at"], errors="coerce", utc=True) if "created_at" in X.columns else None
        rows = [_context(tf, None if stamps is None or pd.isna(ts) else ts.to_pydatetime())
                for tf, ts in zip(X["timeframe"] if "timeframe" in X.columns else [""] * len(X),
                                  stamps if stamps is not None else [None] * len(X))]
        for col in _REGIME_FEATURES:
            if col not in X.columns:
                X[col] = [r.get(col, 0.0) for r in rows]

    X_train = X[feature_cols].fillna(0.0).astype(np.float32)
    y_train = X["target"].astype(np.int32)
    sample_weights = _label_neutral_weights(X, X["sample_weight"].fillna(1.0).astype(np.float32))
    sample_weights = _share_repeated_setups(X, sample_weights)
    sample_weights = _cap_replay_weight(X, sample_weights)

    # Recency bias: exponentially emphasize recent outcomes (rolling market adaptation).
    try:
        ts = pd.to_datetime(X["created_at"], errors="coerce")
        newest = ts.max()
        if pd.notna(newest):
            age_days = (newest - ts).dt.total_seconds().fillna(0.0) / 86400.0
            half_life_days = float(os.getenv("ML_RECENCY_HALF_LIFE_DAYS", "90") or 90)
            decay = np.exp(-np.log(2.0) * (age_days / max(1.0, half_life_days)))
            recency_multiplier = 0.6 + (0.9 * decay)
            sample_weights = (sample_weights * recency_multiplier.astype(np.float32)).astype(np.float32)
    except Exception:
        pass

    timestamps = _availability_times(X)

    return X_train, y_train, feature_cols, sample_weights, timestamps


FIT_ONLY_SOURCES = ("external_replay", "user_idea")


def _label_neutral_weights(X, weights):
    """Give wins and losses the same average weight inside each source (30 Dec 2026).

    Rows were weighted partly by their own result (shadow wins 1.0 against losses 0.9, less
    again for a loss flagged as a false breakout). The edge rule compares the probability
    with a break-even rate, so that tilt inflates every estimate. Only the win/loss
    difference is removed: each source keeps its total weight and its other weighting.
    ``ML_LABEL_NEUTRAL_WEIGHTS=0`` turns it off.
    """
    if not _env_bool("ML_LABEL_NEUTRAL_WEIGHTS", True) or "target" not in X.columns:
        return weights
    out = weights.astype(np.float64).copy()
    source = X["source_type"].fillna("").astype(str) if "source_type" in X.columns else pd.Series("", index=X.index)
    for name in source.unique():
        rows = source.eq(name)
        average = float(out[rows].mean())
        for label in (0, 1):
            side = rows & X["target"].astype(int).eq(label)
            mean = float(out[side].mean()) if side.any() else 0.0
            if mean > 0 and average > 0:
                out[side] *= average / mean
    return out.astype(np.float32)


def _share_repeated_setups(X, weights):
    """One market move counts once, however many strategies logged it (30 Dec 2026).

    Exact copies are already removed, but several strategies often log the same asset, side,
    timeframe and bar. Those rows have near-identical inputs and can end differently (their
    stops differ), so the model saw one event as many lessons, some contradicting each other.
    Each group now shares one row's weight. Neighbouring bars keep full weight: weighting those
    down too made out-of-time predictions slightly worse on 120,000 replayed crypto setups.
    ``ML_SHARE_REPEATED_SETUPS=0`` turns it off.
    """
    columns = {"asset", "timeframe", "direction", "created_at"}
    if not _env_bool("ML_SHARE_REPEATED_SETUPS", True) or not columns <= set(X.columns):
        return weights
    stamps = pd.to_datetime(X["created_at"], errors="coerce", utc=True)
    seconds = X["timeframe"].astype(str).str.lower().map(
        {"1m": 60, "5m": 300, "15m": 900, "30m": 1800, "1h": 3600, "4h": 14400, "1d": 86400}).fillna(3600)
    epoch = (stamps - pd.Timestamp("1970-01-01", tz="UTC")).dt.total_seconds()
    source = X["source_type"].fillna("").astype(str) if "source_type" in X.columns else pd.Series("", index=X.index)
    fit_only = source.isin(FIT_ONLY_SOURCES)
    keys = [X["asset"].astype(str), X["timeframe"].astype(str), X["direction"].astype(str).str.lower(),
            (epoch // seconds), fit_only]
    size = weights.groupby(keys, dropna=False).transform("size").where(stamps.notna(), 1).astype(float)
    if float(size.max()) <= 1:
        return weights
    target = X["target"].astype(float) if "target" in X.columns else None
    mixed = 0
    if target is not None:
        rate = target.groupby(keys, dropna=False).transform("mean")
        mixed = int(((rate > 0) & (rate < 1) & (size > 1)).sum())
    logger.info("[ml_repeated_setups] rows=%s sharing_a_bar=%s mixed_outcome_rows=%s independent=%.0f",
                len(X), int((size > 1).sum()), mixed, float((1.0 / size).sum()))
    return (weights / size).astype(np.float32)


def _cap_replay_weight(X, weights):
    """Public-history rows may not outweigh the bot's own setups (30 Dec 2026).

    Shadow rows are scaled down (to 0.08 each on 29 Dec) while replay rows kept 0.25, so
    9,900 replay rows carried about four fifths of the fit. Their total is now at most
    ``ML_EXTERNAL_REPLAY_MAX_WEIGHT_RATIO`` (1.0) times the bot's own.
    """
    if "source_type" not in X.columns:
        return weights
    ratio = max(0.0, float(os.getenv("ML_EXTERNAL_REPLAY_MAX_WEIGHT_RATIO", "1.0") or 1.0))
    replay = X["source_type"].astype(str).eq("external_replay")
    own, extra = float(weights[~replay].sum()), float(weights[replay].sum())
    if own <= 0 or extra <= own * ratio:
        return weights
    out = weights.copy()
    out[replay] = (out[replay] * (own * ratio / extra)).astype(np.float32)
    logger.info("[ml_replay_weight] own=%.1f replay_before=%.1f replay_after=%.1f", own, extra, own * ratio)
    return out


def _availability_times(X):
    """When each row may be used for training (10 Dec 2026, overfitting/leakage audit).

    The bot's own rows keep ``created_at`` (they are split chronologically with an embargo).
    Fit-only rows carry the time their *label* became known (``label_end_at``, replay rows):
    a public-history setup opened two days before a validation window but resolved inside it
    shares that window's price moves, so it must count as available only once resolved. The
    split, the fit-only purge in ``train_model`` and every walk-forward fold read these times.
    Fit-only rows without a known resolution time keep ``created_at``.
    """
    created = pd.to_datetime(X["created_at"], errors="coerce")
    if "label_end_at" not in X.columns or "source_type" not in X.columns:
        return created
    ends = pd.to_datetime(X["label_end_at"], errors="coerce")
    fit_only = X["source_type"].astype(str).isin(FIT_ONLY_SOURCES) & ends.notna()
    return created.where(~fit_only, ends)


async def load_training_data_sync(lookback_days: int = 90):
    """Backward-compatible alias for the async training data loader."""
    return await load_training_data(lookback_days)


def _feature_distribution_baseline(
    frame: pd.DataFrame,
    feature_cols: list[str],
    *,
    max_points: int = 128,
) -> dict[str, list[float]]:
    """Create a deterministic bounded baseline for production PSI monitoring."""
    points = max(20, min(512, int(max_points or 128)))
    result: dict[str, list[float]] = {}
    quantiles = np.linspace(0.0, 1.0, points)
    for feature in feature_cols:
        try:
            values = pd.to_numeric(frame[feature], errors="coerce").replace([np.inf, -np.inf], np.nan).dropna()
            if len(values) < 20:
                continue
            sampled = np.quantile(values.to_numpy(dtype=float), quantiles)
            result[str(feature)] = [float(value) for value in sampled if np.isfinite(value)]
        except Exception:
            continue
    return result


def _expected_calibration_error(probabilities, labels, bins: int = 10) -> float:
    probs = np.asarray(probabilities, dtype=float)
    truth = np.asarray(labels, dtype=float)
    if len(probs) == 0:
        return 1.0
    edges = np.linspace(0.0, 1.0, max(2, int(bins)) + 1)
    ece = 0.0
    for idx in range(len(edges) - 1):
        left, right = edges[idx], edges[idx + 1]
        mask = (probs >= left) & ((probs < right) if idx < len(edges) - 2 else (probs <= right))
        count = int(mask.sum())
        if count <= 0:
            continue
        confidence = float(probs[mask].mean())
        accuracy = float(truth[mask].mean())
        ece += (count / len(probs)) * abs(confidence - accuracy)
    return float(ece)


def _platt_features(probabilities):
    probs = np.clip(np.asarray(probabilities, dtype=float), 1e-6, 1.0 - 1e-6)
    return np.log(probs / (1.0 - probs)).reshape(-1, 1)


def _fit_platt_calibrator(probabilities, labels):
    model = LogisticRegression(
        solver="lbfgs",
        C=1000.0,
        max_iter=1000,
        random_state=42,
    )
    model.fit(_platt_features(probabilities), np.asarray(labels, dtype=int))
    return model


def _calibrator_score(probabilities, labels) -> tuple[float, float]:
    probs = np.asarray(probabilities, dtype=float)
    truth = np.asarray(labels, dtype=float)
    brier = float(np.mean((probs - truth) ** 2)) if len(probs) else 1.0
    ece = _expected_calibration_error(probs, truth)
    return ece, brier


def _select_probability_calibrator(calibration_probabilities, calibration_labels):
    """Select isotonic vs Platt without consulting the final validation window.

    The calibration-fit window is split chronologically into an inner fit and
    inner selection slice. Candidate calibrators are fitted only on the inner
    fit rows and ranked on the later selection rows by ECE, then Brier score.
    The selected method is subsequently refitted on the full calibration-fit
    window before it is evaluated once on the untouched final validation set.
    """
    probs = np.asarray(calibration_probabilities, dtype=float)
    labels = np.asarray(calibration_labels, dtype=int)
    n = len(probs)
    if n < 40 or len(np.unique(labels)) < 2:
        return "isotonic", {"selection_rows": 0, "selection_ece": None, "selection_brier": None}

    split = max(20, min(n - 20, int(n * 0.70)))
    fit_probs, select_probs = probs[:split], probs[split:]
    fit_labels, select_labels = labels[:split], labels[split:]
    if len(np.unique(fit_labels)) < 2 or len(np.unique(select_labels)) < 2:
        return "isotonic", {"selection_rows": int(len(select_labels)), "selection_ece": None, "selection_brier": None}

    candidates: dict[str, tuple[float, float]] = {}
    try:
        iso = IsotonicRegression(out_of_bounds="clip")
        iso.fit(fit_probs, fit_labels)
        candidates["isotonic"] = _calibrator_score(iso.predict(select_probs), select_labels)
    except Exception as exc:
        logger.warning("Isotonic calibration selection failed: %s", exc)

    try:
        platt = _fit_platt_calibrator(fit_probs, fit_labels)
        platt_pred = platt.predict_proba(_platt_features(select_probs))[:, 1]
        candidates["platt"] = _calibrator_score(platt_pred, select_labels)
    except Exception as exc:
        logger.warning("Platt calibration selection failed: %s", exc)

    if not candidates:
        return "isotonic", {"selection_rows": int(len(select_labels)), "selection_ece": None, "selection_brier": None}

    kind, (ece, brier) = min(candidates.items(), key=lambda item: (item[1][0], item[1][1], item[0]))
    logger.info(
        "[ml_calibration_selector] selected=%s selection_rows=%s ece=%.6f brier=%.6f candidates=%s",
        kind,
        len(select_labels),
        ece,
        brier,
        {name: {"ece": vals[0], "brier": vals[1]} for name, vals in candidates.items()},
    )
    return kind, {
        "selection_rows": int(len(select_labels)),
        "selection_ece": float(ece),
        "selection_brier": float(brier),
    }


def _fit_selected_calibration_curve(kind: str, probabilities, labels):
    probs = np.asarray(probabilities, dtype=float)
    truth = np.asarray(labels, dtype=int)
    if kind == "platt":
        calibrator = _fit_platt_calibrator(probs, truth)
        xs = np.linspace(0.0, 1.0, 257, dtype=float)
        ys = calibrator.predict_proba(_platt_features(xs))[:, 1]
        return [float(x) for x in xs], [float(y) for y in ys]
    calibrator = IsotonicRegression(out_of_bounds="clip")
    calibrator.fit(probs, truth)
    return (
        [float(x) for x in getattr(calibrator, "X_thresholds_", [])],
        [float(y) for y in getattr(calibrator, "y_thresholds_", [])],
    )


def _embargoed_windows(idx_tr, idx_cal, idx_te, timestamps, embargo_hours: float, *,
                       minimum_fit: int, minimum_calibration: int):
    """Fit / calibration / validation windows separated by ``embargo_hours`` gaps.

    Validation keeps its newest rows; calibration takes the same number of rows it
    had, from before the first gap; model fit is everything before the second gap.
    Raises when the minimums cannot be met (never an unpurged fallback).
    """
    ts_all = pd.to_datetime(pd.Series(np.asarray(timestamps)), errors="coerce")
    ts_all = ts_all.fillna(pd.Timestamp(now_utc_naive()))
    gap = np.timedelta64(pd.Timedelta(hours=embargo_hours))
    ordered = np.concatenate([np.asarray(idx_tr, dtype=int), np.asarray(idx_cal, dtype=int),
                              np.asarray(idx_te, dtype=int)])
    times = ts_all.iloc[ordered].to_numpy()
    n_val, n_cal = len(idx_te), len(idx_cal)
    te = ordered[-n_val:]
    te_start = times[-n_val:].min()
    earlier, earlier_times = ordered[:-n_val], times[:-n_val]
    before_te = earlier[earlier_times <= te_start - gap]
    cal = before_te[-n_cal:] if len(before_te) > n_cal else before_te
    cal_start = ts_all.iloc[cal].to_numpy().min() if len(cal) else te_start
    tr = before_te[:-len(cal)] if len(cal) else before_te
    if len(tr):
        tr = tr[ts_all.iloc[tr].to_numpy() <= cal_start - gap]
    if len(tr) < minimum_fit or len(cal) < minimum_calibration:
        raise ValueError(
            f"insufficient_rows_after_embargo: fit={len(tr)} calibration={len(cal)} validation={len(te)} "
            f"(minimums {minimum_fit}/{minimum_calibration}); refusing an unpurged split"
        )
    logger.info("[ml_temporal_split] embargo_hours=%s purged=%s fit=%s calibration=%s validation=%s",
                embargo_hours, len(ordered) - len(tr) - len(cal) - len(te), len(tr), len(cal), len(te))
    return tr, cal, te



def unit_mean_weights(weights):
    """Rescale fit weights to mean 1 (21 Dec 2026).

    XGBoost's ``gamma`` and ``min_child_weight`` are absolute amounts of loss and hessian, so
    they assume weights near 1. Production weights are mostly below 1 (shadow ~0.54, archive
    0.25, paper ~0.35, times recency), which shrank every split's gain: the 21 Dec crypto and FX
    class models made no split at all (validation AUC exactly 0.5, gap 0.0). Only relative
    weights carry information, so the rescale keeps them and restores the intended strength of
    the regularisers. ``ML_NORMALIZE_SAMPLE_WEIGHTS=0`` turns it off.
    """
    if weights is None or not _env_bool("ML_NORMALIZE_SAMPLE_WEIGHTS", True):
        return weights
    w = np.asarray(weights, dtype=np.float64)
    mean = float(w.mean()) if w.size else 0.0
    if not np.isfinite(mean) or mean <= 0:
        return weights
    return (w / mean).astype(np.float32)


def _walk_forward_metrics(X_all, y_all, ordered_idx, timestamps, weights, *, params: dict, trees: int,
                          embargo_hours: float, folds: int = 3) -> dict[str, Any]:
    """Purged walk-forward stability check (11 Nov 2026).

    A single validation window swung AUC from 0.37 to 0.68 between runs. Each fold
    trains on everything before a cut (minus the embargo) and tests on the next 10 %
    of the bot's own rows; the promotion gate then needs the folds on average, not
    one lucky window.
    """
    import numpy as np
    import pandas as pd
    import xgboost as xgb
    from sklearn.metrics import roc_auc_score

    from ml.metrics import expected_r_utility

    out: dict[str, Any] = {"folds": []}
    n = len(ordered_idx)
    if n < 400 or timestamps is None:
        return out
    ts = pd.to_datetime(pd.Series(np.asarray(timestamps)), errors="coerce")
    gap = pd.Timedelta(hours=max(0.0, float(embargo_hours)))
    cuts = np.linspace(0.55, 0.80, folds)
    for cut in cuts:
        start, stop = int(n * cut), min(n, int(n * (cut + 0.10)))
        test = ordered_idx[start:stop]
        if len(test) < 60:
            continue
        test_start = ts.iloc[test].min()
        train = ordered_idx[:start]
        train = train[(ts.iloc[train] <= test_start - gap).to_numpy()]
        y_tr, y_te = y_all.iloc[train], y_all.iloc[test]
        if len(train) < 200 or len(set(y_tr.tolist())) < 2 or len(set(y_te.tolist())) < 2:
            continue
        model = xgb.XGBClassifier(**{**params, "n_estimators": max(10, int(trees)), "early_stopping_rounds": None})
        model.fit(X_all.iloc[train], y_tr,
                  sample_weight=None if weights is None else unit_mean_weights(np.asarray(weights)[train]))
        proba = model.predict_proba(X_all.iloc[test])[:, 1]
        threshold = float(np.quantile(proba, 0.7))  # the model's top 30 % of setups
        win_r = _tp1_win_r(X_all.iloc[test])
        er = expected_r_utility(y_te.tolist(), proba.tolist(), decision_threshold=threshold,
                                win_r=None if win_r is None else list(win_r))["expected_r"]
        out["folds"].append({"train": int(len(train)), "test": int(len(test)),
                             "auc": round(float(roc_auc_score(y_te, proba)), 4), "expected_r_top30": er})
    if out["folds"]:
        aucs = [f["auc"] for f in out["folds"]]
        ers = [f["expected_r_top30"] for f in out["folds"]]
        out.update(mean_auc=round(float(np.mean(aucs)), 4), min_auc=round(float(np.min(aucs)), 4),
                   mean_expected_r=round(float(np.mean(ers)), 4))
    return out


def _temporal_three_way_indices(
    row_count: int,
    *,
    ordered_indices=None,
    train_ratio: float = 0.70,
    calibration_ratio: float = 0.15,
    minimum_train_rows: int = 1,
    minimum_calibration_rows: int = 1,
    minimum_validation_rows: int = 1,
):
    """Return non-overlapping chronological fit/calibration/validation indices.

    Ratio behavior remains the default. When a caller supplies evidence floors
    and the dataset is large enough, rows are reallocated from the oldest
    model-fit window first so the newest untouched validation window can meet
    its minimum without leaking future labels into fit/calibration.
    """
    n = int(row_count)
    if n < 3:
        raise ValueError("At least three rows are required for a three-way split")
    ordered = np.asarray(
        ordered_indices if ordered_indices is not None else np.arange(n),
        dtype=int,
    )
    if len(ordered) != n:
        raise ValueError("ordered_indices length must match row_count")
    train_ratio = min(0.85, max(0.55, float(train_ratio)))
    calibration_ratio = min(0.30, max(0.05, float(calibration_ratio)))

    train_count = min(n - 2, max(1, int(n * train_ratio)))
    calibration_end = min(
        n - 1,
        max(train_count + 1, int(n * (train_ratio + calibration_ratio))),
    )
    calibration_count = max(1, calibration_end - train_count)
    validation_count = max(1, n - train_count - calibration_count)

    min_train = max(1, int(minimum_train_rows or 1))
    min_cal = max(1, int(minimum_calibration_rows or 1))
    min_val = max(1, int(minimum_validation_rows or 1))
    if n >= min_train + min_cal + min_val:
        # Keep every configured floor when capacity permits. Allocate contiguous
        # windows only; neither fit nor calibration can see validation labels.
        calibration_count = max(min_cal, min(calibration_count, n - min_train - min_val))
        validation_count = max(min_val, min(validation_count, n - min_train - calibration_count))
        train_count = n - calibration_count - validation_count

    train_end = train_count
    calibration_end = train_count + calibration_count
    return (
        ordered[:train_end],
        ordered[train_end:calibration_end],
        ordered[calibration_end:],
    )


def _class_balance_scale(y_values, sample_weights=None) -> float:
    """Return a bounded positive-class boost for imbalanced model-fit rows.

    The boost is derived only from the model-fit window. Existing per-row
    provenance/outcome weights remain authoritative; this multiplier prevents a
    high raw accuracy from being achieved by almost always predicting the
    dominant negative class.
    """
    if not _env_bool("ML_CLASS_BALANCE_ENABLED", True):
        return 1.0
    y = np.asarray(y_values, dtype=int)
    if y.size == 0 or len(np.unique(y)) < 2:
        return 1.0
    if sample_weights is None:
        weights = np.ones(y.shape[0], dtype=float)
    else:
        weights = np.asarray(sample_weights, dtype=float)
        if weights.shape[0] != y.shape[0]:
            weights = np.ones(y.shape[0], dtype=float)
        weights = np.where(np.isfinite(weights) & (weights > 0), weights, 1.0)
    positive_mass = float(weights[y == 1].sum())
    negative_mass = float(weights[y == 0].sum())
    if positive_mass <= 0 or negative_mass <= 0:
        return 1.0

    # Square-root balancing is deliberately gentler than the raw class ratio,
    # reducing majority collapse without turning rare positives into an
    # over-weighted objective.
    raw_scale = math.sqrt(negative_mass / positive_mass)
    try:
        minimum = max(1.0, float(os.getenv("ML_CLASS_BALANCE_MIN_SCALE", "1.0") or 1.0))
    except Exception:
        minimum = 1.0
    try:
        maximum = max(minimum, float(os.getenv("ML_CLASS_BALANCE_MAX_SCALE", "4.0") or 4.0))
    except Exception:
        maximum = 4.0
    return float(max(minimum, min(maximum, raw_scale)))


EXPECTED_R_BASIS_TP1 = "tp1_geometry"
EXPECTED_R_BASIS_FIXED = "fixed_2r"


def _tp1_win_r(features):
    """Each row's TP1 reward/risk, from the price_range and risk_amount features.

    Wins are TP1 hits, so a win is worth TP1's own R, not a fixed 2R (10 Nov
    2026). Rows without usable geometry (missing target parses to
    price_range ~= 1.0, zero risk, absurd R) fall back to ML_DEFAULT_WIN_R.
    Returns None when disabled (ML_PAYOFF_AWARE_EXPECTANCY=false) or when the
    columns are absent, which keeps the legacy fixed-2R behaviour.
    """
    if not _env_bool("ML_PAYOFF_AWARE_EXPECTANCY", True):
        return None
    try:
        reward = pd.to_numeric(features["price_range"], errors="coerce").to_numpy(dtype=float)
        risk = pd.to_numeric(features["risk_amount"], errors="coerce").to_numpy(dtype=float)
    except (KeyError, TypeError, AttributeError):
        return None
    try:
        fallback = float(os.getenv("ML_DEFAULT_WIN_R", "2.0") or 2.0)
    except (TypeError, ValueError):
        fallback = 2.0
    with np.errstate(divide="ignore", invalid="ignore"):
        ratio = np.where(risk > 1e-9, reward / risk, np.nan)
    usable = np.isfinite(ratio) & (reward > 0.0) & (reward < 0.9) & (ratio >= 0.2) & (ratio <= 10.0)
    return np.where(usable, ratio, fallback).astype(float)


def _select_classification_threshold(y_true, probabilities, win_r=None) -> float:
    """Choose an out-of-sample trading-utility cutoff on calibration rows only.

    The old selector maximized balanced accuracy and could choose a very low
    threshold with strong recall but negative 2R/-1R expectancy. This selector
    keeps minimum recall/coverage safeguards, then prefers positive expected-R
    utility and balanced accuracy. The untouched validation window remains
    completely unseen until after the threshold is frozen.
    """
    if not _env_bool("ML_CLASSIFICATION_THRESHOLD_TUNING_ENABLED", True):
        return 0.5
    y = np.asarray(y_true, dtype=int)
    proba = np.asarray(probabilities, dtype=float)
    if y.size < 20 or y.size != proba.size or len(np.unique(y)) < 2:
        return 0.5
    proba = np.clip(proba, 0.0, 1.0)
    try:
        lower = max(0.05, min(0.45, float(os.getenv("ML_CLASSIFICATION_THRESHOLD_MIN", "0.15") or 0.15)))
    except Exception:
        lower = 0.15
    try:
        upper = min(0.95, max(0.50, float(os.getenv("ML_CLASSIFICATION_THRESHOLD_MAX", "0.85") or 0.85)))
    except Exception:
        upper = 0.85
    if upper <= lower:
        return 0.5

    min_recall = max(
        0.05,
        min(0.95, float(os.getenv("ML_THRESHOLD_MIN_POSITIVE_RECALL", "0.20") or 0.20)),
    )
    min_coverage = max(
        0.005,
        min(0.50, float(os.getenv("ML_THRESHOLD_MIN_POSITIVE_COVERAGE", "0.03") or 0.03)),
    )
    min_selected = max(
        5,
        int(os.getenv("ML_THRESHOLD_MIN_SELECTED_ROWS", "20") or 20),
    )

    best_threshold = 0.5
    best_key = None
    fallback_threshold = 0.5
    fallback_key = (-1.0, -1.0, -1.0, -1.0)
    total_positives = max(1, int((y == 1).sum()))
    payoff = None
    if win_r is not None:
        payoff = np.asarray(win_r, dtype=float)
        if payoff.size != y.size:
            payoff = None

    for threshold in np.linspace(lower, upper, 71):
        pred = (proba >= float(threshold)).astype(int)
        tp = int(((pred == 1) & (y == 1)).sum())
        tn = int(((pred == 0) & (y == 0)).sum())
        fp = int(((pred == 1) & (y == 0)).sum())
        fn = int(((pred == 0) & (y == 1)).sum())
        selected = tp + fp
        if selected <= 0:
            continue

        recall = tp / max(1, tp + fn)
        specificity = tn / max(1, tn + fp)
        precision = tp / max(1, selected)
        balanced = 0.5 * (recall + specificity)
        coverage = selected / max(1, len(y))
        # Same utility contract as ml.metrics: a losing selection is -1R and a
        # winning one pays its own TP1 R (legacy +2R when geometry is absent).
        if payoff is not None:
            won = (pred == 1) & (y == 1)
            expected_r = (float(payoff[won].sum()) - fp) / max(1, selected)
        else:
            expected_r = ((2.0 * tp) - fp) / max(1, selected)
        recall_capture = tp / total_positives

        fallback = (balanced, recall, precision, -abs(float(threshold) - 0.5))
        if fallback > fallback_key:
            fallback_key = fallback
            fallback_threshold = float(threshold)

        if (
            selected < min_selected
            or coverage < min_coverage
            or recall < min_recall
            or recall_capture < min_recall
            or expected_r <= 0.0
        ):
            continue

        # Prefer expectancy first, then broad enough coverage and balanced
        # discrimination. This avoids a tiny high-precision slice winning merely
        # because it selected one or two positives.
        key = (
            expected_r,
            min(coverage, 0.50),
            balanced,
            recall,
            precision,
            -abs(float(threshold) - 0.5),
        )
        if best_key is None or key > best_key:
            best_key = key
            best_threshold = float(threshold)

    return float(best_threshold if best_key is not None else fallback_threshold)


def train_model(X_train, y_train, feature_cols, sample_weights=None, timestamps=None, fit_only_mask=None):
    """Train and calibrate an XGBoost classifier without validation leakage.

    Rows are ordered chronologically and split into three non-overlapping
    windows:

    * model-fit window (oldest rows)
    * calibration-fit window
    * untouched validation window (newest rows)

    The previous implementation fitted isotonic calibration and measured its
    quality on the same holdout rows.  That made Brier/ECE metrics optimistic
    and could incorrectly qualify a model for public probability display or
    live execution.  Calibration evidence is now always measured out of sample.
    """
    logger.info("Training XGBoost model...")

    # Time-series split: model fit -> calibration fit -> untouched validation.
    n = len(X_train)
    if n < 20:
        raise ValueError("Insufficient rows for time-series training")
    idx = np.arange(n)
    if timestamps is not None:
        ts = pd.to_datetime(timestamps, errors="coerce")
        ts_filled = ts.fillna(pd.Timestamp(now_utc_naive()))
        idx = np.argsort(ts_filled.values, kind="stable")
    # Rows marked fit-only (external replay, 8 Nov 2026) join the model-fit
    # window only. The chronological split runs over the bot's own rows, so
    # calibration, validation and every promotion gate use only those.
    fit_only_idx = np.array([], dtype=int)
    if fit_only_mask is not None:
        flags = np.asarray(fit_only_mask, dtype=bool)
        if len(flags) == n and flags.any():
            fit_only_idx = idx[flags[idx]]
            idx = idx[~flags[idx]]
            n = len(idx)
            if n < 20:
                raise ValueError("Insufficient rows for time-series training")

    train_ratio = min(0.85, max(0.55, float(os.getenv("ML_MODEL_FIT_RATIO", "0.70") or 0.70)))
    calibration_ratio = min(
        0.30,
        max(0.05, float(os.getenv("ML_CALIBRATION_FIT_RATIO", "0.15") or 0.15)),
    )
    calibration_min_rows = max(
        20,
        int(os.getenv("ML_MIN_CALIBRATION_VALIDATION_ROWS", "100") or 100),
    )
    minimum_calibration_fit_rows = max(
        20,
        int(os.getenv("ML_MIN_CALIBRATION_FIT_ROWS", "30") or 30),
    )
    minimum_model_fit_rows = max(
        50,
        int(os.getenv("ML_MIN_MODEL_FIT_ROWS", "50") or 50),
    )
    idx_tr, idx_cal, idx_te = _temporal_three_way_indices(
        n,
        ordered_indices=idx,
        train_ratio=train_ratio,
        calibration_ratio=calibration_ratio,
        minimum_train_rows=minimum_model_fit_rows,
        minimum_calibration_rows=minimum_calibration_fit_rows,
        minimum_validation_rows=calibration_min_rows,
    )
    # Purge (embargo) rows just before each split boundary (10 Nov 2026): the engine re-logs the
    # same market setup across consecutive scans, so neighbours of the boundary leak across it.
    # 11 Nov 2026: purging after a ratio split emptied the calibration window when rows cluster
    # in recent days (279 of 437 purged; early stopping then kept one tree), and when that broke a
    # minimum the old code silently kept the UNPURGED split (the 09:06 run's AUC 0.855 included
    # that leak). The windows are now carved around the gaps: validation = newest rows, then a
    # gap, calibration = the next rows, then a gap, model fit = the rest. Too few rows for that
    # fails the run instead of training on a leaky split.
    embargo_hours = max(0.0, float(os.getenv("ML_SPLIT_EMBARGO_HOURS", "24") or 24))
    if embargo_hours > 0 and timestamps is not None and len(idx_cal) and len(idx_te):
        idx_tr, idx_cal, idx_te = _embargoed_windows(
            idx_tr, idx_cal, idx_te, timestamps, embargo_hours,
            minimum_fit=minimum_model_fit_rows, minimum_calibration=minimum_calibration_fit_rows,
        )
    fit_only_purged = 0
    if len(fit_only_idx) and timestamps is not None and (len(idx_cal) or len(idx_te)):
        # Leakage purge (10 Dec 2026): a fit-only row joins the model fit only if its label was
        # known at least the embargo before the first calibration/validation row. Before this the
        # only guard was replay's own boundary (a fixed share of the bot's rows), which the
        # embargoed calibration window can start before, and it ignored how long trades ran.
        ts_avail = pd.to_datetime(pd.Series(np.asarray(timestamps)), errors="coerce")
        held_out = np.concatenate([np.asarray(idx_cal, dtype=int), np.asarray(idx_te, dtype=int)])
        first_held_out = ts_avail.iloc[held_out].min()
        if pd.notna(first_held_out):
            line = first_held_out - pd.Timedelta(hours=embargo_hours)
            keep = (ts_avail.iloc[fit_only_idx] <= line).to_numpy()
            fit_only_purged = int((~keep).sum())
            fit_only_idx = fit_only_idx[keep]
            if fit_only_purged:
                logger.info("[ml_temporal_split] fit_only_purged=%s (label known after %s)",
                            fit_only_purged, line)
    own_tr = np.asarray(idx_tr, dtype=int)
    if len(fit_only_idx):
        idx_tr = np.concatenate([fit_only_idx, idx_tr])
    logger.info(
        "[ml_temporal_split] total=%s train=%s calibration=%s validation=%s "
        "required_validation=%s",
        n,
        len(idx_tr),
        len(idx_cal),
        len(idx_te),
        calibration_min_rows,
    )

    X_tr, X_cal, X_te = X_train.iloc[idx_tr], X_train.iloc[idx_cal], X_train.iloc[idx_te]
    y_tr, y_cal, y_te = y_train.iloc[idx_tr], y_train.iloc[idx_cal], y_train.iloc[idx_te]
    if len(np.unique(y_tr)) < 2:
        raise ValueError("Model-fit window must contain both outcome classes")
    w_tr = None
    if sample_weights is not None:
        w_tr = unit_mean_weights(np.asarray(sample_weights.iloc[idx_tr], dtype=np.float32))

    # Train model with a bounded minority-class correction computed only from
    # the model-fit window. This complements, rather than replaces, provenance
    # and outcome sample weights.
    class_balance_scale = _class_balance_scale(y_tr, w_tr)
    # Overfitting controls (owner request, 10 Nov 2026): the old fixed 100-tree,
    # depth-5, lr-0.1 model had no regularisation, no minimum leaf weight and no
    # early stopping. Shallower, regularised trees; up to ML_XGB_MAX_TREES with
    # early stopping on the calibration window (the validation window stays
    # untouched); and the train/validation AUC gap gates promotion below.
    can_stop_early = len(np.unique(y_cal)) >= 2 and len(y_cal) >= 20
    # Small fit windows overfit most (production 10 Nov 2026: 1,648 rows, 119 depth-4 trees,
    # train AUC 0.95 vs validation 0.72). Below ML_XGB_SMALL_DATA_ROWS (4,000) the trees are
    # shallower with larger leaves and stronger penalties; explicit settings still win.
    small = len(X_tr) < int(os.getenv("ML_XGB_SMALL_DATA_ROWS", "4000") or 4000)
    # Edge models (15 Nov 2026): the decision compares the probability with each setup's
    # break-even rate, so the probability must be honest. Up-weighting winners
    # (scale_pos_weight ~2.8) inflated every probability: the production run took losing
    # trades (edge walk-forward -0.08R) and calibrated badly (ECE 0.144). The independent
    # search's configuration, chosen on the first 85 % of history and confirmed on the
    # untouched last 15 %, is depth 2, leaf weight 60, 150 trees, no class weighting:
    # +0.38R mean over the gate's 7 folds (5 of 7 positive) on the same data.
    edge_rule = "segment_prior" in feature_cols and str(os.getenv("ML_DECISION_RULE", "edge")).lower() == "edge"
    if edge_rule:
        class_balance_scale = 1.0
        can_stop_early = False
    model = xgb.XGBClassifier(
        n_estimators=int(os.getenv("ML_EDGE_TREES", "150") or 150) if edge_rule
        else int(os.getenv("ML_XGB_MAX_TREES", "400") or 400),
        max_depth=int(os.getenv("ML_EDGE_MAX_DEPTH", "2") or 2) if edge_rule
        else int(os.getenv("ML_XGB_MAX_DEPTH", "3" if small else "4") or 4),
        learning_rate=float(os.getenv("ML_XGB_LEARNING_RATE", "0.05") or 0.05),
        min_child_weight=float(os.getenv("ML_EDGE_MIN_CHILD_WEIGHT", "60") or 60) if edge_rule
        else float(os.getenv("ML_XGB_MIN_CHILD_WEIGHT", "15" if small else "5") or 5),
        gamma=0.5 if edge_rule else float(os.getenv("ML_XGB_GAMMA", "1.0" if small else "0.5") or 0.5),
        reg_lambda=4.0 if edge_rule else float(os.getenv("ML_XGB_REG_LAMBDA", "6.0" if small else "2.0") or 2.0),
        reg_alpha=0.0 if edge_rule else float(os.getenv("ML_XGB_REG_ALPHA", "0.1") or 0.1),
        subsample=0.8,
        colsample_bytree=0.7,
        objective="binary:logistic",
        eval_metric="logloss",
        early_stopping_rounds=(int(os.getenv("ML_XGB_EARLY_STOPPING_ROUNDS", "30") or 30) if can_stop_early else None),
        scale_pos_weight=class_balance_scale,
        random_state=42,
        verbosity=1,
    )
    logger.info(
        "[ml_class_balance] positive_scale=%.4f train_positive=%s train_negative=%s",
        class_balance_scale,
        int((np.asarray(y_tr) == 1).sum()),
        int((np.asarray(y_tr) == 0).sum()),
    )
    if can_stop_early:
        model.fit(X_tr, y_tr, sample_weight=w_tr, eval_set=[(X_cal, y_cal)], verbose=False)
    else:
        model.fit(X_tr, y_tr, sample_weight=w_tr)
    best_iteration = getattr(model, "best_iteration", None)
    try:
        walk_forward = _walk_forward_metrics(
            X_train, y_train, np.asarray(idx), timestamps, sample_weights,
            params={k: v for k, v in model.get_params().items() if k not in {"n_estimators", "early_stopping_rounds"}},
            trees=(best_iteration + 1) if best_iteration is not None else 100,
            embargo_hours=float(os.getenv("ML_SPLIT_EMBARGO_HOURS", "24") or 24),
            folds=max(2, int(os.getenv("ML_WALK_FORWARD_FOLDS", "3") or 3)),
        )
        if walk_forward.get("folds"):
            logger.info("[ml_walk_forward] %s", walk_forward)
    except Exception as wf_err:
        walk_forward = {"error": type(wf_err).__name__}
    edge_walk_forward: dict[str, Any] = {}
    if "segment_prior" in feature_cols and str(os.getenv("ML_DECISION_RULE", "edge")).lower() == "edge":
        try:
            from ml.edge_model import walk_forward_edge

            edge_walk_forward = walk_forward_edge(
                X_train, y_train, np.asarray(idx), timestamps,
                params={k: v for k, v in model.get_params().items() if k not in {"n_estimators", "early_stopping_rounds"}},
                trees=int(os.getenv("ML_EDGE_TREES", "150") or 150) if edge_rule
                else max(30, (best_iteration + 1) if best_iteration is not None else 60),
                blend=float(os.getenv("ML_EDGE_PRIOR_BLEND", "0.3") or 0.3),
                embargo_hours=float(os.getenv("ML_SPLIT_EMBARGO_HOURS", "24") or 24),
                # Score the model as shipped: weighted, with point-in-time fit-only rows.
                fit_only_idx=fit_only_idx if _env_bool("ML_EDGE_WF_AS_SHIPPED", True) else None,
                sample_weights=(np.asarray(sample_weights, dtype=float)
                                if sample_weights is not None and _env_bool("ML_EDGE_WF_AS_SHIPPED", True)
                                else None),
            )
            logger.info("[ml_edge_walk_forward] %s", edge_walk_forward)
        except Exception as edge_err:
            edge_walk_forward = {"error": type(edge_err).__name__}

    # Choose the classification diagnostic threshold from calibration-fit rows
    # only, then evaluate that frozen threshold on the untouched validation
    # window. Probability calibration remains separately measured below.
    y_proba = model.predict_proba(X_te)[:, 1]
    calibration_fit_proba = model.predict_proba(X_cal)[:, 1]
    calibration_win_r = _tp1_win_r(X_cal)
    validation_win_r = _tp1_win_r(X_te)
    expected_r_basis = EXPECTED_R_BASIS_TP1 if validation_win_r is not None else EXPECTED_R_BASIS_FIXED
    classification_threshold = _select_classification_threshold(y_cal, calibration_fit_proba, win_r=calibration_win_r)
    y_pred = (np.asarray(y_proba, dtype=float) >= classification_threshold).astype(int)
    logger.info(
        "[ml_classification_threshold] selected=%.4f calibration_rows=%s",
        classification_threshold,
        len(y_cal),
    )

    calibration_x: list[float] = []
    calibration_y: list[float] = []
    calibration_kind = "none"
    calibration_selection = {
        "selection_rows": 0,
        "selection_ece": None,
        "selection_brier": None,
    }
    calibrated_proba = np.asarray(y_proba, dtype=float)
    try:
        if len(np.unique(calibration_fit_proba)) >= 2 and len(np.unique(y_cal)) >= 2:
            calibration_kind, calibration_selection = _select_probability_calibrator(
                calibration_fit_proba,
                y_cal,
            )
            calibration_x, calibration_y = _fit_selected_calibration_curve(
                calibration_kind,
                calibration_fit_proba,
                y_cal,
            )
            if calibration_x and calibration_y:
                calibrated_proba = np.asarray(
                    np.interp(
                        np.asarray(y_proba, dtype=float),
                        np.asarray(calibration_x, dtype=float),
                        np.asarray(calibration_y, dtype=float),
                        left=float(calibration_y[0]),
                        right=float(calibration_y[-1]),
                    ),
                    dtype=float,
                )
            else:
                calibration_kind = "none"
    except Exception as exc:
        calibration_kind = "none"
        calibration_x = []
        calibration_y = []
        logger.warning("Calibration fitting skipped: %s", exc)

    acc = accuracy_score(y_te, y_pred)
    try:
        auc = roc_auc_score(y_te, y_proba)
    except Exception:
        auc = 0.5
    # Overfitting gap, like for like (10 Dec 2026): validation holds only the bot's own rows, so
    # the in-sample AUC is measured on the bot's own fit rows too. Measured on the fit window with
    # replay rows mixed in, a different and harder population, it read train 0.61 < validation
    # 0.70 (9 Dec run) and could hide a model memorising the bot's own data.
    try:
        train_auc = float(roc_auc_score(y_train.iloc[own_tr],
                                        model.predict_proba(X_train.iloc[own_tr])[:, 1]))
    except Exception:
        train_auc = None
    try:
        train_auc_with_fit_only = (float(roc_auc_score(y_tr, model.predict_proba(X_tr)[:, 1]))
                                   if len(fit_only_idx) else train_auc)
    except Exception:
        train_auc_with_fit_only = None
    overfit_gap = (train_auc - float(auc)) if train_auc is not None else None
    logger.info(
        "[ml_quality_overfit] train_auc=%s validation_auc=%.4f gap=%s trees=%s",
        "n/a" if train_auc is None else f"{train_auc:.4f}", float(auc),
        "n/a" if overfit_gap is None else f"{overfit_gap:.4f}",
        "all" if best_iteration is None else int(best_iteration) + 1,
    )

    logger.info(f"Test Accuracy (classification only, NOT trading accuracy): {acc:.4f}")
    logger.info(f"Test AUC: {auc:.4f}")
    logger.info(f"Confusion Matrix:\n{confusion_matrix(y_te, y_pred)}")
    logger.info(f"Classification Report:\n{classification_report(y_te, y_pred, zero_division=0)}")
    try:
        from ml.metrics import evaluate_classification, render_metrics_log

        _full_report = evaluate_classification(
            y_te,
            y_pred,
            y_proba,
            decision_threshold=classification_threshold,
            win_r=validation_win_r,
        )
        _full_metrics = _full_report.to_dict()
        logger.info("[%s]", render_metrics_log(_full_report))
    except Exception as _metrics_exc:  # noqa: BLE001 - full metrics are additive
        _full_metrics = {}
        logger.debug("full metrics unavailable: %s", _metrics_exc)

    # Drift detection: compare with last run (if available)
    drift_path = Path(os.getenv("ML_DRIFT_REPORT_PATH") or Path(__file__).parent / "ml_drift.json")
    drift = {}
    try:
        if drift_path.exists():
            with open(drift_path, "r") as f:
                drift = json.load(f)
        prev_acc = float(drift.get("accuracy", 0))
        prev_auc = float(drift.get("auc", 0))
        acc_drop = prev_acc - acc
        auc_drop = prev_auc - auc
        if acc_drop > 0.05 or auc_drop > 0.05:
            logger.warning(
                f"[ML DRIFT] Accuracy or AUC dropped significantly! Î”acc={acc_drop:.3f}, Î”auc={auc_drop:.3f}"
            )
            print(f"[ML DRIFT] Accuracy or AUC dropped! Î”acc={acc_drop:.3f}, Î”auc={auc_drop:.3f}", flush=True)
        # Feature distribution drift (simple mean diff)
        prev_means = drift.get("feature_means", {})
        means = {k: float(v) for k, v in X_train.mean().items()}
        drifted = []
        for k, v in means.items():
            prev = float(prev_means.get(k, v))
            if abs(v - prev) > 0.1 * (abs(prev) + 1e-6):
                drifted.append(k)
        if drifted:
            logger.warning(f"[ML DRIFT] Feature(s) drifted: {drifted}")
            print(f"[ML DRIFT] Feature(s) drifted: {drifted}", flush=True)
        drift = {"accuracy": float(acc), "auc": float(auc), "feature_means": means}
        with open(drift_path, "w") as f:
            json.dump(drift, f, indent=2)
    except Exception as e:
        logger.warning(f"[ML DRIFT] Drift check failed: {e}")

    # Feature importance
    importance = dict(zip(feature_cols, model.feature_importances_))
    logger.info(f"Top features: {sorted(importance.items(), key=lambda x: x[1], reverse=True)[:5]}")

    validation_rows = int(len(X_te))
    calibration_fit_rows = int(len(X_cal))
    raw_brier = float(np.mean((np.asarray(y_proba, dtype=float) - np.asarray(y_te, dtype=float)) ** 2))
    calibrated_brier = float(np.mean((calibrated_proba - np.asarray(y_te, dtype=float)) ** 2))
    raw_ece = _expected_calibration_error(y_proba, y_te)
    calibrated_ece = _expected_calibration_error(calibrated_proba, y_te)
    max_brier = float(os.getenv("ML_MAX_CALIBRATION_BRIER", "0.25") or 0.25)
    max_ece = float(os.getenv("ML_MAX_CALIBRATION_ECE", "0.10") or 0.10)
    calibration_metrics = {
        "calibration_kind": calibration_kind,
        "selection_rows": int(calibration_selection.get("selection_rows") or 0),
        "selection_ece": calibration_selection.get("selection_ece"),
        "selection_brier": calibration_selection.get("selection_brier"),
        "validation_rows": validation_rows,
        "calibration_fit_rows": calibration_fit_rows,
        "positive_calibration_rows": int((np.asarray(y_cal) == 1).sum()),
        "negative_calibration_rows": int((np.asarray(y_cal) == 0).sum()),
        "positive_validation_rows": int((np.asarray(y_te) == 1).sum()),
        "negative_validation_rows": int((np.asarray(y_te) == 0).sum()),
        "raw_brier": raw_brier,
        "calibrated_brier": calibrated_brier,
        "raw_ece": raw_ece,
        "calibrated_ece": calibrated_ece,
        "minimum_validation_rows": calibration_min_rows,
        "maximum_brier": max_brier,
        "maximum_ece": max_ece,
        "validated": bool(
            calibration_x
            and calibration_y
            and validation_rows >= calibration_min_rows
            and len(np.unique(y_te)) >= 2
            and calibrated_brier <= max_brier
            and calibrated_ece <= max_ece
        ),
    }

    segments = {}
    if hasattr(X_te, "iloc"):
        try:
            masks = {
                "crypto": X_te["asset_class_enc"] == 0.0 if "asset_class_enc" in X_te else None,
                "fx": X_te["asset_class_enc"] == 1.0 if "asset_class_enc" in X_te else None,
                "1h": X_te["timeframe_enc"] == 60.0 if "timeframe_enc" in X_te else None,
                "4h": X_te["timeframe_enc"] == 240.0 if "timeframe_enc" in X_te else None,
            }
            for seg_name, mask in masks.items():
                if mask is not None and mask.sum() > 0:
                    sy = np.asarray(y_te, dtype=float)[mask]
                    sp = np.asarray(y_proba, dtype=float)[mask]
                    sc = calibrated_proba[mask]
                    segments[seg_name] = {
                        "validation_rows": int(mask.sum()),
                        "raw_brier": float(np.mean((sp - sy) ** 2)),
                        "calibrated_brier": float(np.mean((sc - sy) ** 2)),
                        "raw_ece": _expected_calibration_error(sp, sy),
                        "calibrated_ece": _expected_calibration_error(sc, sy),
                    }
        except Exception as e:
            logger.warning(f"Failed to compute segment calibration: {e}")
    calibration_metrics["segments"] = segments

    try:
        from ml.data_audit import audit as _data_audit

        data_audit = _data_audit(X_train, y_train, list(feature_cols))
        logger.info("[ml_data_audit] %s", {k: v for k, v in data_audit.items() if k not in {"collinear_pairs"}})
    except Exception as audit_err:
        data_audit = {"error": type(audit_err).__name__}
    metrics = {
        **({"decision_rule": "edge", "prior_blend": float(os.getenv("ML_EDGE_PRIOR_BLEND", "0.3") or 0.3),
            "edge_min": 0.0, "edge_walk_forward": edge_walk_forward} if edge_walk_forward else {}),
        "walk_forward": walk_forward,
        "data_audit": data_audit,
        "accuracy": float(acc),
        "auc": float(auc),
        "train_auc": train_auc,
        "train_auc_basis": "own_fit_rows",
        "train_auc_with_fit_only": train_auc_with_fit_only,
        "fit_only_rows_used": int(len(fit_only_idx)),
        "fit_only_purged_for_leakage": int(fit_only_purged),
        "overfit_gap": overfit_gap,
        "trees_used": None if best_iteration is None else int(best_iteration) + 1,
        "classification_threshold": float(classification_threshold),
        "scale_pos_weight": float(class_balance_scale),
        "train_rows": int(len(X_tr)),
        "calibration_fit_rows": calibration_fit_rows,
        "validation_rows": validation_rows,
        "positive_rows": int((y_train == 1).sum()),
        "negative_rows": int((y_train == 0).sum()),
        "calibration": calibration_metrics,
        "balanced_accuracy": _full_metrics.get("balanced_accuracy"),
        "mcc": _full_metrics.get("mcc"),
        "positive_precision": _full_metrics.get("positive_precision"),
        "positive_recall": _full_metrics.get("positive_recall"),
        "positive_f1": _full_metrics.get("positive_f1"),
        "negative_precision": _full_metrics.get("negative_precision"),
        "negative_recall": _full_metrics.get("negative_recall"),
        "pr_auc": _full_metrics.get("pr_auc"),
        "positive_rate": _full_metrics.get("positive_rate"),
        "pr_auc_lift": (
            (_full_metrics.get("pr_auc") or 0.0) / max(1e-9, (_full_metrics.get("positive_rate") or 0.0))
            if (_full_metrics.get("positive_rate") or 0.0) > 0
            else 0.0
        ),
        "brier": _full_metrics.get("brier"),
        "ece": _full_metrics.get("ece"),
        "log_loss": _full_metrics.get("log_loss"),
        "coverage": _full_metrics.get("coverage"),
        "selective_accuracy": _full_metrics.get("selective_accuracy"),
        "majority_baseline_accuracy": _full_metrics.get("majority_baseline_accuracy"),
        "expected_r": _full_metrics.get("expected_r"),
        "expected_r_basis": expected_r_basis,
        "confusion": _full_metrics.get("confusion"),
    }
    return model, feature_cols, calibration_x, calibration_y, metrics


def _primary_model_path() -> Path:
    raw = str(os.getenv("ML_MODEL_PATH") or "").strip()
    return Path(raw) if raw else Path(__file__).parent / "model.json"


def save_model(
    model,
    feature_cols,
    calibration_x=None,
    calibration_y=None,
    training_meta=None,
    model_path: str | Path | None = None,
    specialists: dict | None = None,
):
    """Atomically save a primary or candidate model payload (with any passing asset-class specialists)."""
    model_path = Path(model_path) if model_path is not None else _primary_model_path()

    # Save model as ubj (XGBoost binary JSON) - avoids format warnings
    import base64

    booster = model.get_booster()
    model_bytes = booster.save_raw("ubj")  # Binary format, no warnings

    artifact_hash_sha256 = hashlib.sha256(model_bytes).hexdigest()
    from ml.model_registry import compute_feature_schema_hash
    from ml.features import FEATURE_ENCODING_VERSION
    from ml.schema_version import CURRENT_SCHEMA_VERSION, FEATURE_SCHEMA_VERSION, MODEL_FORMAT_VERSION

    ordered_feature_cols = [str(col).strip() for col in feature_cols]
    feature_schema_hash_sha256 = compute_feature_schema_hash(ordered_feature_cols)
    model_dict = {
        "type": "xgboost",
        "version": os.getenv("ML_MODEL_VERSION", "1.0.0"),
        "feature_cols": ordered_feature_cols,
        "model_bytes_b64": base64.b64encode(model_bytes).decode("utf-8"),
        "trained_at": now_utc_naive().isoformat(),
        "xgboost_version": getattr(xgb, "__version__", ""),
        "artifact_hash_sha256": artifact_hash_sha256,
        "feature_schema_hash_sha256": feature_schema_hash_sha256,
        "schema_version": int(CURRENT_SCHEMA_VERSION),
        "feature_schema_version": str(FEATURE_SCHEMA_VERSION),
        "model_format_version": int(MODEL_FORMAT_VERSION),
        "feature_encoding_version": FEATURE_ENCODING_VERSION,
        "training_run_id": str((training_meta or {}).get("run_id") or ""),
        "dataset_version": str((training_meta or {}).get("dataset_version") or ""),
        "parent_model_hash_sha256": str((training_meta or {}).get("parent_model_hash_sha256") or ""),
        "calibration_kind": str(
            (((training_meta or {}).get("metrics") or {}).get("calibration") or {}).get("calibration_kind")
            or ("isotonic" if calibration_x and calibration_y else "none")
        ),
        "calibration_x": calibration_x or [],
        "calibration_y": calibration_y or [],
        "metrics": dict((training_meta or {}).get("metrics") or {}),
        "calibration_metrics": dict(((training_meta or {}).get("metrics") or {}).get("calibration") or {}),
        "training_meta": dict(training_meta or {}),
    }
    if specialists:
        model_dict["specialists"] = dict(specialists)

    model_path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(
        prefix="model.",
        suffix=".json.tmp",
        dir=str(model_path.parent),
    )
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(model_dict, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(temp_name, model_path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)

    logger.info(
        "[ml_model_saved] path=%s hash=%s rows=%s",
        model_path,
        artifact_hash_sha256,
        (training_meta or {}).get("total_rows"),
    )
    return model_path


async def main(lookback_days: int | None = None):
    """Governed training run; its outcome is recorded for /readyz and owner alerts (9 Nov 2026)."""
    from ml.lifecycle_status import run_and_record

    return await run_and_record(_main_impl, lookback_days)


async def _main_impl(lookback_days: int | None = None):
    run_id = f"ml-{now_utc_naive().strftime('%Y%m%d%H%M%S')}"
    logger.info("[ml_training_run] id=%s status=starting", run_id)

    # Production retraining is challenger-first. Preserve an evidence-bearing
    # challenger while it is collecting forward proof or awaiting an explicit
    # promotion decision. Fail closed if the lease cannot be evaluated.
    if _is_production_runtime() and _env_bool("ML_PRODUCTION_CANDIDATE_FIRST", True):
        try:
            from ml.candidate_forward import candidate_replacement_lease

            lease = await candidate_replacement_lease()
            if bool(lease.get("blocked")):
                logger.info(
                    "[ml_training_run] id=%s status=skipped "
                    "reason=%s candidate=%s status_detail=%s "
                    "observations=%s resolved=%s primary_model_preserved=true",
                    run_id,
                    lease.get("reason"),
                    str(lease.get("candidate_artifact_hash_sha256") or "")[:12],
                    lease.get("candidate_status"),
                    lease.get("observations"),
                    lease.get("resolved"),
                )
                return True
        except Exception as candidate_guard_error:
            logger.warning(
                "[ml_training_run] id=%s status=deferred "
                "reason=candidate_forward_lease_unavailable error=%s "
                "primary_model_preserved=true",
                run_id,
                type(candidate_guard_error).__name__,
            )
            return False

    if lookback_days is None:
        try:
            lookback_days = int(os.getenv("ML_TRAIN_LOOKBACK_DAYS", "90") or 90)
        except Exception:
            lookback_days = 90

    logger.info(
        "[ml_training_run] id=%s stage=dataset_load_start lookback_days=%s db_priority=%s session_timeout=%.1fs query_timeout=%.1fs dataset_timeout=%.1fs",
        run_id,
        int(lookback_days or 90),
        _training_db_priority(),
        _training_db_timeout(),
        _training_query_timeout(),
        _training_dataset_timeout(),
    )
    try:
        df = await asyncio.wait_for(
            load_training_data(int(lookback_days or 90)),
            timeout=_training_dataset_timeout(),
        )
    except asyncio.TimeoutError:
        logger.warning(
            "[ml_training_run] id=%s status=deferred reason=dataset_timeout timeout_seconds=%.1f current_model_preserved=true",
            run_id,
            _training_dataset_timeout(),
        )
        return False
    logger.info(
        "[ml_training_run] id=%s stage=dataset_load_complete rows=%s read_status=%s",
        run_id,
        0 if df is None else len(df),
        str((df.attrs.get("read_status") if df is not None else "failed") or "failed"),
    )
    read_status = str((df.attrs.get("read_status") if df is not None else "failed") or "failed")
    if read_status != "success":
        logger.warning(
            "[ml_training_run] id=%s status=%s error=%s current_model_preserved=true",
            run_id,
            read_status,
            (df.attrs.get("read_error") if df is not None else "dataset_none"),
        )
        return False

    default_min_rows = "100" if _is_production_runtime() else "10"
    min_rows = int(os.getenv("ML_MIN_TRAIN_ROWS", default_min_rows) or default_min_rows)
    bootstrap_enabled = _offline_bootstrap_allowed()
    bootstrap_rows = int(os.getenv("ML_OFFLINE_BOOTSTRAP_ROWS", "1200") or 1200)
    used_bootstrap = False
    source_rows = int(len(df)) if df is not None else 0
    live_proof_rows = int(df.attrs.get("live_proof_rows", 0)) if df is not None else 0
    source_counts = dict(df.attrs.get("source_counts") or {}) if df is not None else {}
    min_live_proof_rows = int(
        os.getenv("ML_MIN_LIVE_PROOF_ROWS", "10" if _is_production_runtime() else "1")
        or ("10" if _is_production_runtime() else "1")
    )

    promotion_eligible = not _is_production_runtime() or live_proof_rows >= min_live_proof_rows
    if not promotion_eligible:
        logger.warning(
            "[ml_training_run] id=%s status=candidate_only reason=insufficient_live_proof "
            "live_proof=%s required=%s sources=%s primary_model_preserved=true",
            run_id,
            live_proof_rows,
            min_live_proof_rows,
            source_counts,
        )

    if (df is None or len(df) < min_rows) and bootstrap_enabled:
        boot = _generate_offline_bootstrap_data(max(bootstrap_rows, min_rows))
        used_bootstrap = True
        if df is None or len(df) == 0:
            df = boot
        else:
            df = pd.concat([df, boot], ignore_index=True)
        logger.warning("Bootstrap augmentation applied: source_rows=%s total_rows=%s", source_rows, len(df))

    if df is None or len(df) < min_rows:
        logger.warning(
            "[ml_training_run] id=%s status=skipped reason=insufficient_total_rows "
            "rows=%s required=%s sources=%s current_model_preserved=true",
            run_id,
            0 if df is None else len(df),
            min_rows,
            source_counts,
        )
        return False

    if used_bootstrap and _is_production_runtime():
        logger.error("Refusing to save a bootstrap-trained model in production")
        return False

    df, source_influence = _govern_training_source_influence(df)
    effective_rows = float(df.get("sample_weight", pd.Series([1.0] * len(df))).fillna(1.0).sum())
    min_effective_rows = float(
        os.getenv("ML_MIN_EFFECTIVE_ROWS", str(max(25, min_rows // 2))) or max(25, min_rows // 2)
    )
    if effective_rows < min_effective_rows:
        logger.warning(
            "[ml_training_run] id=%s status=skipped reason=insufficient_effective_rows "
            "effective_rows=%.2f required=%.2f sources=%s",
            run_id,
            effective_rows,
            min_effective_rows,
            source_counts,
        )
        return False

    # CPU-heavy feature engineering and XGBoost fitting must not block Telegram
    # callback acknowledgement or the realtime outcome loop.
    # More data from long public history (8 Nov 2026), never for bootstrap runs.
    external_replay_evidence: dict[str, Any] = {"enabled": False}
    if not used_bootstrap:
        try:
            from ml import external_replay

            df, external_replay_evidence = await asyncio.to_thread(external_replay.augment, df)
            logger.info("[ml_external_replay] id=%s %s", run_id,
                        {k: external_replay_evidence.get(k) for k in ("applied", "rows", "internal_rows",
                                                                      "before", "win_rate", "reason")})
        except Exception as replay_error:
            logger.warning("[ml_external_replay] id=%s skipped error=%s", run_id, type(replay_error).__name__)
    fit_only_mask = (
        df["source_type"].astype(str).isin(["external_replay", "user_idea"]).to_numpy()
        if "source_type" in df.columns else None
    )
    source_counts = dict(df.attrs.get("source_counts") or source_counts)
    try:  # schema v6 regime/context features, point in time from market_candles
        from db.session import get_session as _regime_session
        from ml.regime_features import fill_frame as _fill_regime

        df = await _fill_regime(df, session_factory=lambda: _regime_session(
            **_training_session_kwargs("ml_training_regime_features")))
        logger.info("[ml_regime_features] id=%s filled rows=%s", run_id, len(df))
    except Exception as regime_error:
        logger.warning("[ml_regime_features] id=%s skipped error=%s", run_id, type(regime_error).__name__)
    try:  # inputs that need the database: past news releases and the correlation with Bitcoin
        from db.session import get_session as _context_session
        from ml import alt_data as _alt_data

        def _context_factory():
            return _context_session(**_training_session_kwargs("ml_training_market_context"))

        _news_rows = await _alt_data.load_news_history(_context_factory)
        df = await _alt_data.fill_btc_correlation(df, _context_factory)
        logger.info("[ml_market_context] id=%s news_events=%s btc_corr_rows=%s", run_id, _news_rows,
                    int((pd.to_numeric(df["btc_corr"], errors="coerce").fillna(0.0) != 0).sum())
                    if "btc_corr" in df.columns else 0)
    except Exception as context_error:
        logger.warning("[ml_market_context] id=%s skipped error=%s", run_id, type(context_error).__name__)
    X_train, y_train, feature_cols, sample_weights, timestamps = await asyncio.to_thread(engineer_features, df)
    try:
        logger.info("[ml_feature_coverage] id=%s empty_inputs=%s", run_id,
                    [c for c in feature_cols if X_train[c].nunique(dropna=False) <= 1])
    except Exception as coverage_error:
        logger.debug("[ml_feature_coverage] skipped error=%s", type(coverage_error).__name__)

    from ml.model_registry import (
        active_artifact_hash,
        compute_training_dataset_version,
        evaluate_promotion_lineage,
    )

    primary_path = _primary_model_path()
    dataset_version = await asyncio.to_thread(
        compute_training_dataset_version,
        X_train,
        y_train,
        timestamps,
    )
    deployed_runtime = _is_production_runtime()
    durable_champion_metrics: dict[str, Any] | None = None
    durable_champion_evidence: dict[str, Any] = {
        "source": "durable_registry",
        "reason": "not_loaded",
    }
    if deployed_runtime:
        durable_champion_metrics, durable_champion_evidence = await _load_durable_champion_metrics()

    lineage_capture_error = ""
    local_parent_model_hash_sha256 = ""
    try:
        local_parent_model_hash_sha256 = await asyncio.to_thread(
            active_artifact_hash,
            primary_path,
        )
    except RuntimeError as exc:
        lineage_capture_error = str(exc)

    durable_parent_model_hash_sha256 = str(durable_champion_evidence.get("artifact_hash_sha256") or "").strip().lower()
    if deployed_runtime and local_parent_model_hash_sha256 and not durable_parent_model_hash_sha256:
        logger.warning(
            "[ml_training_run] id=%s status=deferred "
            "reason=durable_champion_identity_unavailable "
            "local_parent=%s durable_evidence=%s "
            "primary_model_preserved=true",
            run_id,
            local_parent_model_hash_sha256[:12],
            durable_champion_evidence,
        )
        return False

    parent_model_hash_sha256 = (
        durable_parent_model_hash_sha256
        if deployed_runtime and durable_parent_model_hash_sha256
        else local_parent_model_hash_sha256
    )
    parent_identity_source = (
        "durable_registry"
        if deployed_runtime and durable_parent_model_hash_sha256
        else "local_artifact"
        if parent_model_hash_sha256
        else "none"
    )

    logger.info(
        "[ml_training_run] id=%s status=fitting rows=%s effective_rows=%.2f features=%s sources=%s dataset=%s parent=%s parent_source=%s local_parent=%s",
        run_id,
        len(df),
        effective_rows,
        len(feature_cols),
        source_counts,
        dataset_version,
        parent_model_hash_sha256[:12] if parent_model_hash_sha256 else "none",
        parent_identity_source,
        local_parent_model_hash_sha256[:12] if local_parent_model_hash_sha256 else "none",
    )
    model, feature_cols, calibration_x, calibration_y, metrics = await asyncio.to_thread(
        train_model,
        X_train,
        y_train,
        feature_cols,
        sample_weights,
        timestamps,
        fit_only_mask,
    )
    if isinstance(metrics, dict):
        metrics["external_replay"] = {k: external_replay_evidence.get(k) for k in
                                      ("applied", "rows", "internal_rows", "before", "win_rate")}
    # Asset-class specialists (10 Nov 2026): same gates, each on its own class's validation window.
    specialist_results: dict = {}
    try:
        from ml import specialists as _specialists

        specialist_results = await asyncio.to_thread(
            _specialists.train_specialists, X_train, y_train, feature_cols, sample_weights, timestamps,
            fit_only_mask, deployed_runtime=deployed_runtime,
            assets=(df["asset"].astype(str).to_numpy() if "asset" in df.columns and len(df) == len(X_train) else None),
        )
        if isinstance(metrics, dict):
            metrics["specialists"] = _specialists.summary(specialist_results)
        logger.info("[ml_specialists] id=%s %s", run_id, _specialists.summary(specialist_results))
    except Exception as specialist_error:
        logger.warning("[ml_specialists] id=%s skipped error=%s", run_id, type(specialist_error).__name__)

    candidate_first_requested = bool(
        deployed_runtime and parent_model_hash_sha256 and _env_bool("ML_PRODUCTION_CANDIDATE_FIRST", True)
    )
    quality_ok, min_accuracy, min_auc = _promotion_quality_gate(metrics, deployed_runtime=deployed_runtime)
    offline_quality_gate = {
        "passed": bool(quality_ok),
        "minimum_accuracy": float(min_accuracy),
        "minimum_auc": float(min_auc),
        "accuracy": float(metrics.get("accuracy") or 0.0),
        "auc": float(metrics.get("auc") or 0.0),
        "balanced_accuracy": float(metrics.get("balanced_accuracy") or 0.0),
        "positive_recall": float(metrics.get("positive_recall") or 0.0),
        "pr_auc": float(metrics.get("pr_auc") or 0.0),
        "expected_r": float(metrics.get("expected_r") or 0.0),
    }
    if not quality_ok:
        logger.warning(
            "[ml_training_run] id=%s status=rejected reason=quality_gate "
            "accuracy=%.4f min_accuracy=%.4f auc=%.4f min_auc=%.4f "
            "majority_baseline=%s balanced_accuracy=%s positive_recall=%s "
            "pr_auc=%s expected_r=%s overfit_gap=%s current_model_preserved=true",
            run_id,
            metrics["accuracy"],
            min_accuracy,
            metrics["auc"],
            min_auc,
            metrics.get("majority_baseline_accuracy"),
            metrics.get("balanced_accuracy"),
            metrics.get("positive_recall"),
            metrics.get("pr_auc"),
            metrics.get("expected_r"),
            metrics.get("overfit_gap"),
        )
        return False

    calibration_metrics = dict(metrics.get("calibration") or {})
    require_valid_calibration = _env_bool(
        "ML_PROMOTION_REQUIRES_VALID_CALIBRATION",
        deployed_runtime,
    )
    if require_valid_calibration and not bool(calibration_metrics.get("validated")):
        promotion_eligible = False
        logger.warning(
            "[ml_training_run] id=%s status=candidate_only reason=calibration_unvalidated "
            "validation_rows=%s required=%s brier=%s max_brier=%s ece=%s max_ece=%s "
            "primary_model_preserved=true",
            run_id,
            calibration_metrics.get("validation_rows", 0),
            calibration_metrics.get("minimum_validation_rows"),
            calibration_metrics.get("calibrated_brier"),
            calibration_metrics.get("maximum_brier"),
            calibration_metrics.get("calibrated_ece"),
            calibration_metrics.get("maximum_ece"),
        )

    schema_promotion = {
        "enabled": False,
        "reason": "not_evaluated",
        "candidate_schema_version": int(CURRENT_SCHEMA_VERSION),
    }
    if promotion_eligible:
        if durable_champion_evidence.get("reason") == "not_loaded":
            durable_champion_metrics, durable_champion_evidence = await _load_durable_champion_metrics()
        schema_ok, schema_promotion = _schema_promotion_gate(
            int(CURRENT_SCHEMA_VERSION),
            primary_path,
            deployed_runtime=deployed_runtime,
            champion_schema_version=(
                durable_champion_evidence.get("schema_version")
                if durable_champion_evidence.get("schema_version") is not None
                else None
            ),
        )
        if not schema_ok:
            # In production candidate-first mode, a feature-schema migration
            # must still collect the same forward evidence as any other
            # challenger. The schema gate blocks promotion later; it must not
            # prevent the candidate from receiving its forward-proof lease.
            if not candidate_first_requested:
                promotion_eligible = False
            logger.warning(
                "[ml_training_run] id=%s status=candidate_only "
                "reason=schema_migration_requires_authorization "
                "forward_candidate=%s evidence=%s "
                "primary_model_preserved=true",
                run_id,
                candidate_first_requested,
                schema_promotion,
            )

    lineage_decision = await asyncio.to_thread(
        evaluate_promotion_lineage,
        dataset_version=dataset_version,
        training_run_id=run_id,
        parent_model_hash_sha256=parent_model_hash_sha256,
        current_champion_path=primary_path,
        current_champion_hash_sha256=(durable_parent_model_hash_sha256 if deployed_runtime else None),
    )
    lineage_reasons = list(lineage_decision.reasons)
    if lineage_capture_error and lineage_capture_error not in lineage_reasons:
        lineage_reasons.append(lineage_capture_error)
    if promotion_eligible and lineage_reasons:
        promotion_eligible = False
        logger.warning(
            "[ml_training_run] id=%s status=candidate_only reason=lineage_gate_failed reasons=%s primary_model_preserved=true",
            run_id,
            lineage_reasons,
        )

    champion_comparison = {"enabled": False, "reason": "not_evaluated"}
    if promotion_eligible:
        if durable_champion_evidence.get("reason") == "not_loaded":
            durable_champion_metrics, durable_champion_evidence = await _load_durable_champion_metrics()
        champion_ok, champion_comparison = _champion_comparison_gate(
            metrics,
            primary_path,
            deployed_runtime=deployed_runtime,
            champion_metrics=durable_champion_metrics,
        )
        champion_comparison["durable_lookup"] = durable_champion_evidence
        if not champion_ok:
            promotion_eligible = False
            logger.warning(
                "[ml_training_run] id=%s status=candidate_only reason=champion_noninferior_failed comparison=%s primary_model_preserved=true",
                run_id,
                champion_comparison,
            )

    candidate_forward_gate = {
        "required": False,
        "reason": "not_required",
    }
    if promotion_eligible and candidate_first_requested:
        promotion_eligible = False
        candidate_forward_gate = {
            "required": True,
            "reason": "production_candidate_first",
            "parent_model_hash_sha256": parent_model_hash_sha256,
        }
        logger.warning(
            "[ml_training_run] id=%s status=candidate_only "
            "reason=production_candidate_first parent=%s "
            "primary_model_preserved=true",
            run_id,
            parent_model_hash_sha256[:12],
        )

    # Live setups are compared with the bot's own rows; replay rows have another mix of markets.
    feature_baseline = _feature_distribution_baseline(
        X_train if fit_only_mask is None or fit_only_mask.all() else X_train[~fit_only_mask],
        feature_cols,
        max_points=int(os.getenv("ML_DRIFT_BASELINE_POINTS", "128") or 128),
    )
    training_meta = {
        "run_id": run_id,
        "dataset_version": dataset_version,
        "parent_model_hash_sha256": parent_model_hash_sha256,
        "parent_identity_source": parent_identity_source,
        "local_parent_model_hash_sha256": local_parent_model_hash_sha256,
        "lineage": {
            "eligible": bool(lineage_decision.eligible and not lineage_reasons),
            "reasons": lineage_reasons,
            "current_champion_hash_sha256": lineage_decision.current_champion_hash_sha256,
        },
        "offline_bootstrap_used": bool(used_bootstrap),
        "feature_baseline": feature_baseline,
        "source_rows": int(source_rows),
        "total_rows": int(len(df)),
        "effective_rows": float(effective_rows),
        "live_proof_rows": int(live_proof_rows),
        "source_counts": source_counts,
        "source_influence": dict(source_influence or {}),
        "candle_series_loaded": int(df.attrs.get("candle_series_loaded", 0)),
        "metrics": metrics,
        "offline_quality_gate": offline_quality_gate,
        "promotion_eligible": bool(promotion_eligible),
        "schema_promotion": schema_promotion,
        "champion_comparison": champion_comparison,
        "candidate_forward_gate": candidate_forward_gate,
    }
    candidate_path = Path(str(os.getenv("ML_CANDIDATE_MODEL_PATH") or (Path(__file__).parent / "model_candidate.json")))
    target_path = primary_path if promotion_eligible else candidate_path
    previous_model_bytes = target_path.read_bytes() if target_path.exists() else None
    try:
        from ml import specialists as _specialists

        specialist_payload = _specialists.payload(specialist_results)
    except Exception:
        specialist_payload = {}
    model_path = await asyncio.to_thread(
        save_model,
        model,
        feature_cols,
        calibration_x,
        calibration_y,
        training_meta,
        target_path,
        specialist_payload or None,
    )

    # Candidate-only training learns from every trustworthy source without
    # changing live decisions until sufficient delivery-proof evidence exists.
    if not promotion_eligible:
        from engine import ml as engine_ml

        candidate_reload = await asyncio.to_thread(engine_ml.reload_shadow_model, sync_durable=False)
        if not candidate_reload.get("loaded"):
            if previous_model_bytes is not None:
                target_path.write_bytes(previous_model_bytes)
            elif target_path.exists():
                target_path.unlink()
            await asyncio.to_thread(engine_ml.reload_shadow_model, sync_durable=False)
            logger.error(
                "[ml_training_run] id=%s status=rejected reason=candidate_reload_failed error=%s",
                run_id,
                candidate_reload.get("error"),
            )
            return False

        from ml.artifact_store import persist_active_model_artifact

        candidate_persisted = await persist_active_model_artifact(
            model_path, training_meta=training_meta, model_name="candidate"
        )
        require_candidate_durable = _env_bool("ML_REQUIRE_DURABLE_CANDIDATE_ARTIFACT", _is_production_runtime())
        if require_candidate_durable and not candidate_persisted:
            if previous_model_bytes is not None:
                target_path.write_bytes(previous_model_bytes)
            elif target_path.exists():
                target_path.unlink()
            await asyncio.to_thread(engine_ml.reload_shadow_model, sync_durable=False)
            logger.error(
                "[ml_training_run] id=%s status=rejected reason=candidate_artifact_persistence_failed",
                run_id,
            )
            return False
        logger.info(
            "[ml_training_run] id=%s status=candidate_saved model=%s accuracy=%.4f auc=%.4f "
            "rows=%s live=%s sources=%s durable=%s candidate_version=%s",
            run_id,
            model_path,
            metrics["accuracy"],
            metrics["auc"],
            len(df),
            live_proof_rows,
            source_counts,
            candidate_persisted,
            candidate_reload.get("version"),
        )
        return True

    # The running engine caches the booster. A successful file write is not a
    # promotion until the new artifact can be loaded by the live inference path.
    from engine import ml as engine_ml

    reload_status = await asyncio.to_thread(engine_ml.reload_model, sync_durable=False)
    if not reload_status.get("loaded"):
        if previous_model_bytes is not None:
            primary_path.write_bytes(previous_model_bytes)
        elif primary_path.exists():
            primary_path.unlink()
        await asyncio.to_thread(engine_ml.reload_model, sync_durable=False)
        logger.error(
            "[ml_training_run] id=%s status=rejected reason=live_reload_failed error=%s",
            run_id,
            reload_status.get("error"),
        )
        return False

    from ml.artifact_store import persist_active_model_artifact

    artifact_persisted = await persist_active_model_artifact(
        model_path,
        training_meta=training_meta,
    )
    require_durable = _env_bool(
        "ML_REQUIRE_DURABLE_MODEL_ARTIFACT",
        _is_production_runtime(),
    )
    if require_durable and not artifact_persisted:
        if previous_model_bytes is not None:
            primary_path.write_bytes(previous_model_bytes)
        elif primary_path.exists():
            primary_path.unlink()
        await asyncio.to_thread(engine_ml.reload_model, sync_durable=False)
        logger.error(
            "[ml_training_run] id=%s status=rejected reason=artifact_persistence_failed current_model_restored=true",
            run_id,
        )
        return False

    logger.info(
        "[ml_training_run] id=%s status=promoted model=%s accuracy=%.4f auc=%.4f "
        "rows=%s live=%s sources=%s durable=%s active_version=%s",
        run_id,
        model_path,
        metrics["accuracy"],
        metrics["auc"],
        len(df),
        live_proof_rows,
        source_counts,
        artifact_persisted,
        reload_status.get("version"),
    )
    return True


if __name__ == "__main__":
    import asyncio
    from utils.async_runner import run_sync

    success = run_sync(main())
    sys.exit(0 if success else 1)
