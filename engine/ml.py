from __future__ import annotations
from utils.timeutils import now_utc_naive

import gc
import time
import os
import threading
import logging
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

import numpy as np

try:
    import xgboost as xgb
except Exception:  # pragma: no cover - xgboost might not be present in minimal envs
    xgb = None

from ml.model_registry import load_model_with_metadata


_MODEL_CACHE: dict[str, Any] = {
    "loaded": False,
    "feature_cols": [],
    "booster": None,
    "path": None,
    "error": None,
    "version": "",
    "trained_at": "",
    "calibration_kind": "none",
    "calibration_x": [],
    "calibration_y": [],
    "metrics": {},
    "calibration_metrics": {},
}
logger = logging.getLogger(__name__)
_SHADOW_CACHE: dict[str, Any] = {
    "loaded": False,
    "booster": None,
    "feature_cols": [],
    "name": "xgb_candidate",
    "version": None,
    "metrics": {},
    "training_meta": {},
    "artifact_hash_sha256": "",
    "feature_schema_hash_sha256": "",
    "schema_version": 1,
    "training_run_id": "",
    "trained_at": "",
    "error": None,
    "file_mtime_ns": None,
}
_STRATEGY_WEIGHT_CACHE: dict[str, Any] = {"loaded": False, "weights": {}, "updated_at": None}
_MODEL_RELOAD_LOCK = threading.Lock()
_DURABLE_MODEL_SYNC_STATE: dict[str, float] = {
    "last_attempt": 0.0,
    "candidate_last_attempt": 0.0,
}


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return str(raw).strip().lower() in {"1", "true", "yes", "on", "y"}


def _durable_model_retry_due() -> bool:
    try:
        interval = max(
            15.0,
            float(os.getenv("ML_DURABLE_ARTIFACT_SYNC_INTERVAL_SECONDS", "60") or 60),
        )
    except Exception:
        interval = 60.0
    now = time.monotonic()
    if now - float(_DURABLE_MODEL_SYNC_STATE.get("last_attempt") or 0.0) < interval:
        return False
    _DURABLE_MODEL_SYNC_STATE["last_attempt"] = now
    return True


def _restore_durable_primary_if_enabled(path: Path) -> bool:
    if not _env_bool("ML_DURABLE_ARTIFACT_SYNC_ENABLED", True):
        return False
    try:
        from ml.artifact_store import restore_active_model_artifact_from_database_sync

        restored = restore_active_model_artifact_from_database_sync(
            path,
            model_name="primary",
            connect_timeout_seconds=int(os.getenv("ML_DURABLE_ARTIFACT_DB_CONNECT_TIMEOUT_SECONDS", "5") or 5),
        )
        if restored:
            logger.info("[ml] durable primary artifact synchronized path=%s", path)
        return bool(restored)
    except Exception as exc:
        logger.warning("[ml] durable artifact synchronization skipped error=%s", type(exc).__name__)
        return False


def _restore_durable_candidate_if_enabled(path: Path) -> bool:
    if not _env_bool("ML_DURABLE_ARTIFACT_SYNC_ENABLED", True):
        return False
    try:
        interval = max(
            15.0,
            float(os.getenv("ML_DURABLE_ARTIFACT_SYNC_INTERVAL_SECONDS", "60") or 60),
        )
    except Exception:
        interval = 60.0
    now = time.monotonic()
    last = float(_DURABLE_MODEL_SYNC_STATE.get("candidate_last_attempt") or 0.0)
    if now - last < interval:
        return path.exists()
    _DURABLE_MODEL_SYNC_STATE["candidate_last_attempt"] = now
    try:
        from ml.artifact_store import restore_active_model_artifact_from_database_sync

        restored = restore_active_model_artifact_from_database_sync(
            path,
            model_name="candidate",
            connect_timeout_seconds=int(os.getenv("ML_DURABLE_ARTIFACT_DB_CONNECT_TIMEOUT_SECONDS", "5") or 5),
        )
        if restored:
            logger.info("[ml-shadow] durable candidate artifact synchronized path=%s", path)
        return bool(restored or path.exists())
    except Exception as exc:
        logger.warning(
            "[ml-shadow] durable candidate synchronization skipped error=%s",
            type(exc).__name__,
        )
        return path.exists()


def _asset_class_to_int(asset: str) -> float:
    a = str(asset or "").upper().strip()
    try:
        from data.fetcher import is_index

        if is_index(a):
            return 4.0
    except Exception:
        pass
    if a.endswith(("USDT", "USDC", "BUSD")) or (a.endswith("USD") and len(a) > 6):
        return 0.0
    clean = a.replace("/", "").replace("-", "")
    if len(clean) == 6:
        return 1.0
    if any(k in a for k in ("XAU", "XAG", "XPT", "XPD", "WTI", "BRENT", "OIL", "GOLD", "SILVER", "COPPER")):
        return 2.0
    return 3.0


def _num(value: Any, default: float = 0.0) -> float:
    try:
        return float(default if value is None else value)
    except Exception:
        return float(default)


def _model_path() -> Path:
    raw = os.getenv("ML_MODEL_PATH")
    if raw:
        return Path(raw)
    return Path(__file__).parent.parent / "ml" / "model.json"


