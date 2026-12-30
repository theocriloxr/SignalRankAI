import os
import json
import base64
import time
from pathlib import Path
import logging

import numpy as np

try:
    import psycopg2
except Exception:  # pragma: no cover
    psycopg2 = None

from ml.schema_version import (
    get_critical_features,
    migrate_feature_payload,
    normalize_model_payload,
    strict_feature_schema_enabled,
)

try:
    import xgboost as xgb  # type: ignore
except Exception:  # pragma: no cover
    xgb = None

# Use absolute path relative to project root so it works both locally and on Railway
PROJECT_ROOT = Path(__file__).parent.parent
DEFAULT_MODEL_PATH = str(PROJECT_ROOT / "ml" / "model.json")


def _resolve_model_path() -> str:
    """Resolve model path from supported env names.

    Priority:
    1) ML_MODEL_PATH (current)
    2) XGBOOST_MODEL_PATH (legacy/compat)
    3) default project model path
    """
    return os.getenv("ML_MODEL_PATH") or os.getenv("XGBOOST_MODEL_PATH") or DEFAULT_MODEL_PATH


MODEL_PATH = _resolve_model_path()
logger = logging.getLogger(__name__)
_DURABLE_SYNC_STATE = {"last_attempt": 0.0}


def _sync_durable_model_if_due(path: str) -> bool:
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
    if now - float(_DURABLE_SYNC_STATE.get("last_attempt") or 0.0) < interval:
        return False
    _DURABLE_SYNC_STATE["last_attempt"] = now
    try:
        from ml.artifact_store import restore_active_model_artifact_from_database_sync

        restored = restore_active_model_artifact_from_database_sync(
            path,
            model_name="primary",
            connect_timeout_seconds=int(os.getenv("ML_DURABLE_ARTIFACT_DB_CONNECT_TIMEOUT_SECONDS", "5") or 5),
        )
        if restored:
            logger.info("[ml] MLFilter synchronized durable primary artifact")
        return bool(restored)
    except Exception as exc:
        logger.warning("[ml] MLFilter durable sync skipped error=%s", type(exc).__name__)
        return False


def calculate_dynamic_threshold(base_threshold: float, current_auc: float, target_auc: float = 0.85) -> float:
    """Adjust an ML threshold based on current model AUC."""
    try:
        base_threshold = float(base_threshold)
        current_auc = float(current_auc)
        target_auc = float(target_auc)
    except Exception:
        return float(base_threshold or 0.5)
    if current_auc <= 0.50:
        logger.warning("[ml] Model AUC %.3f <= 0.50; using strict threshold", current_auc)
        return 0.99
    if current_auc >= 0.95:
        return max(0.10, base_threshold * 0.8)
    dynamic_threshold = base_threshold * (target_auc / max(current_auc, 1e-9))
    return max(max(0.10, base_threshold * 0.5), min(min(0.70, base_threshold * 1.5), dynamic_threshold))


def get_current_model_auc() -> float | None:
    """Fetch the latest model AUC from Redis if configured."""
    try:
        import redis as redis_client

        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            return None
        client = redis_client.from_url(redis_url, decode_responses=True)
        try:
            auc = client.get("ml:model:auc")
        finally:
            client.close()
        return float(auc) if auc is not None else None
    except Exception as exc:
        logger.debug("[ml] failed to fetch model AUC: %s", exc)
        return None


def _env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return bool(default)
    return raw.strip().lower() in {"1", "true", "yes", "y", "on"}


def _fail_closed_on_unavailable() -> bool:
    """Whether missing/broken ML evidence must veto a filtered candidate."""
    return _env_bool("ML_FAIL_CLOSED_ON_UNAVAILABLE", False)


def _ml_enabled() -> bool:
    """ML switch with strict compatibility alias handling."""
    from core.env import env_bool_alias

    return env_bool_alias("ML_ENABLED", "ENABLE_ML", default=True)


