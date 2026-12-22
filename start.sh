#!/bin/sh
# Canonical SignalRankAI deployment entrypoint.
set -eu

# Release images contain their complete locked runtime. Installing code at boot
# would change the accepted bytes and reintroduce removed package installers.
if [ "${SIGNALRANK_IMMUTABLE_RUNTIME:-0}" = "1" ] && [ "${INSTALL_AT_BOOT:-false}" = "true" ]; then
    echo "[FATAL] Immutable runtime prohibits installation at boot; rebuild the release image." >&2
    exit 64
fi

# Emit version/build metadata at boot without exposing secrets.
python -c "from core.version import get_version_banner; print('[boot] ' + get_version_banner())" || true

# Install dependencies at boot only when explicitly requested. Production image
# builds should install requirements before runtime.
if [ "${INSTALL_AT_BOOT:-false}" = "true" ] && [ -f requirements.txt ]; then
    python -m pip install --no-cache-dir -r requirements.txt
fi

# Load a local dotenv file only when explicitly enabled. Railway and production
# must use injected/sealed variables instead.
if [ "${ALLOW_DOTENV:-false}" = "true" ] && [ -f .env ]; then
    set -a
    # shellcheck disable=SC1091
    . ./.env
    set +a
fi

# Protected Railway profiles migrate only through scripts/controlled_migrate.py,
# which verifies source identity, production backup evidence and the advisory lock.
case "${SIGNALRANK_ENV_PROFILE:-}" in
    staging-certification|production-advisory|production-live-owner-canary)
        if [ "${RUN_DB_MIGRATIONS_AT_BOOT:-false}" = "true" ]; then
            echo "[FATAL] Boot-time migrations are forbidden for protected profiles." >&2
            exit 1
        fi
        ;;
esac
# Every protected Railway runtime must match the explicitly approved source.
# This prevents staging-branch commits from ever becoming a live production
# process even when Railway services temporarily share the same repo branch.
if { [ -n "${RAILWAY_SERVICE_NAME:-}" ] || [ -n "${RAILWAY_PROJECT_ID:-}" ]; } && [ "${RELEASE_SOURCE_GATE_ENABLED:-1}" != "0" ]; then
    if ! python scripts/assert_release_source.py; then
        echo "[FATAL] Release source identity check failed; refusing to start." >&2
        exit 79
    fi
fi

# Dedicated migration-owner role. This is the only protected Railway role
# allowed to mutate schema; scripts/controlled_migrate.py enforces exact source
# identity, the advisory lock, and production backup evidence before upgrading.
if [ "${SERVICE_ROLE:-${RUN_MODE:-}}" = "migration" ] || [ "${RUN_MODE:-}" = "migration" ]; then
    echo "[boot] migration-owner role selected; running guarded migration only"
    exec python scripts/controlled_migrate.py --output "${SIGNALRANK_MIGRATION_EVIDENCE:-/tmp/signalrank_migration_evidence.json}"
fi

# Run migrations only during a controlled deployment. A failed migration is a
# hard startup failure; the service must never run against an unknown schema.
if [ "${RUN_DB_MIGRATIONS_AT_BOOT:-false}" = "true" ] && [ -n "${DATABASE_URL:-}" ]; then
    echo "[boot] Running database migrations..."
    if ! python -m alembic upgrade head; then
        echo "[FATAL] Migration failed; refusing to start with an unknown schema state." >&2
        exit 1
    fi
fi

# Print repository and deployed migration identity on every database-backed boot.
python scripts/boot_schema_identity.py heads || true
if [ -n "${DATABASE_URL:-}" ]; then
    python scripts/boot_schema_identity.py current || true
fi

# Every database-backed role must prove schema compatibility before it starts.
# Readiness protects HTTP routing, but dedicated engine/worker roles have no
# HTTP health endpoint; without this gate they can loop forever against stale
# tables and columns. The gate is read-only and never runs migrations.
if { [ -n "${DATABASE_URL:-}" ] || [ -n "${DATABASE_PRIVATE_URL:-}" ] || [ -n "${DATABASE_PUBLIC_URL:-}" ] || [ -n "${POSTGRES_URL:-}" ]; } && [ "${DATABASE_SCHEMA_GATE_ENABLED:-true}" != "false" ] && [ "${DATABASE_SCHEMA_GATE_ENABLED:-1}" != "0" ]; then
    if ! python scripts/assert_database_schema.py; then
        echo "[FATAL] Database schema admission failed; run the one-owner staging/production migration before starting services." >&2
        exit 78
    fi
fi