def _load_model(*, sync_durable: bool = True) -> None:
    should_sync_durable = False
    if _MODEL_CACHE["loaded"]:
        if _MODEL_CACHE.get("booster") is not None:
            return
        # A dedicated serving role may have started before analytics persisted
        # a fresh compatible champion. Retry durable recovery at a bounded
        # cadence instead of caching "no model" forever.
        if not sync_durable or not _durable_model_retry_due():
            return
        should_sync_durable = True
        _MODEL_CACHE.update(
            {
                "loaded": False,
                "feature_cols": [],
                "booster": None,
                "path": None,
                "error": None,
                "metrics": {},
            }
        )
    _MODEL_CACHE.update(
        {"loaded": True, "feature_cols": [], "booster": None, "path": str(_model_path()), "error": None}
    )

    if xgb is None:
        _MODEL_CACHE["error"] = "xgboost_not_installed"
        return
    assert xgb is not None

    path = _model_path()
    # Dedicated roles do not run db.auto_ops. On every cold cache load, prefer
    # the analytics-owned durable champion before trusting an image-baked model.
    # The previous condition only synchronized when the local file was missing,
    # which allowed a stale image artifact (including an obsolete categorical
    # encoding contract) to make readiness disagree with the actively trained
    # production model.
    sync_due = bool(sync_durable and (should_sync_durable or _durable_model_retry_due()))
    if sync_due:
        _restore_durable_primary_if_enabled(path)
    if not path.exists():
        _MODEL_CACHE["error"] = f"model_missing:{path}"
        return

    try:
        booster, feature_cols, metadata, err = load_model_with_metadata(path, xgb)
        if err:
            _MODEL_CACHE["error"] = err
            return

        from ml.schema_version import get_feature_columns
        from ml.model_registry import compute_feature_schema_hash

        model_schema_hash = str(metadata.get("feature_schema_hash_sha256") or "").strip().lower()
        current_serving_features = get_feature_columns(
            int(metadata.get("schema_version") or 1) if model_schema_hash else None
        )
        serving_schema_hash = compute_feature_schema_hash(current_serving_features)
        model_schema_hash = str(metadata.get("feature_schema_hash_sha256") or "").strip().lower()
        if model_schema_hash and model_schema_hash != serving_schema_hash:
            logger.error(
                "[ml] feature schema hash mismatch! serving=%s model=%s", serving_schema_hash, model_schema_hash
            )
            _MODEL_CACHE["error"] = "feature_schema_hash_mismatch_with_serving"
            return
        # Memory-optimised config for Railway: cap native XGBoost threads.
        booster_any: Any = booster
        booster_any.set_param("nthread", str(max(1, int(os.getenv("XGB_NTHREAD", "2") or 2))))
        gc.collect()  # free any cyclic garbage from model initialisation

        _MODEL_CACHE["feature_cols"] = feature_cols
        _MODEL_CACHE["booster"] = booster
        _MODEL_CACHE["version"] = str(metadata.get("version") or "")
        _MODEL_CACHE["trained_at"] = str(metadata.get("trained_at") or "")
        _MODEL_CACHE["calibration_kind"] = str(metadata.get("calibration_kind") or "none")
        _MODEL_CACHE["calibration_x"] = list(metadata.get("calibration_x") or [])
        _MODEL_CACHE["calibration_y"] = list(metadata.get("calibration_y") or [])
        _MODEL_CACHE["metrics"] = dict(metadata.get("metrics") or {})
        _MODEL_CACHE["calibration_metrics"] = dict(
            metadata.get("calibration_metrics")
            or (_MODEL_CACHE["metrics"].get("calibration") if isinstance(_MODEL_CACHE["metrics"], dict) else {})
            or {}
        )
    except Exception as exc:  # pragma: no cover - defensive
        _MODEL_CACHE["error"] = f"model_load_failed:{type(exc).__name__}"


def _apply_probability_calibration(raw_probability: float) -> tuple[float, bool, str]:
    """Apply the model artifact's held-out calibration curve when available."""
    raw = max(0.0, min(1.0, float(raw_probability)))
    kind = str(_MODEL_CACHE.get("calibration_kind") or "none").lower()
    xs = _MODEL_CACHE.get("calibration_x") or []
    ys = _MODEL_CACHE.get("calibration_y") or []
    try:
        xs_f = [float(x) for x in xs]
        ys_f = [float(y) for y in ys]
        if kind in {"isotonic", "platt"} and len(xs_f) >= 2 and len(xs_f) == len(ys_f):
            calibrated = float(np.interp(raw, xs_f, ys_f, left=ys_f[0], right=ys_f[-1]))
            return max(0.0, min(1.0, calibrated)), True, f"{kind}:{_MODEL_CACHE.get('version') or 'unknown'}"
    except Exception as exc:
        logger.warning("[ml] probability calibration failed: %s", exc)
    return raw, False, "uncalibrated"


def reload_model(*, sync_durable: bool = True) -> dict[str, Any]:
    """Atomically clear and reload the active model after training or restore."""
    with _MODEL_RELOAD_LOCK:
        _MODEL_CACHE.update(
            {
                "loaded": False,
                "feature_cols": [],
                "booster": None,
                "path": None,
                "error": None,
                "version": "",
                "trained_at": "",
                "calibration_kind": "none",
                "calibration_x": [],
                "calibration_y": [],
                "metrics": {},
                "calibration_metrics": {},
            }
        )
        _load_model(sync_durable=sync_durable)
        status = {
            "loaded": bool(_MODEL_CACHE.get("booster") is not None),
            "version": str(_MODEL_CACHE.get("version") or ""),
            "trained_at": str(_MODEL_CACHE.get("trained_at") or ""),
            "error": _MODEL_CACHE.get("error"),
            "path": _MODEL_CACHE.get("path"),
        }
        logger.info("[ml_model_reload] %s", status)
        return status