def _runtime_state_model_payload() -> dict | None:
    if psycopg2 is None:
        return None
    try:
        from config import resolve_database_url

        dsn = resolve_database_url(async_driver=False) or ""
    except Exception:
        dsn = ""
    if not dsn:
        return None
    key = (os.getenv("ML_MODEL_RUNTIME_STATE_KEY") or "ml:model:primary").strip() or "ml:model:primary"
    try:
        conn = psycopg2.connect(dsn, connect_timeout=3)
        conn.autocommit = True
        try:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT value FROM runtime_state WHERE key=%s AND (expires_at IS NULL OR expires_at > NOW())",
                    (key,),
                )
                row = cur.fetchone()
                if not row or row[0] is None or not isinstance(row[0], dict):
                    return None
                payload = row[0].get("payload")
                return payload if isinstance(payload, dict) else None
        finally:
            conn.close()
    except Exception:
        return None


class MLFilter:
    def __init__(self):
        # Opt-in ML filtering; default off to avoid blocking signals when a model
        # is missing, mis-specified, or features are not aligned.
        if not _ml_enabled():
            self.active = False
            self.model = None
            self.feature_cols = None
            return

        # If the dependency isn't installed, fail open (do not block signals).
        if xgb is None:
            self.active = False
            self.model = None
            self.feature_cols = None
            return

        self.model = None
        self.feature_cols = None
        self.schema_version = None
        self.model_format_version = None
        self.feature_encoding_version = None
        self.calibration_x = None
        self.calibration_y = None
        self.calibration_kind = None
        self.metrics = {}
        self.classification_threshold = None
        self.last_raw_probability = None
        self.model_key = ""
        try:
            model_data = None
            model_path = _resolve_model_path()
            _sync_durable_model_if_due(model_path)
            try:
                with open(model_path, "r") as f:
                    model_data = normalize_model_payload(json.load(f))
            except Exception:
                model_data = None

            if not model_data:
                db_payload = _runtime_state_model_payload()
                if isinstance(db_payload, dict):
                    model_data = normalize_model_payload(db_payload)

            if not model_data:
                self.active = False
                return

            # Extract metadata and model bytes
            model_b64 = model_data.get("model_bytes_b64")
            self.feature_cols = model_data.get("feature_cols", [])
            self.schema_version = model_data.get("schema_version")
            self.model_format_version = model_data.get("model_format_version")
            self.feature_encoding_version = str(model_data.get("feature_encoding_version") or "")
            self.calibration_kind = str(model_data.get("calibration_kind") or "")
            self.calibration_x = model_data.get("calibration_x") or []
            self.calibration_y = model_data.get("calibration_y") or []
            self.metrics = dict(model_data.get("metrics") or {})
            self.model_key = str(model_data.get("trained_at") or "")
            try:
                raw_threshold = self.metrics.get("classification_threshold")
                self.classification_threshold = float(raw_threshold) if raw_threshold is not None else None
            except Exception:
                self.classification_threshold = None

            if not model_b64:
                self.active = False
                return

            if _env_bool("ML_REQUIRE_FEATURE_ENCODING_CONTRACT", False):
                from ml.features import FEATURE_ENCODING_VERSION

                if self.feature_encoding_version != FEATURE_ENCODING_VERSION:
                    logger.warning(
                        "[ml] model encoding contract mismatch expected=%s actual=%s",
                        FEATURE_ENCODING_VERSION,
                        self.feature_encoding_version or "missing",
                    )
                    self.active = False
                    return

            # Decode base64 and load model directly from bytes (ubj format)
            model_bytes = base64.b64decode(model_b64)
            booster = xgb.Booster()
            booster.load_model(bytearray(model_bytes))  # Load directly from memory
            self.model = booster
            self.active = True
            # Asset-class specialists that passed the gates on their own class (10 Nov 2026).
            try:
                from ml.specialists import Router

                self.specialists = Router(model_data.get("specialists"))
            except Exception:
                self.specialists = None

            if str(os.getenv("RAILWAY_SERVICE_NAME") or "").strip() and MODEL_PATH == DEFAULT_MODEL_PATH:
                logger.warning(
                    "[ml] using local model path on Railway; ensure runtime_state backup key is populated for durability"
                )

        except Exception as e:
            self.active = False
            self.model = None
            self.feature_cols = None
            logger.warning("[ml] inference model init failed; fail-open mode active: %s", e)

    def _apply_calibration(self, probability: float) -> float:
        try:
            xs = [float(x) for x in (self.calibration_x or [])]
            ys = [float(y) for y in (self.calibration_y or [])]
            if len(xs) >= 2 and len(xs) == len(ys):
                return float(np.interp(float(probability), xs, ys, left=ys[0], right=ys[-1]))
        except Exception:
            pass
        return float(probability)

    def _live_corrected(self, raw_probability: float, probability: float) -> float:
        """The probability shown and logged, held to this model's own live record (lowered only)."""
        try:
            from ml.live_reliability import correct

            return correct(raw_probability, probability, self.model_key)
        except Exception:
            return float(probability)

    def recommended_raw_threshold(self) -> float | None:
        """Return the model-certified decision threshold in raw-model space."""
        try:
            value = float(self.classification_threshold)
        except Exception:
            return None
        if not 0.0 < value < 1.0:
            return None
        return value

    @staticmethod
    def raw_probability_passes(raw_probability: float, threshold: float | None) -> bool:
        if threshold is None:
            return True
        return float(raw_probability) >= float(threshold)

    def ml_filter(self, features, threshold: float | None = None):
        """
        Filter signals through ML model.

        Args:
            features: dict of feature_name -> value
            threshold: optional confidence threshold (None = advisory only)

        Returns:
            (approved: bool, probability: float | None)
        """
        if not self.active or self.model is None:
            return (not _fail_closed_on_unavailable()), None

        self.last_specialist = None
        router = getattr(self, "specialists", None)
        spec = router.route(features if isinstance(features, dict) else {}) if router is not None else None
        if spec is not None:
            try:
                from ml.specialists import Router

                payload = migrate_feature_payload(dict(features), list(spec["feature_cols"]), strict=False)
                raw_prob, prob = Router.predict(spec, payload)
                self.last_raw_probability = raw_prob
                self.last_specialist = spec["name"]
                if threshold is None:
                    return True, float(prob)
                # A specialist is certified with its own threshold on its own class.
                cut = spec["threshold"] if spec["threshold"] is not None else float(threshold)
                return self.raw_probability_passes(raw_prob, cut), float(prob)
            except Exception as exc:
                logger.warning("[ml] specialist %s failed; global model used error=%s", spec.get("name"),
                               type(exc).__name__)

        try:
            # Map input features to model's expected feature order
            normalized = migrate_feature_payload(
                features if isinstance(features, dict) else {},
                list(self.feature_cols or []),
                strict=strict_feature_schema_enabled() and int(self.schema_version or 1) >= 3,
                critical_features=get_critical_features(int(self.schema_version or 1)),
            )
            try:
                from ml.live_drift import record_live_feature_vector

                record_live_feature_vector(normalized)
            except Exception:
                pass

            feature_vector = []
            for col in self.feature_cols or []:
                feature_vector.append(float(normalized.get(col, 0.0)))

            if not feature_vector:
                return (not _fail_closed_on_unavailable()), None

            import numpy as np

            dmatrix = xgb.DMatrix(
                np.array([feature_vector], dtype=np.float32),
                feature_names=list(self.feature_cols or []),
            )
            raw_prob = float(self.model.predict(dmatrix)[0])
            self.last_raw_probability = raw_prob
            prob = self._apply_calibration(raw_prob)
            if threshold is None:
                return True, float(prob)
            try:
                thresh_val = float(threshold)
            except Exception:
                thresh_val = None
            if thresh_val is None:
                return True, float(prob)
            try:
                from ml.live_drift import record_live_prediction

                record_live_prediction(raw_prob, prob, thresh_val)
            except Exception:
                pass
            from ml.edge_model import decide as _edge_decide, is_edge_model

            if is_edge_model(self.metrics):
                # Edge model: blend the track record with the calibrated estimate and take the
                # setup only when it beats this setup's own break-even rate (15 Nov 2026).
                verdict = _edge_decide(self.metrics, float(prob), normalized)
                self.last_edge = verdict
                return bool(verdict["passed"]), self._live_corrected(raw_prob, float(verdict["probability"]))
            # Training selects the classification cutoff in raw model space.
            # Keep the accept/reject decision in that same space; calibrated
            # probability remains the confidence exposed downstream.
            approved = self.raw_probability_passes(raw_prob, thresh_val)
            return approved, self._live_corrected(raw_prob, float(prob))
        except Exception as exc:
            if _fail_closed_on_unavailable():
                logger.warning(
                    "[ml] inference unavailable; fail-closed veto active error=%s",
                    type(exc).__name__,
                )
                return False, None
            return True, None