# Blue/green certification may prove release/schema/role identity without
# starting any business loop. This mode is staging-only and its Python entrypoint
# additionally requires the global execution kill switch and all live-money
# switches to remain off.
case "${SIGNALRANK_QUIESCENT_CERTIFICATION:-0}" in
    1|true|TRUE|yes|YES|on|ON)
        echo "[boot] quiescent certification selected; business loops remain disabled"
        exec python -u -m scripts.quiescent_role
        ;;
esac

_require_web_auth_secret() {
    _runtime_env="${ENVIRONMENT:-${RAILWAY_ENVIRONMENT_NAME:-${RAILWAY_ENVIRONMENT:-local}}}"
    _runtime_env="$(python -c 'import sys; print(sys.argv[1].lower())' "${_runtime_env}")"
    if [ "${_runtime_env}" = "production" ] || [ "${_runtime_env}" = "staging" ]; then
        _auth_secret="${APP_AUTH_SECRET:-}"
        if [ "${#_auth_secret}" -lt 32 ]; then
            echo "[FATAL] APP_AUTH_SECRET must be configured with at least 32 random characters before web authentication can start in ${_runtime_env}." >&2
            exit 80
        fi
    fi
}

_start_frontdoor() {
    _require_web_auth_secret
    export RUN_MODE="frontdoor"
    export DECOMPOSED_TOPOLOGY_ENABLED="1"
    export RUN_ENGINE_LOOP="0"
    export RUN_WORKER_LOOP="0"

    _app_port="${PORT:-8000}"
    if [ "${CUSTOM_DOMAIN_PORT_BRIDGE_ENABLED:-0}" = "1" ] || [ "${CUSTOM_DOMAIN_PORT_BRIDGE_ENABLED:-false}" = "true" ]; then
        _bridge_port="${CUSTOM_DOMAIN_PORT_BRIDGE_PORT:-443}"
        if [ "${_bridge_port}" != "${_app_port}" ]; then
            echo "[boot] starting custom-domain TCP bridge port=${_bridge_port} target=${_app_port}"
            python scripts/tcp_port_bridge.py \
                --listen-port "${_bridge_port}" \
                --target-port "${_app_port}" &
        fi
    fi

    exec uvicorn railway_main:app \
        --host 0.0.0.0 \
        --port "${_app_port}" \
        --workers 1 \
        --no-server-header
}

_start_monolith() {
    _require_web_auth_secret
    export RUN_MODE="all"
    # SignalRankAI's Railway Hobby profile is a coordinated single-process
    # async monolith. Keep one Uvicorn worker so schedulers, queues, engines and
    # lifecycle workers cannot be duplicated by process-local ownership.
    exec uvicorn railway_main:app \
        --host 0.0.0.0 \
        --port "${PORT:-8000}" \
        --workers 1 \
        --no-server-header
}

_on_railway="false"
if [ -n "${RAILWAY_SERVICE_NAME:-}" ] || [ -n "${RAILWAY_ENVIRONMENT:-}" ]; then
    _on_railway="true"
fi

_honor_run_mode_on_railway="false"
case "${HONOR_RUN_MODE_ON_RAILWAY:-false}" in
    1|true|TRUE|yes|YES|on|ON)
        _honor_run_mode_on_railway="true"
        ;;
esac

# Optional decomposed roles remain available for future multi-service scaling.
# On Railway the safe default is always the HTTP monolith unless explicitly
# overridden, because the platform healthcheck and Telegram webhook require it.
if [ -n "${RUN_MODE:-}" ] && { [ "${_on_railway}" != "true" ] || [ "${_honor_run_mode_on_railway}" = "true" ]; }; then
    case "${RUN_MODE}" in
        frontdoor|front-door|webhook)
            _start_frontdoor
            ;;
        web|worker|engine|bot|delivery|outcome|analytics|scheduler)
            exec python main.py
            ;;
        all|all/dev)
            if [ "${DECOMPOSED_TOPOLOGY_ENABLED:-false}" = "true" ] || [ "${DECOMPOSED_TOPOLOGY_ENABLED:-0}" = "1" ]; then
                echo "[FATAL] Decomposed topology forbids RUN_MODE=${RUN_MODE}; refusing hidden monolith fallback." >&2
                exit 64
            fi
            _start_monolith
            ;;
        *)
            if [ "${DECOMPOSED_TOPOLOGY_ENABLED:-false}" = "true" ] || [ "${DECOMPOSED_TOPOLOGY_ENABLED:-0}" = "1" ]; then
                echo "[FATAL] Unknown RUN_MODE=${RUN_MODE} in decomposed topology; refusing monolith fallback." >&2
                exit 64
            fi
            echo "[boot] Unknown RUN_MODE=${RUN_MODE}; starting compatibility monolith" >&2
            _start_monolith
            ;;
    esac
fi

if [ "${RUN_ALL:-false}" = "true" ]; then
    _start_monolith
fi

_start_monolith