def get_model_integrity_status(*, ensure_loaded: bool = True) -> dict[str, Any]:
    """Return fail-closed calibration evidence for readiness and execution gates."""
    if ensure_loaded:
        _load_model()
    metrics = dict(_MODEL_CACHE.get("calibration_metrics") or {})
    kind = str(_MODEL_CACHE.get("calibration_kind") or "none").lower()
    rows = int(metrics.get("validation_rows") or 0)
    min_rows = max(20, int(os.getenv("ML_MIN_CALIBRATION_VALIDATION_ROWS", "100") or 100))
    brier = metrics.get("calibrated_brier")
    ece = metrics.get("calibrated_ece")
    max_brier = float(os.getenv("ML_MAX_CALIBRATION_BRIER", "0.25") or 0.25)
    max_ece = float(os.getenv("ML_MAX_CALIBRATION_ECE", "0.10") or 0.10)
    curve_ok = bool(
        kind in {"isotonic", "platt"}
        and len(_MODEL_CACHE.get("calibration_x") or []) >= 2
        and len(_MODEL_CACHE.get("calibration_x") or []) == len(_MODEL_CACHE.get("calibration_y") or [])
    )
    validated = bool(
        metrics.get("validated")
        and curve_ok
        and rows >= min_rows
        and brier is not None
        and float(brier) <= max_brier
        and ece is not None
        and float(ece) <= max_ece
    )
    artifact_id = str(os.getenv("ML_CALIBRATION_ARTIFACT_ID") or "").strip()
    loaded = bool(_MODEL_CACHE.get("booster") is not None)
    return {
        "ok": bool(loaded and validated and artifact_id),
        "loaded": loaded,
        "version": str(_MODEL_CACHE.get("version") or ""),
        "trained_at": str(_MODEL_CACHE.get("trained_at") or ""),
        "calibration_kind": kind,
        "validation_rows": rows,
        "minimum_validation_rows": min_rows,
        "calibrated_brier": brier,
        "maximum_brier": max_brier,
        "calibrated_ece": ece,
        "maximum_ece": max_ece,
        "validated": validated,
        "artifact_id_configured": bool(artifact_id),
        "error": _MODEL_CACHE.get("error"),
    }


def reload_shadow_model(*, sync_durable: bool = True) -> dict[str, Any]:
    """Clear and reload the candidate model used for shadow inference."""
    with _MODEL_RELOAD_LOCK:
        _SHADOW_CACHE.update(
            {
                "loaded": False,
                "booster": None,
                "feature_cols": [],
                "name": "xgb_candidate",
                "version": None,
                "error": None,
                "metrics": {},
                "artifact_hash_sha256": "",
                "feature_schema_hash_sha256": "",
                "schema_version": 1,
                "training_run_id": "",
                "trained_at": "",
                "file_mtime_ns": None,
            }
        )
        _load_shadow_model(sync_durable=sync_durable)
        status = {
            "loaded": bool(_SHADOW_CACHE.get("booster") is not None),
            "version": _SHADOW_CACHE.get("version"),
            "error": _SHADOW_CACHE.get("error"),
            "path": str(
                os.getenv(
                    "ML_CANDIDATE_MODEL_PATH",
                    str(Path(__file__).parent.parent / "ml" / "model_candidate.json"),
                )
            ),
        }
        logger.info("[ml_shadow_model_reload] %s", status)
        return status


def _load_shadow_model(*, sync_durable: bool = True) -> None:
    shadow_path = os.getenv(
        "ML_CANDIDATE_MODEL_PATH",
        str(Path(__file__).parent.parent / "ml" / "model_candidate.json"),
    )
    p = Path(shadow_path)
    durable_sync_done = False
    if _SHADOW_CACHE.get("loaded"):
        if _SHADOW_CACHE.get("booster") is not None:
            if not sync_durable:
                return
            # Analytics may persist a fresh challenger while this long-running
            # engine process is still serving the previous one. The durable
            # restore helper is rate-limited, so this check is cheap between
            # sync intervals. Reload only when the candidate file actually
            # changes.
            previous_mtime = _SHADOW_CACHE.get("file_mtime_ns")
            _restore_durable_candidate_if_enabled(p)
            durable_sync_done = True
            try:
                current_mtime = int(p.stat().st_mtime_ns) if p.exists() else None
            except Exception:
                current_mtime = None
            if previous_mtime is not None and current_mtime == previous_mtime:
                return
            logger.info(
                "[ml-shadow] candidate artifact changed; hot reloading previous_mtime=%s current_mtime=%s",
                previous_mtime,
                current_mtime,
            )
            _SHADOW_CACHE.update(
                {
                    "loaded": False,
                    "booster": None,
                    "feature_cols": [],
                    "metrics": {},
                    "training_meta": {},
                    "artifact_hash_sha256": "",
                    "feature_schema_hash_sha256": "",
                    "schema_version": 1,
                    "training_run_id": "",
                    "trained_at": "",
                    "error": None,
                    "file_mtime_ns": None,
                }
            )
        else:
            # A candidate may be persisted by analytics after the engine starts.
            # Retry bounded durable synchronization instead of caching unavailable
            # challenger state forever.
            if not sync_durable or not _restore_durable_candidate_if_enabled(p):
                return
            durable_sync_done = True
            _SHADOW_CACHE.update(
                {
                    "loaded": False,
                    "booster": None,
                    "feature_cols": [],
                    "metrics": {},
                    "training_meta": {},
                    "artifact_hash_sha256": "",
                    "feature_schema_hash_sha256": "",
                    "schema_version": 1,
                    "training_run_id": "",
                    "trained_at": "",
                    "error": None,
                    "file_mtime_ns": None,
                }
            )
    _SHADOW_CACHE.update(
        {
            "loaded": True,
            "booster": None,
            "router": None,
            "feature_cols": [],
            "metrics": {},
            "training_meta": {},
            "artifact_hash_sha256": "",
            "feature_schema_hash_sha256": "",
            "schema_version": 1,
            "training_run_id": "",
            "trained_at": "",
            "error": None,
        }
    )
    if xgb is None:
        _SHADOW_CACHE["error"] = "xgboost_not_installed"
        return
    assert xgb is not None
    # Synchronize the latest durable candidate before trusting an image-baked
    # local file. Training validation can explicitly disable this so the
    # just-written local candidate cannot be overwritten by the older durable
    # candidate before it is persisted.
    if sync_durable and not durable_sync_done:
        _restore_durable_candidate_if_enabled(p)
    if not p.exists():
        _SHADOW_CACHE["error"] = f"model_missing:{p}"
        return
    try:
        booster, feature_cols, metadata, err = load_model_with_metadata(p, xgb)
        if err or booster is None or not feature_cols:
            _SHADOW_CACHE["error"] = err or "invalid_candidate_payload"
            return

        from ml.schema_version import get_feature_columns
        from ml.model_registry import compute_feature_schema_hash

        model_schema_hash = str(metadata.get("feature_schema_hash_sha256") or "").strip().lower()
        current_serving_features = get_feature_columns(
            int(metadata.get("schema_version") or 1) if model_schema_hash else None
        )
        serving_schema_hash = compute_feature_schema_hash(current_serving_features)
        model_schema_hash = str(metadata.get("feature_schema_hash_sha256") or "").strip().lower()
        if model_schema_hash and model_schema_hash != serving_schema_hash:
            logger.error(
                "[ml-shadow] feature schema hash mismatch! serving=%s model=%s", serving_schema_hash, model_schema_hash
            )
            _SHADOW_CACHE["error"] = "feature_schema_hash_mismatch_with_serving"
            return
        booster.set_param("nthread", str(int(os.getenv("XGB_NTHREAD", "2"))))
        _SHADOW_CACHE["booster"] = booster
        _SHADOW_CACHE["feature_cols"] = list(feature_cols)
        _SHADOW_CACHE["version"] = str(metadata.get("version") or "unknown")
        _SHADOW_CACHE["metrics"] = dict(metadata.get("metrics") or {})
        _SHADOW_CACHE["training_meta"] = dict(metadata.get("training_meta") or {})
        _SHADOW_CACHE["artifact_hash_sha256"] = str(metadata.get("artifact_hash_sha256") or "")
        _SHADOW_CACHE["feature_schema_hash_sha256"] = str(metadata.get("feature_schema_hash_sha256") or "")
        _SHADOW_CACHE["schema_version"] = int(metadata.get("schema_version") or 1)
        _SHADOW_CACHE["training_run_id"] = str(metadata.get("training_run_id") or "")
        _SHADOW_CACHE["trained_at"] = str(metadata.get("trained_at") or "")
        _SHADOW_CACHE["calibration_x"] = list(metadata.get("calibration_x") or [])
        _SHADOW_CACHE["calibration_y"] = list(metadata.get("calibration_y") or [])
        try:
            from ml.specialists import Router

            _SHADOW_CACHE["router"] = Router(metadata.get("specialists"))
        except Exception:
            _SHADOW_CACHE["router"] = None
        try:
            _SHADOW_CACHE["file_mtime_ns"] = int(p.stat().st_mtime_ns)
        except Exception:
            _SHADOW_CACHE["file_mtime_ns"] = None
    except Exception as exc:
        _SHADOW_CACHE["error"] = f"model_load_failed:{type(exc).__name__}"
        logger.warning("[ml-shadow] failed to load candidate model: %s", exc)


def score_shadow_signal(
    signal: Dict[str, Any],
    *,
    champion_probability: float | None = None,
    champion_model_key: str | None = None,
    champion_threshold: float | None = None,
    champion_passed: bool | None = None,
) -> dict[str, Any]:
    """Score one signal with the durable candidate without promoting it."""
    _load_shadow_model()
    booster = _SHADOW_CACHE.get("booster")
    feature_cols: List[str] = _SHADOW_CACHE.get("feature_cols") or []
    metrics = dict(_SHADOW_CACHE.get("metrics") or {})
    training_meta = dict(_SHADOW_CACHE.get("training_meta") or {})
    forward_gate = dict(training_meta.get("candidate_forward_gate") or {})
    champion_comparison = dict(training_meta.get("champion_comparison") or {})
    # The trainer sets this lease only after absolute quality,
    # calibration, lineage and champion non-inferiority gates have passed.
    # Treat the admission bit itself as the canonical governance invariant.
    recovery_veto_eligible = bool(forward_gate.get("required"))
    try:
        threshold = float(metrics.get("classification_threshold"))
    except Exception:
        threshold = 0.5
    threshold = max(0.05, min(0.95, threshold))
    if booster is None or not feature_cols:
        return {
            "available": False,
            "probability": None,
            "threshold": threshold,
            "passed": False,
            "version": _SHADOW_CACHE.get("version"),
            "error": _SHADOW_CACHE.get("error") or "candidate_unavailable",
        }
    x = _feature_vector(signal, feature_cols)
    if x is None:
        return {
            "available": False,
            "probability": None,
            "threshold": threshold,
            "passed": False,
            "version": _SHADOW_CACHE.get("version"),
            "error": "candidate_feature_vector_failed",
        }
    try:
        assert xgb is not None
        router = _SHADOW_CACHE.get("router")
        spec = None
        if router is not None and getattr(router, "models", None):
            # Asset-class specialist of the challenger (10 Nov 2026): same routing as serving.
            from ml.features import build_model_feature_values

            values = build_model_feature_values(signal, signal.get("_market_data") or {})
            spec = router.route(values)
        if spec is not None:
            probability, _calibrated = router.predict(spec, values)
            if spec.get("threshold") is not None:
                threshold = float(spec["threshold"])
            preds = [probability]
        else:
            dm = xgb.DMatrix(x, feature_names=feature_cols)
            preds = booster.predict(dm)
            del dm
        if preds is None or len(preds) == 0:
            raise ValueError("empty_candidate_prediction")
        probability = float(preds[0])
        if not 0.0 <= probability <= 1.0:
            raise ValueError("candidate_probability_out_of_range")
        edge_verdict = None
        from ml.edge_model import decide as _edge_decide, is_edge_model

        if spec is None and is_edge_model(metrics):
            # Same decision as serving would make (15 Nov 2026): calibrated, blended, on edge.
            import numpy as _np
            from ml.features import build_model_feature_values

            cx = list(_SHADOW_CACHE.get("calibration_x") or [])
            cy = list(_SHADOW_CACHE.get("calibration_y") or [])
            calibrated = float(_np.interp(probability, cx, cy)) if len(cx) >= 2 and len(cx) == len(cy) else probability
            edge_verdict = _edge_decide(metrics, calibrated,
                                        build_model_feature_values(signal, signal.get("_market_data") or {}))
            threshold = float(edge_verdict["threshold"])
        result = {
            "available": True,
            "probability": probability,
            "threshold": threshold,
            "passed": bool(edge_verdict["passed"]) if edge_verdict is not None else probability >= threshold,
            "edge": None if edge_verdict is None else edge_verdict["edge"],
            "decision_rule": "edge" if edge_verdict is not None else "probability",
            "version": _SHADOW_CACHE.get("version"),
            "artifact_hash_sha256": _SHADOW_CACHE.get("artifact_hash_sha256"),
            "feature_schema_hash_sha256": _SHADOW_CACHE.get("feature_schema_hash_sha256"),
            "schema_version": _SHADOW_CACHE.get("schema_version"),
            "training_run_id": _SHADOW_CACHE.get("training_run_id"),
            "trained_at": _SHADOW_CACHE.get("trained_at"),
            "candidate_forward_required": bool(forward_gate.get("required")),
            "champion_comparison_reason": str(champion_comparison.get("reason") or ""),
            "recovery_veto_eligible": recovery_veto_eligible,
            "error": None,
        }
        result["champion_probability"] = champion_probability
        result["champion_model_key"] = champion_model_key
        result["champion_threshold"] = champion_threshold
        result["champion_passed"] = champion_passed
        _persist_candidate_forward_observation(signal, result)
        return result
    except Exception as exc:
        return {
            "available": False,
            "probability": None,
            "threshold": threshold,
            "passed": False,
            "version": _SHADOW_CACHE.get("version"),
            "error": type(exc).__name__,
        }


_CANDIDATE_FORWARD_SEEN: dict[str, float] = {}
_CANDIDATE_FORWARD_LOCK = threading.Lock()


def _candidate_forward_observation_key(
    signal: Dict[str, Any],
    candidate: dict[str, Any],
) -> str:
    import hashlib

    artifact = str(candidate.get("artifact_hash_sha256") or "").strip().lower()
    fingerprint = str(signal.get("fingerprint") or "").strip().lower()
    candle_timestamp = str(signal.get("candle_timestamp") or "").strip()
    if not fingerprint:
        raw = "|".join(
            [
                str(signal.get("asset") or "").upper(),
                str(signal.get("timeframe") or "").lower(),
                str(signal.get("direction") or "").lower(),
                str(signal.get("entry") or ""),
                str(signal.get("stop_loss") or signal.get("stop") or ""),
                str(signal.get("take_profit") or signal.get("targets") or ""),
                candle_timestamp,
            ]
        )
        fingerprint = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    return hashlib.sha256(f"{artifact}|{fingerprint}|{candle_timestamp}".encode("utf-8")).hexdigest()


def _persist_candidate_forward_observation(
    signal: Dict[str, Any],
    candidate: dict[str, Any],
) -> None:
    """Queue one outcome-trackable challenger observation without affecting serving."""
    if not candidate.get("available"):
        return
    if str(os.getenv("REJECTION_LOG_WRITE_ENABLED", "1") or "1").strip().lower() not in {
        "1", "true", "yes", "on",
    }:
        candidate["observation_status"] = "disabled_by_configuration"
        return
    artifact_hash = str(candidate.get("artifact_hash_sha256") or "").strip()
    if not artifact_hash:
        logger.warning("[ml-shadow] candidate forward observation skipped: artifact hash missing")
        return

    entry = _num(signal.get("entry") or signal.get("close_price"), 0.0)
    stop = _num(signal.get("stop_loss") or signal.get("stop"), 0.0)
    take_profit = signal.get("take_profit") or signal.get("targets") or signal.get("tp_levels")
    if entry <= 0 or stop <= 0 or not take_profit:
        return

    observation_key = _candidate_forward_observation_key(signal, candidate)
    now_mono = time.monotonic()
    dedup_ttl = max(
        60.0,
        float(
            os.getenv(
                "ML_CANDIDATE_FORWARD_DEDUP_SECONDS",
                "21600",
            )
            or 21600
        ),
    )
    with _CANDIDATE_FORWARD_LOCK:
        last_seen = float(_CANDIDATE_FORWARD_SEEN.get(observation_key) or 0.0)
        if last_seen and now_mono - last_seen < dedup_ttl:
            candidate["observation_status"] = "duplicate_in_process"
            return
        _CANDIDATE_FORWARD_SEEN[observation_key] = now_mono
        # A busy market can fill the cap before any entry expires.
        while len(_CANDIDATE_FORWARD_SEEN) > 4096:
            _CANDIDATE_FORWARD_SEEN.pop(next(iter(_CANDIDATE_FORWARD_SEEN)))

    def release_claim():
        with _CANDIDATE_FORWARD_LOCK:
            if _CANDIDATE_FORWARD_SEEN.get(observation_key) == now_mono:
                _CANDIDATE_FORWARD_SEEN.pop(observation_key, None)

    try:
        from engine.signal_deduplicator import get_ml_rejection_tracker
        from utils.async_runner import submit_background_coro

        from ml.features import build_model_feature_values

        aligned_features = build_model_feature_values(
            signal,
            signal.get("_market_data") or {},
        )
        features = {
            "rejection_type": "candidate_shadow",
            "candidate_observation_key": observation_key,
            "candidate_artifact_hash_sha256": artifact_hash,
            "candidate_feature_schema_hash_sha256": str(candidate.get("feature_schema_hash_sha256") or ""),
            "candidate_schema_version": int(candidate.get("schema_version") or 1),
            "candidate_training_run_id": str(candidate.get("training_run_id") or ""),
            "candidate_trained_at": str(candidate.get("trained_at") or ""),
            "candidate_model_version": str(candidate.get("version") or ""),
            "candidate_probability": float(candidate.get("probability") or 0.0),
            "candidate_threshold": float(candidate.get("threshold") or 0.0),
            "candidate_passed": bool(candidate.get("passed")),
            "champion_probability": candidate.get("champion_probability"),
            "champion_model_key": candidate.get("champion_model_key"),
            "champion_threshold": candidate.get("champion_threshold"),
            "champion_passed": candidate.get("champion_passed"),
            "asset_class_enc": aligned_features.get("asset_class_enc"),
            "adx": signal.get("adx"),
            "adx_normalized": aligned_features.get("adx_normalized"),
            "confluence_score": signal.get("confluence_score"),
            "preview_score": signal.get("_preview_score"),
            "strategy_name": signal.get("strategy_name"),
            "regime": signal.get("regime"),
            "rr_ratio": signal.get("rr_ratio") or signal.get("rr_estimate"),
            "source": "candidate_forward_shadow",
        }
        persist_coro = get_ml_rejection_tracker().persist_rejection(
            asset=str(signal.get("asset") or ""),
            timeframe=str(signal.get("timeframe") or "1h"),
            direction=str(signal.get("direction") or "long"),
            entry_price=entry,
            stop_loss=stop,
            take_profit_levels=take_profit,
            ml_probability=float(candidate.get("probability") or 0.0),
            rejection_reason="candidate_shadow_observation",
            features=features,
            rejection_type="candidate_shadow",
            signal_id=(str(signal.get("signal_id")) if signal.get("signal_id") else None),
        )
        try:
            future = submit_background_coro(
                persist_coro,
                label="ml_candidate_forward_observation",
            )
        except Exception:
            try:
                persist_coro.close()
            except Exception:
                pass
            release_claim()
            raise

        def _release_dedup_on_failure(done_future):
            try:
                queued = done_future.result()
                if queued is not True:
                    release_claim()
            except BaseException:
                release_claim()

        future.add_done_callback(_release_dedup_on_failure)
        candidate["observation_status"] = "submitted_not_yet_durable"
    except Exception as exc:
        release_claim()
        candidate["observation_status"] = "submission_failed"
        logger.warning(
            "[ml-shadow] candidate forward observation persist failed error=%s",
            type(exc).__name__,
        )


def _persist_shadow_prediction(
    signal: Dict[str, Any], prob: float, schema_ok: bool, prob_source: str = "model"
) -> None:
    """Persist shadow prediction to database.

    Args:
        signal: The signal dict containing asset, timeframe, etc.
        prob: The probability score from the model (can be 0.0 or None)
        schema_ok: Whether the feature schema was valid
        prob_source: Where the probability came from (model, default_zero, no_model, etc.)
    """
    try:
        from utils.async_runner import run_sync
        from db.session import get_session
        from db.models import MLShadowPrediction

        async def _save():
            async with get_session() as session:
                # Always persist even if prob is 0 or None - to track the prediction attempt
                prob_value = float(prob) if prob is not None else 0.0
                row = MLShadowPrediction(
                    signal_id=str(signal.get("signal_id") or "") or None,
                    model_name=str(_SHADOW_CACHE.get("name") or "xgb_candidate"),
                    model_version=str(_SHADOW_CACHE.get("version") or "unknown"),
                    probability=prob_value,
                    is_shadow=True,
                    feature_schema_ok=bool(schema_ok),
                    meta={
                        "asset": signal.get("asset"),
                        "timeframe": signal.get("timeframe"),
                        "source": prob_source,
                        "signal_entry": signal.get("entry"),
                        "signal_score": signal.get("score"),
                    },
                )
                session.add(row)
                await session.commit()
                logger.info(
                    "[ml-shadow] persisted prediction asset=%s prob=%.3f source=%s schema_ok=%s",
                    signal.get("asset"),
                    prob_value,
                    prob_source,
                    schema_ok,
                )

        run_sync(_save(), timeout=15)
    except Exception as exc:
        logger.warning("[ml-shadow] persist failed: %s", exc)


def _feature_vector(signal: Dict[str, Any], feature_cols: Iterable[str]) -> Optional[np.ndarray]:
    try:
        from ml.features import build_model_feature_values

        values = build_model_feature_values(signal, signal.get("_market_data") or {})
        missing = [col for col in feature_cols if col not in values]
        if missing:
            preview = ",".join(missing[:8])
            suffix = f" (+{len(missing) - 8} more)" if len(missing) > 8 else ""
            logger.warning("[ml] schema mismatch: missing features=%s%s", preview, suffix)
            strict_schema = str(os.getenv("ML_STRICT_SCHEMA", "0")).strip().lower() in {"1", "true", "yes", "on"}
            if strict_schema:
                logger.error(
                    "[ml] strict schema rejection: missing=%s%s asset=%s",
                    preview,
                    suffix,
                    signal.get("asset"),
                )
                return None
        vec = [float(values.get(col, 0.0)) for col in feature_cols]
        return np.asarray([vec], dtype=np.float32)
    except Exception as exc:
        logger.warning(
            "[ml] feature vector exception asset=%s error=%s",
            signal.get("asset"),
            type(exc).__name__,
        )
        return None


def score_signal(signal: Dict[str, Any]) -> Optional[float]:
    """Return ML probability (0-1) for a signal or None if unavailable.

    Always attempts to persist shadow prediction, even on failure, to track all signal attempts.
    """

    _load_model()
    booster = _MODEL_CACHE.get("booster")
    feature_cols: List[str] = _MODEL_CACHE.get("feature_cols") or []

    shadow_mode = str(os.getenv("ML_SHADOW_MODE", "1")).strip().lower() in {"1", "true", "yes", "on"}

    # Handle case where main model is not available
    if booster is None or not feature_cols:
        model_status = _MODEL_CACHE.get("error", "not_loaded")
        logger.warning("[ml] model not available: %s", model_status)
        # Still try to persist a shadow prediction with 0.0 if shadow mode enabled
        if shadow_mode:
            _persist_shadow_prediction(signal, 0.0, schema_ok=False, prob_source=f"no_model:{model_status}")
        return None

    x = _feature_vector(signal, feature_cols)
    if x is None:
        logger.warning("[ml] feature vector creation failed for asset=%s", signal.get("asset"))
        if shadow_mode:
            _persist_shadow_prediction(signal, 0.0, schema_ok=False, prob_source="feature_vector_failed")
        return None

    try:
        assert xgb is not None
        dm = xgb.DMatrix(x, feature_names=feature_cols)
        preds = booster.predict(dm)
        del dm  # release DMatrix immediately
        gc.collect()  # free cyclic garbage after inference
        if preds is None or len(preds) == 0:
            logger.warning("[ml] prediction returned empty for asset=%s", signal.get("asset"))
            if shadow_mode:
                _persist_shadow_prediction(signal, 0.0, schema_ok=True, prob_source="empty_prediction")
            return None
        raw_prob = float(preds[0])
        if raw_prob < 0 or raw_prob > 1:
            logger.warning("[ml] probability out of range: %.3f for asset=%s", raw_prob, signal.get("asset"))
            if shadow_mode:
                _persist_shadow_prediction(signal, 0.0, schema_ok=True, prob_source="out_of_range")
            return None
        prob, calibrated, calibration_version = _apply_probability_calibration(raw_prob)
        try:
            from ml.live_reliability import correct as _live_correct

            prob = _live_correct(raw_prob, prob, str(_MODEL_CACHE.get("trained_at") or ""))
        except Exception:
            logger.debug("[ml] live reliability unavailable", exc_info=True)
        signal["ml_probability_raw"] = raw_prob
        signal["ml_probability_calibrated"] = prob if calibrated else None
        signal["ml_calibration_version"] = calibration_version if calibrated else None
        calibration_metrics = dict(_MODEL_CACHE.get("calibration_metrics") or {})
        calibration_validated = bool(calibrated and calibration_metrics.get("validated"))
        signal["ml_probability_is_calibrated"] = bool(calibrated)
        signal["ml_calibration_validated"] = calibration_validated
        signal["ml_calibration_validation_rows"] = int(calibration_metrics.get("validation_rows") or 0)
        signal["ml_calibration_brier"] = calibration_metrics.get("calibrated_brier")
        signal["ml_calibration_ece"] = calibration_metrics.get("calibrated_ece")
        logger.info(
            "[ml] scored asset=%s raw_prob=%.3f probability=%.3f calibrated=%s version=%s",
            signal.get("asset"),
            raw_prob,
            prob,
            calibrated,
            calibration_version,
        )

        # Shadow mode: evaluate candidate model silently and persist
        if shadow_mode:
            try:
                _load_shadow_model()
                sh_booster = _SHADOW_CACHE.get("booster")
                sh_cols: List[str] = _SHADOW_CACHE.get("feature_cols") or []

                if sh_booster is not None and sh_cols:
                    # Shadow model loaded - use it for prediction
                    x_shadow = _feature_vector(signal, sh_cols)
                    schema_ok = x_shadow is not None
                    if x_shadow is not None:
                        assert xgb is not None
                        dm_shadow = xgb.DMatrix(x_shadow, feature_names=sh_cols)
                        sh_preds = sh_booster.predict(dm_shadow)
                        if sh_preds is not None and len(sh_preds) > 0:
                            _persist_shadow_prediction(
                                signal, float(sh_preds[0]), schema_ok=schema_ok, prob_source="shadow_model"
                            )
                        else:
                            _persist_shadow_prediction(
                                signal, prob, schema_ok=schema_ok, prob_source="fallback_to_main"
                            )
                    else:
                        _persist_shadow_prediction(signal, prob, schema_ok=False, prob_source="shadow_feature_fail")
                else:
                    # No shadow model - still persist with main model probability
                    _persist_shadow_prediction(signal, prob, schema_ok=True, prob_source="main_model_no_shadow")
            except Exception as shadow_exc:
                logger.warning("[ml-shadow] scoring error: %s", shadow_exc)
                # Still persist with main model probability to track the attempt
                _persist_shadow_prediction(
                    signal, prob, schema_ok=True, prob_source=f"shadow_error:{type(shadow_exc).__name__}"
                )
        return prob
    except Exception as exc:
        logger.warning("[ml] scoring exception: %s", exc)
        if shadow_mode:
            _persist_shadow_prediction(signal, 0.0, schema_ok=True, prob_source=f"exception:{type(exc).__name__}")
        return None


def scored_signals_with_ml(signals: Iterable[Dict[str, Any]], threshold: float | None = None) -> list[Dict[str, Any]]:
    """Attach ML probability to each signal and mark pass/fail by threshold.

    Fail-open: if ML is unavailable, signals are returned with ml_pass=True.
    If threshold is None, ML results are advisory only (ml_pass=True).
    """
    scored: list[Dict[str, Any]] = []
    for sig in signals or []:
        prob = score_signal(sig)
        out = dict(sig)
        if prob is None:
            out["ml_probability"] = None
            out["ml_pass"] = True
        else:
            out["ml_probability"] = float(prob)
            out["ml_probability_raw"] = sig.get("ml_probability_raw")
            out["ml_probability_calibrated"] = sig.get("ml_probability_calibrated")
            out["ml_calibration_version"] = sig.get("ml_calibration_version")
            out["ml_probability_is_calibrated"] = bool(sig.get("ml_probability_is_calibrated"))
            if threshold is None:
                out["ml_pass"] = True
            else:
                out["ml_pass"] = float(prob) >= float(threshold)
        scored.append(out)
    return scored


# Backward-compatible helpers (used by other modules)
def get_strategy_weights() -> Dict[str, float]:
    raw = (os.getenv("STRATEGY_WEIGHTS_JSON") or os.getenv("STRATEGY_WEIGHTS") or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
        weights: Dict[str, float] = {}
        if isinstance(payload, dict):
            for key, value in payload.items():
                try:
                    weights[str(key)] = float(value)
                except Exception:
                    continue
        return weights
    except Exception:
        weights = {}
        for item in raw.split(","):
            if ":" not in item:
                continue
            name, val = item.split(":", 1)
            try:
                weights[name.strip()] = float(val)
            except Exception:
                continue
        return weights


def get_regime_strategies() -> Dict[str, list[str]]:
    raw = (os.getenv("REGIME_STRATEGIES_JSON") or os.getenv("REGIME_STRATEGIES") or "").strip()
    if not raw:
        return {}
    try:
        payload = json.loads(raw)
        mapping: Dict[str, list[str]] = {}
        if isinstance(payload, dict):
            for key, value in payload.items():
                try:
                    mapping[str(key)] = [str(item).strip() for item in (value or []) if str(item).strip()]
                except Exception:
                    continue
        return mapping
    except Exception:
        mapping: Dict[str, list[str]] = {}
        for item in raw.split(";"):
            if ":" not in item:
                continue
            regime, strategies = item.split(":", 1)
            mapping[str(regime).strip()] = [s.strip() for s in strategies.split(",") if s.strip()]
        return mapping


def weekly_job() -> bool:
    """Run weekly ML retrain job if enabled."""
    if str(os.getenv("ML_WEEKLY_RETRAIN_ENABLED", "0")).strip().lower() not in {"1", "true", "yes", "on"}:
        return False
    try:
        from ml.retrain import retrain_model
        from utils.async_runner import run_sync  # type: ignore[import-untyped]

        return bool(run_sync(retrain_model(), timeout=1200.0))
    except Exception:
        return False


def adjust_weight_based_on_performance(perf: Optional[Dict[str, Any]]) -> Optional[float]:
    """Adjust strategy weight based on recent performance.

    Minimal backward-compatible helper: return None when no performance
    data is provided. Real implementation will use CV and smoothing.
    """
    if perf is None:
        return None
    # No-op by design for now
    return None


def disable_strategies_with_drawdown() -> list[str]:
    """Disable strategies when drawdown thresholds exceeded.

    Reads STRATEGY_DRAWDOWN_DISABLE_LIST (comma-separated) to allow ops-driven
    disables without code changes. Returns an empty list when nothing is set.
    """
    raw = (os.getenv("STRATEGY_DRAWDOWN_DISABLE_LIST") or "").strip()
    if not raw:
        return []
    return [s.strip() for s in raw.split(",") if s.strip()]


def _strategy_perf_key(name: str) -> str:
    return f"ml:strategy_perf:{str(name or '').strip().lower()}"


def _strategy_weight_key(name: str) -> str:
    return f"ml:strategy_weight:{str(name or '').strip().lower()}"


def _safe_float(value: Any, default: float = 0.0) -> float:
    try:
        return float(value if value is not None else default)
    except Exception:
        return float(default)


def _weight_from_performance(perf: Dict[str, Any]) -> float:
    """Convert rolling performance into a normalized weight.

    The formula intentionally rewards a mix of win rate, expectancy, and
    signal frequency. This avoids overfitting to one lucky large winner.
    """

    if not perf:
        return 1.0
    win_rate = max(0.0, min(1.0, _safe_float(perf.get("win_rate"), 0.5)))
    expectancy = _safe_float(perf.get("expectancy"), 0.0)
    avg_rr = max(0.0, _safe_float(perf.get("avg_rr"), 1.0))
    trades = max(0.0, _safe_float(perf.get("trades"), 0.0))
    recent_trades = max(0.0, _safe_float(perf.get("recent_trades"), trades))
    if trades <= 0:
        return 1.0

    trade_confidence = min(1.0, recent_trades / 50.0)
    expectancy_term = 1.0 + max(-0.4, min(0.6, expectancy / 10.0))
    rr_term = 0.8 + min(0.4, avg_rr / 10.0)
    base = (0.45 * win_rate) + (0.25 * trade_confidence) + (0.15 * expectancy_term) + (0.15 * rr_term)
    return max(0.25, min(2.0, base * 1.25))


async def update_strategy_weight(strategy_name: str, perf: Optional[Dict[str, Any]]) -> float:
    """Persist a rolling strategy weight derived from live performance.

    The cache is stored in Postgres-backed runtime state when available, and is
    also mirrored in-process so the ranking layer can consume it cheaply.
    """

    weight = _weight_from_performance(perf or {})
    name = str(strategy_name or "").strip()
    if not name:
        return weight
    cache_key = name.lower()
    _STRATEGY_WEIGHT_CACHE.setdefault("weights", {})[cache_key] = {
        "weight": float(weight),
        "updated_at": now_utc_naive().isoformat(),
        "name": name,
    }
    _STRATEGY_WEIGHT_CACHE["updated_at"] = now_utc_naive().isoformat()

    try:
        from core.redis_state import state

        payload = {
            "strategy_name": name,
            "weight": float(weight),
            "perf": dict(perf or {}),
            "updated_at": now_utc_naive().isoformat(),
        }
        state.set_sync(_strategy_weight_key(name), json.dumps(payload), ex=7 * 24 * 3600)
    except Exception:
        pass

    return float(weight)


def get_live_strategy_weight(strategy_name: str, default: float = 1.0) -> float:
    name = str(strategy_name or "").strip()
    if not name:
        return float(default)
    cache_key = name.lower()

    cached = _STRATEGY_WEIGHT_CACHE.get("weights", {}).get(cache_key)
    if isinstance(cached, dict):
        try:
            return float(cached.get("weight", default))
        except Exception:
            return float(default)

    try:
        from core.redis_state import state

        raw = state.get_sync(_strategy_weight_key(name))
        if raw:
            payload = json.loads(raw)
            if isinstance(payload, dict):
                weight = _safe_float(payload.get("weight"), default)
                _STRATEGY_WEIGHT_CACHE.setdefault("weights", {})[cache_key] = {
                    "weight": weight,
                    "updated_at": payload.get("updated_at"),
                    "name": name,
                }
                return weight
    except Exception:
        pass
    return float(default)


def get_strategy_weight_map() -> Dict[str, float]:
    weights = {}
    try:
        for name, payload in (_STRATEGY_WEIGHT_CACHE.get("weights") or {}).items():
            if isinstance(payload, dict):
                label = str(payload.get("name") or name)
                weights[label] = float(payload.get("weight", 1.0))
    except Exception:
        pass
    return weights
