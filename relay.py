from __future__ import annotations

import argparse
import base64
import binascii
import hashlib
import json
import logging
import math
import os
import secrets
import signal
import socket
import sys
import threading
from contextlib import contextmanager
import time
from datetime import datetime
from typing import Any, Dict
from urllib.parse import urlparse

from release_metadata import get_release_metadata, resolve_asset_version, resolve_deploy_ref
from relay_state_store import (
    ComputeNodeCapabilities, EncryptedProgressEnvelope, EncryptedRequestEnvelope,
    EncryptedResponseEnvelope, InMemoryRelayStateStore, RelayStateCapacityExceeded,
    RelayStateConflict, RelayStateCredentialMismatch, RelayStateInvalidReservation,
    RelayStateNoCapacity, RelayStateStore, RelayStateStoreConfig, RelayStateStoreError,
)
from valkey_relay_state import (
    SCRIPT_DIGESTS, DirectPrimary, SchemaManifest, SentinelPrimary, ValkeyConfig,
    ValkeyFoundation, ValkeyFoundationError, ValkeyRegistrationStore,
    ValkeySchemaIncompatibleError,
)
from utils.llm.model_profiles import build_model_aliases
from utils.inference_timeout import DEFAULT_INFERENCE_TIMEOUT_SECONDS

from flask import Flask, Response, g, jsonify, request, send_from_directory
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    generate_latest,
)
from werkzeug.serving import make_server

# Logging --------------------------------------------------------------------

def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value)


class JsonFormatter(logging.Formatter):
    """Render log records as structured JSON."""

    _RESERVED = {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "module",
        "msecs",
        "message",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "thread",
        "threadName",
    }

    def format(self, record: logging.LogRecord) -> str:  # noqa: D401 - logging API
        payload: Dict[str, Any] = {
            "timestamp": datetime.utcnow().isoformat(timespec="milliseconds") + "Z",
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }

        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)

        for key, value in record.__dict__.items():
            if key in self._RESERVED or key.startswith("_"):
                continue
            payload[key] = value

        return json.dumps(payload, default=_json_default)


def setup_logging() -> logging.Logger:
    """Configure application logging with JSON formatting."""

    logger = logging.getLogger("tokenplace.relay")
    if logger.handlers:
        return logger

    log_level = os.environ.get("TOKENPLACE_LOG_LEVEL", "INFO").upper()
    logger.setLevel(log_level)
    handler = logging.StreamHandler(stream=sys.stdout)
    handler.setFormatter(JsonFormatter())
    logger.addHandler(handler)
    logger.propagate = False

    logging.getLogger("werkzeug").setLevel(logging.WARNING)
    logging.captureWarnings(True)

    return logger


LOGGER = setup_logging()


METRICS_MODE_ENV = "TOKENPLACE_METRICS_MODE"
METRICS_MODES = ("normal", "degraded")


def _metrics_mode_from_environment() -> str:
    """Resolve the explicit startup-only metrics mode, rejecting unsafe ambiguity."""
    value = os.environ.get(METRICS_MODE_ENV)
    if value is None:
        return "normal"
    if value not in METRICS_MODES:
        raise ValueError(f"{METRICS_MODE_ENV} must be exactly one of: {', '.join(METRICS_MODES)}")
    return value


METRICS_MODE = _metrics_mode_from_environment()
RELAY_METRICS_REGISTRY = CollectorRegistry()
_METRICS_INITIALIZED = False


DRAINING = threading.Event()
# Serializes the transition into draining with writes that admit new work.  The
# event remains available for cheap read-only checks, but a check which guards a
# reservation or claim must be made while this lock is held.
_ADMISSION_LOCK = threading.Lock()
_ORIGINAL_SIGNAL_HANDLERS: dict[int, Any] = {}
STATIC_DIR_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
INDEX_HTML_PATH = os.path.join(STATIC_DIR_PATH, "index.html")
VUE_SCRIPT_PLACEHOLDER = "__TOKENPLACE_VUE_SCRIPT_SRC__"
RELEASE_METADATA_PLACEHOLDER = '{"environment":"dev","label":"dev dev","version":"dev"}'
RELEASE_BADGE_TEXT_PLACEHOLDER = "dev dev"
ASSET_VERSION_PLACEHOLDER = "__TOKENPLACE_ASSET_VERSION__"
VUE_DEV_SCRIPT_SRC = "https://cdn.jsdelivr.net/npm/vue@2.6.14/dist/vue.js"
VUE_PROD_SCRIPT_SRC = "https://cdn.jsdelivr.net/npm/vue@2.6.14/dist/vue.min.js"


def _frontend_mode() -> str:
    """Resolve frontend asset mode for relay-served static HTML."""

    mode = os.environ.get("TOKENPLACE_FRONTEND_MODE", "production").strip().lower()
    if mode in {"dev", "development"}:
        return "development"
    return "production"


def _vue_script_src_for_mode(mode: str) -> str:
    return VUE_DEV_SCRIPT_SRC if mode == "development" else VUE_PROD_SCRIPT_SRC


def _render_index_html(host: str | None = None) -> str:
    with open(INDEX_HTML_PATH, encoding="utf-8") as index_file:
        html = index_file.read()
    metadata = get_release_metadata(host)
    return (
        html.replace(VUE_SCRIPT_PLACEHOLDER, _vue_script_src_for_mode(_frontend_mode()))
        .replace(
            RELEASE_METADATA_PLACEHOLDER,
            json.dumps(metadata, sort_keys=True, separators=(",", ":")),
        )
        .replace(RELEASE_BADGE_TEXT_PLACEHOLDER, metadata["label"])
        .replace(ASSET_VERSION_PLACEHOLDER, resolve_asset_version(host))
    )


def _handle_shutdown_signal(signum: int, frame: Any) -> None:
    """Mark the process as draining and defer to the original handler."""

    _begin_draining_async(signum)

    original = _ORIGINAL_SIGNAL_HANDLERS.get(signum)
    if callable(original) and original not in (signal.SIG_DFL, signal.SIG_IGN, _handle_shutdown_signal):
        original(signum, frame)
        return

    if original in (signal.SIG_DFL, None):
        signal.signal(signum, signal.SIG_DFL)
        os.kill(os.getpid(), signum)


def _begin_draining() -> bool:
    """Atomically close admission and report whether this call changed state."""

    with _ADMISSION_LOCK:
        if DRAINING.is_set():
            return False
        DRAINING.set()
        return True


def _begin_draining_async(signum: int, after_drain=None) -> None:
    """Hand signal-driven drain coordination to a thread that may safely wait.

    Python can run a handler on the main thread while that thread owns the
    admission lock, even when the signal was delivered to another thread.
    Signal handlers therefore never acquire the gate synchronously; the drain
    transition still takes the gate and remains ordered with every admission.
    """

    def begin_draining() -> None:
        if _begin_draining():
            LOGGER.info("relay.shutdown.signal", extra={"signal": signum})
        if after_drain is not None:
            after_drain()

    threading.Thread(
        target=begin_draining,
        name="relay-drain-coordinator",
        daemon=False,
    ).start()


@contextmanager
def _admission_gate():
    """Exclude drain signals while a short admission transition is dispatched."""

    blocked = {signal.SIGINT, signal.SIGTERM}
    previous_mask = None
    pthread_sigmask = getattr(signal, "pthread_sigmask", None)
    if pthread_sigmask is not None:
        previous_mask = pthread_sigmask(signal.SIG_BLOCK, blocked)
    try:
        with _ADMISSION_LOCK:
            yield
    finally:
        if pthread_sigmask is not None and previous_mask is not None:
            pthread_sigmask(signal.SIG_SETMASK, previous_mask)


def _install_shutdown_handlers() -> None:
    """Install signal handlers that record draining state for readiness probes."""

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous = signal.getsignal(sig)
            _ORIGINAL_SIGNAL_HANDLERS[sig] = previous
            signal.signal(sig, _handle_shutdown_signal)
        except (OSError, RuntimeError, ValueError, AttributeError):
            LOGGER.debug("relay.signal_handler.install_failed", extra={"signal": sig})


_install_shutdown_handlers()


def configure_app_logging(flask_app: Flask) -> None:
    """Ensure Flask's logger shares the JSON formatter."""

    flask_app.logger.handlers = []
    for handler in LOGGER.handlers:
        flask_app.logger.addHandler(handler)
    flask_app.logger.setLevel(LOGGER.level)
    flask_app.logger.propagate = False


def _configure_mock_mode(enable_mock: bool) -> None:
    should_enable = enable_mock or os.environ.get("USE_MOCK_LLM") == "1"
    if not should_enable:
        return

    if os.environ.get("USE_MOCK_LLM") != "1":
        os.environ["USE_MOCK_LLM"] = "1"
        LOGGER.info("mock.llm.enabled", extra={"use_mock_llm": True})


def _enforce_api_v1_distributed_guardrail() -> None:
    """Optionally force API v1 distributed routing for guardrail runs."""

    enforce = os.environ.get("TOKENPLACE_API_V1_ENFORCE_RELAY_DISTRIBUTED", "0").strip().lower()
    if enforce not in {"1", "true", "yes", "on"}:
        return

    if not os.environ.get("TOKENPLACE_API_V1_COMPUTE_PROVIDER", "").strip():
        os.environ["TOKENPLACE_API_V1_COMPUTE_PROVIDER"] = "distributed"
    if not os.environ.get("TOKENPLACE_API_V1_DISTRIBUTED_FALLBACK", "").strip():
        os.environ["TOKENPLACE_API_V1_DISTRIBUTED_FALLBACK"] = "0"

    LOGGER.info(
        "relay.api_v1_distributed_guardrail.enabled",
        extra={
            "provider_mode": os.environ.get("TOKENPLACE_API_V1_COMPUTE_PROVIDER"),
            "fallback": os.environ.get("TOKENPLACE_API_V1_DISTRIBUTED_FALLBACK"),
            "has_distributed_url": bool(os.environ.get("TOKENPLACE_DISTRIBUTED_COMPUTE_URL", "").strip()),
        },
    )


def _build_cli_parser(*, add_help: bool = True) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="token.place relay server", add_help=add_help)
    parser.add_argument(
        "--port",
        type=int,
        default=5010,
        help="Port to run the relay server on",
    )
    parser.add_argument(
        "--host",
        default="127.0.0.1",
        help="Host interface to bind the relay server",
    )
    parser.add_argument(
        "--use_mock_llm",
        action="store_true",
        help="Use mock LLM for testing",
    )
    return parser


def parse_cli_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line arguments when running the relay directly."""

    parser = _build_cli_parser()
    return parser.parse_args(argv)


def _detect_mock_flag(argv: list[str]) -> bool:
    parser = _build_cli_parser(add_help=False)
    try:
        args, _ = parser.parse_known_args(argv)
    except SystemExit:
        return False
    return bool(getattr(args, "use_mock_llm", False))


_configure_mock_mode(_detect_mock_flag(sys.argv[1:]))
_enforce_api_v1_distributed_guardrail()


GPU_HOST_ENV = "TOKENPLACE_GPU_HOST"
GPU_PORT_ENV = "TOKENPLACE_GPU_PORT"
UPSTREAM_URL_ENV = "TOKENPLACE_RELAY_UPSTREAM_URL"
PUBLIC_BASE_URL_ENV = "TOKENPLACE_RELAY_PUBLIC_URL"
PUBLIC_BASE_URL_COMPAT_ENV = "TOKEN_PLACE_RELAY_PUBLIC_URL"
PUBLIC_BASE_URL_FALLBACK_ENV = "RELAY_PUBLIC_URL"
REQUIRE_UPSTREAM_HEALTH_ENV = "TOKENPLACE_RELAY_REQUIRE_UPSTREAM_HEALTH"
RELAY_UPSTREAMS_ENV = "TOKEN_PLACE_RELAY_UPSTREAMS"
RELAY_UPSTREAM_COMPAT_ENV = "PERSONAL_GAMING_PC_URL"


def _env_truthy(name: str, default: bool = False) -> bool:
    raw_value = os.environ.get(name)
    if raw_value is None:
        return default
    return raw_value.strip().lower() in {"1", "true", "yes", "on"}


def _normalise_upstream_server_pool(servers: List[str]) -> List[str]:
    """Return a normalised upstream server pool for source comparisons."""

    normalised: List[str] = []
    for raw_server in servers:
        if not isinstance(raw_server, str):
            continue
        value = raw_server.strip().rstrip("/")
        if value:
            normalised.append(value.lower())
    return normalised


def _has_explicit_relay_upstream_config(configured_servers: List[str] | None = None) -> bool:
    """Return whether relay upstream URLs were explicitly configured by env or config."""

    for env_name in (RELAY_UPSTREAMS_ENV, RELAY_UPSTREAM_COMPAT_ENV, UPSTREAM_URL_ENV):
        raw_value = os.environ.get(env_name, "")
        if not raw_value.strip():
            continue
        if env_name == UPSTREAM_URL_ENV:
            return True
        try:
            from config import Config

            parsed_upstreams = Config()._parse_relay_upstreams(raw_value)
        except Exception:
            parsed_upstreams = []
        if parsed_upstreams:
            return True
    if configured_servers is not None:
        default_legacy_pool = _normalise_upstream_server_pool(["https://token.place"])
        current_pool = _normalise_upstream_server_pool(configured_servers)
        if current_pool and current_pool != default_legacy_pool:
            return True
    return False


def _required_upstream_health_servers() -> List[str]:
    """Return upstream resources actually checked when upstream health is required."""

    upstream_url = app.config.get("upstream_url")
    if not isinstance(upstream_url, str):
        return []
    upstream_url = upstream_url.strip()
    return [upstream_url] if upstream_url else []


def _active_upstream_reporting_servers(
    configured_servers: List[str],
    *,
    relay_only_mode: bool,
) -> List[str]:
    """Return upstream resources that represent the active relay runtime path."""

    if relay_only_mode:
        return []
    if os.environ.get(UPSTREAM_URL_ENV, "").strip():
        return _required_upstream_health_servers()
    return configured_servers


def _load_upstream_config() -> Dict[str, Any]:
    upstream_override = os.environ.get(UPSTREAM_URL_ENV)
    parsed_host = None
    parsed_port: int | None = None

    if upstream_override:
        try:
            parsed = urlparse(upstream_override)
        except ValueError:
            parsed = None
        if parsed and parsed.hostname:
            parsed_host = parsed.hostname
            parsed_port = parsed.port

    host = (
        os.environ.get(GPU_HOST_ENV)
        or os.environ.get("GPU_SERVER_HOST")
        or parsed_host
        or "gpu-server"
    )
    port_source = (
        os.environ.get(GPU_PORT_ENV)
        or os.environ.get("GPU_SERVER_PORT")
        or (str(parsed_port) if parsed_port is not None else None)
        or "3000"
    )
    port = int(port_source)
    upstream_url = upstream_override or f"http://{host}:{port}"
    return {
        "gpu_host": host,
        "gpu_port": port,
        "upstream_url": upstream_url,
    }


UPSTREAM_CONFIG = _load_upstream_config()


def _load_public_base_url() -> str | None:
    """Return the externally reachable relay URL when configured."""

    for env_var in (PUBLIC_BASE_URL_ENV, PUBLIC_BASE_URL_COMPAT_ENV, PUBLIC_BASE_URL_FALLBACK_ENV):
        candidate = os.environ.get(env_var, "")
        if not candidate:
            continue

        trimmed = candidate.strip().rstrip("/")
        if trimmed:
            return trimmed

    return None


def create_app() -> Flask:
    """Instantiate and configure the Flask application."""

    flask_app = Flask(__name__, static_folder=None)
    configure_app_logging(flask_app)
    flask_app.config.update(UPSTREAM_CONFIG)
    try:
        from config import get_config

        configured_servers = get_config().get("relay.server_pool", []) or []
    except (ImportError, AttributeError, KeyError, TypeError) as exc:
        LOGGER.debug("relay.config.load_failed", exc_info=exc)
        configured_servers = []
    flask_app.config["relay_configured_servers"] = list(configured_servers)
    public_base_url = _load_public_base_url()
    if public_base_url:
        flask_app.config["public_base_url"] = public_base_url

    from api import init_app  # Imported lazily to honor mock-mode configuration

    limiter = init_app(
        flask_app,
        metrics_registry=RELAY_METRICS_REGISTRY,
        metrics_export_defaults=False,
        metrics_path=None,
        metrics_instrumentation_enabled=METRICS_MODE == "normal",
        relay_store_factory=lambda: _api_v1_store(),
    )
    LOGGER.info(
        "relay.app.initialized",
        extra={
            "upstream": flask_app.config.get("upstream_url"),
            "public_base_url": public_base_url,
        },
    )
    flask_app.extensions["tokenplace_public_limiter"] = limiter
    return flask_app


app = create_app()


def _get_request_counter() -> Counter:
    return Counter(
        "tokenplace_relay_requests_total",
        "Total HTTP requests processed by token.place relay",
        ["method", "endpoint", "status"],
        registry=RELAY_METRICS_REGISTRY,
    )


_METRICS_CONSTRUCTION_FAILED = False
REQUEST_COUNTER = None

PROVIDER_MODE_ENUM = ("relay", "direct", "unknown")
OUTCOME_ENUM = (
    "completed",
    "cancelled",
    "expired",
    "timed_out",
    "rate_limited",
    "dependency_failure",
    "failed",
)
AVAILABILITY_STATE_ENUM = (
    "available",
    "no_registered_compute_nodes",
    "no_healthy_compute_nodes",
    "no_matching_compute_node",
    "no_available_capacity",
    "state_backend_unavailable",
)
STATE_STORE_OPERATION_ENUM = ("availability", "readiness")
STATE_STORE_ERROR_REASON_ENUM = ("unavailable", "schema_incompatible")
EVICTION_REASON_ENUM = ("stale_lease", "unregistered", "capacity_loss")
HTTP_DURATION_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0, 10.0, 30.0)
BUILD_METADATA = get_release_metadata(None)


class _NoopMetric:
    def labels(self, *args, **kwargs):
        return self

    def inc(self, *args, **kwargs) -> None:
        return None

    def set(self, *args, **kwargs) -> None:
        return None

    def observe(self, *args, **kwargs) -> None:
        return None


def _collector(name: str, factory, *, degraded: bool = False):
    global _METRICS_CONSTRUCTION_FAILED
    if METRICS_MODE == "degraded" and not degraded:
        return _NoopMetric()
    try:
        return factory()
    except Exception:
        if METRICS_MODE == "degraded" and degraded:
            LOGGER.critical(
                "metrics.required_degraded_collector_construction_failed",
                extra={"reason": "required_degraded_collector_construction_failed"},
            )
            raise RuntimeError("required degraded metrics collector unavailable") from None
        _METRICS_CONSTRUCTION_FAILED = True
        LOGGER.error(
            "metrics.collector_construction_failed",
            extra={"metric": name, "reason": "collector_construction_failed"},
        )
        return _NoopMetric()


REQUEST_COUNTER = _collector("tokenplace_relay_requests_total", _get_request_counter)


HTTP_REQUESTS_TOTAL = _collector(
    "tokenplace_http_requests_total",
    lambda: Counter(
        "tokenplace_http_requests_total",
        "Bounded relay HTTP requests by normalized route, status class, provider mode, and outcome.",
        ["method", "route", "status_class", "provider_mode", "outcome"],
        registry=RELAY_METRICS_REGISTRY,
    ),
)
HTTP_REQUEST_DURATION_SECONDS = _collector(
    "tokenplace_http_request_duration_seconds",
    lambda: Histogram(
        "tokenplace_http_request_duration_seconds",
        "Bounded relay HTTP request duration in seconds.",
        ["method", "route", "status_class", "provider_mode", "outcome"],
        buckets=HTTP_DURATION_BUCKETS,
        registry=RELAY_METRICS_REGISTRY,
    ),
)
RELAY_QUEUE_DEPTH = _collector(
    "tokenplace_relay_queue_depth",
    lambda: Gauge("tokenplace_relay_queue_depth", "Current encrypted relay request queue depth.", ["provider_mode"], registry=RELAY_METRICS_REGISTRY),
)
RELAY_OLDEST_QUEUED_REQUEST_AGE_SECONDS = _collector(
    "tokenplace_relay_oldest_queued_request_age_seconds",
    lambda: Gauge("tokenplace_relay_oldest_queued_request_age_seconds", "Age of the oldest queued encrypted relay request.", ["provider_mode"], registry=RELAY_METRICS_REGISTRY),
)
COMPUTE_NODES_REGISTERED = _collector(
    "tokenplace_compute_nodes_registered",
    lambda: Gauge("tokenplace_compute_nodes_registered", "Registered API v1 compute nodes.", registry=RELAY_METRICS_REGISTRY),
)
COMPUTE_NODES_HEALTHY = _collector(
    "tokenplace_compute_nodes_healthy",
    lambda: Gauge("tokenplace_compute_nodes_healthy", "Healthy API v1 compute nodes using relay lease semantics.", registry=RELAY_METRICS_REGISTRY),
)
COMPUTE_NODE_LEASE_AGE_SECONDS = _collector(
    "tokenplace_compute_node_lease_age_seconds",
    lambda: Gauge("tokenplace_compute_node_lease_age_seconds", "Oldest compute-node lease age without node identity.", registry=RELAY_METRICS_REGISTRY),
)
COMPUTE_NODE_EVICTIONS_TOTAL = _collector(
    "tokenplace_compute_node_evictions_total",
    lambda: Counter("tokenplace_compute_node_evictions_total", "Compute node evictions by fixed reason.", ["reason"], registry=RELAY_METRICS_REGISTRY),
)
RELAY_IN_FLIGHT_REQUESTS = _collector(
    "tokenplace_relay_in_flight_requests",
    lambda: Gauge("tokenplace_relay_in_flight_requests", "Current encrypted relay requests dispatched to compute nodes.", registry=RELAY_METRICS_REGISTRY),
)
RELAY_OLDEST_IN_FLIGHT_AGE_SECONDS = _collector(
    "tokenplace_relay_oldest_in_flight_age_seconds",
    lambda: Gauge("tokenplace_relay_oldest_in_flight_age_seconds", "Age of the oldest in-flight encrypted relay request.", registry=RELAY_METRICS_REGISTRY),
)
RELAY_REQUEST_OUTCOMES_TOTAL = _collector(
    "tokenplace_relay_request_outcomes_total",
    lambda: Counter("tokenplace_relay_request_outcomes_total", "Terminal relay request outcomes by fixed enum.", ["outcome"], registry=RELAY_METRICS_REGISTRY),
)
RELAY_COMPUTE_CONTROL_REQUESTS_TOTAL = _collector(
    "tokenplace_relay_compute_control_requests_total",
    lambda: Counter(
        "tokenplace_relay_compute_control_requests_total",
        "Privacy-safe API v1 compute-control polls by bounded state.",
        ["state"],
        registry=RELAY_METRICS_REGISTRY,
    ),
)
RELAY_COMPUTE_CONTROL_LEASE_RENEWALS_TOTAL = _collector(
    "tokenplace_relay_compute_control_lease_renewals_total",
    lambda: Counter(
        "tokenplace_relay_compute_control_lease_renewals_total",
        "Privacy-safe API v1 compute-control lease renewals.",
        registry=RELAY_METRICS_REGISTRY,
    ),
)
BUILD_INFO = _collector(
    "tokenplace_build_info",
    lambda: Gauge("tokenplace_build_info", "token.place build metadata.", ["version", "revision"], registry=RELAY_METRICS_REGISTRY),
    degraded=True,
)
INSTRUMENTATION_UP = _collector(
    "tokenplace_instrumentation_up",
    lambda: Gauge("tokenplace_instrumentation_up", "Whether relay metrics instrumentation initialized.", registry=RELAY_METRICS_REGISTRY),
    degraded=True,
)
METRICS_DEGRADED = _collector(
    "tokenplace_metrics_degraded",
    lambda: Gauge("tokenplace_metrics_degraded", "Whether the explicit emergency degraded metrics mode is active.", registry=RELAY_METRICS_REGISTRY),
    degraded=True,
)
RELAY_CHAT_AVAILABLE = _collector(
    "tokenplace_relay_chat_available",
    lambda: Gauge("tokenplace_relay_chat_available", "Whether canonical relay chat work is currently schedulable.", registry=RELAY_METRICS_REGISTRY),
)
RELAY_SCHEDULABLE_COMPUTE_NODES = _collector(
    "tokenplace_relay_schedulable_compute_nodes",
    lambda: Gauge("tokenplace_relay_schedulable_compute_nodes", "Bounded count of compute nodes schedulable for canonical relay chat work.", registry=RELAY_METRICS_REGISTRY),
)
RELAY_CHAT_AVAILABILITY_STATE = _collector(
    "tokenplace_relay_chat_availability_state",
    lambda: Gauge("tokenplace_relay_chat_availability_state", "Last canonical relay chat availability result by fixed state.", ["state"], registry=RELAY_METRICS_REGISTRY),
)
RELAY_STATE_STORE_UP = _collector(
    "tokenplace_relay_state_store_up",
    lambda: Gauge("tokenplace_relay_state_store_up", "Whether the most recent observed state-store operation succeeded.", registry=RELAY_METRICS_REGISTRY),
)
RELAY_STATE_STORE_OPERATION_DURATION_SECONDS = _collector(
    "tokenplace_relay_state_store_operation_duration_seconds",
    lambda: Histogram("tokenplace_relay_state_store_operation_duration_seconds", "State-store operation latency by fixed operation.", ["operation"], buckets=(0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5), registry=RELAY_METRICS_REGISTRY),
)
RELAY_STATE_STORE_ERRORS_TOTAL = _collector(
    "tokenplace_relay_state_store_errors_total",
    lambda: Counter("tokenplace_relay_state_store_errors_total", "State-store failures by fixed operation and reason.", ["operation", "reason"], registry=RELAY_METRICS_REGISTRY),
)


def _initialise_metric_labels() -> None:
    # The emergency-state indicator is independent of the rest of metrics
    # initialization: publish it before considering failures in other collectors.
    METRICS_DEGRADED.set(1 if METRICS_MODE == "degraded" else 0)
    if _METRICS_CONSTRUCTION_FAILED:
        INSTRUMENTATION_UP.set(0)
        return
    if METRICS_MODE == "normal":
        for outcome in OUTCOME_ENUM:
            RELAY_REQUEST_OUTCOMES_TOTAL.labels(outcome)
        for reason in EVICTION_REASON_ENUM:
            COMPUTE_NODE_EVICTIONS_TOTAL.labels(reason)
        for state in ("active", "cancelled", "expired", "acknowledged", "completed_unavailable"):
            RELAY_COMPUTE_CONTROL_REQUESTS_TOTAL.labels(state)
        RELAY_QUEUE_DEPTH.labels("relay").set(0)
        RELAY_OLDEST_QUEUED_REQUEST_AGE_SECONDS.labels("relay").set(0)
        RELAY_CHAT_AVAILABLE.set(0)
        RELAY_SCHEDULABLE_COMPUTE_NODES.set(0)
        RELAY_STATE_STORE_UP.set(0)
        for state in AVAILABILITY_STATE_ENUM:
            RELAY_CHAT_AVAILABILITY_STATE.labels(state).set(0)
        for operation in STATE_STORE_OPERATION_ENUM:
            RELAY_STATE_STORE_OPERATION_DURATION_SECONDS.labels(operation)
            for reason in STATE_STORE_ERROR_REASON_ENUM:
                RELAY_STATE_STORE_ERRORS_TOTAL.labels(operation, reason)
    BUILD_INFO.labels(
        BUILD_METADATA.get("version", "dev"),
        _build_revision_label(BUILD_METADATA),
    ).set(1)
    INSTRUMENTATION_UP.set(1)
    global _METRICS_INITIALIZED
    _METRICS_INITIALIZED = True


def _build_revision_label(metadata: dict[str, str]) -> str:
    """Resolve the public build revision label for Prometheus build info."""

    return (
        metadata.get("ref")
        or resolve_deploy_ref()
        or metadata.get("version")
        or "unknown"
    )


CANONICAL_HTTP_METHOD_ENUM = ("GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS", "HEAD")


def _normalise_http_method(method: str | None) -> str:
    method = method.upper() if isinstance(method, str) else ""
    return method if method in CANONICAL_HTTP_METHOD_ENUM else "other"


def _normalise_status_class(status_code: int | str) -> str:
    try:
        return f"{int(status_code) // 100}xx"
    except (TypeError, ValueError):
        return "unknown"


def _normalise_http_route() -> str:
    if request.path.rstrip("/") == "/metrics":
        return "/metrics"
    endpoint = request.endpoint or "unknown"
    route_map = {
        "api_v1_relay_requests": "/api/v1/relay/requests",
        "api_v1_relay_requests_cancel": "/api/v1/relay/requests/cancel",
        "api_v1_relay_responses": "/api/v1/relay/responses",
        "api_v1_relay_responses_retrieve": "/api/v1/relay/responses/retrieve",
        "api_v1_relay_progress": "/api/v1/relay/progress",
        "api_v1_relay_servers_register": "/api/v1/relay/servers/register",
        "api_v1_relay_servers_unregister": "/api/v1/relay/servers/unregister",
        "api_v1_relay_servers_poll": "/api/v1/relay/servers/poll",
        "api_v1_relay_servers_control": "/api/v1/relay/servers/control",
        "api_v1_relay_servers_next": "/api/v1/relay/servers/next",
        "api_v1_relay_availability": "/api/v1/relay/availability",
        "healthz": "/healthz",
        "livez": "/livez",
        "metrics": "/metrics",
        "relay_diagnostics": "/relay/diagnostics",
    }
    if endpoint in route_map:
        return route_map[endpoint]
    if endpoint.startswith("v1.") or endpoint.startswith("openai_v1."):
        return "/api/v1/*"
    if endpoint.startswith("v2.") or endpoint.startswith("openai_v2."):
        return "/api/v2/*"
    return "other"


def _outcome_for_response(response: Response) -> str:
    explicit = getattr(g, "tokenplace_metric_outcome", None)
    if explicit in OUTCOME_ENUM:
        return explicit
    if response.status_code == 429:
        return "rate_limited"
    if response.status_code >= 400:
        return "failed"
    return "completed"


def _record_terminal_outcome(outcome: str) -> None:
    if METRICS_MODE == "degraded":
        return
    if outcome not in OUTCOME_ENUM:
        outcome = "failed"
    try:
        RELAY_REQUEST_OUTCOMES_TOTAL.labels(outcome).inc()
    except Exception:
        LOGGER.debug("metrics.outcome_increment_failed", extra={"outcome": outcome})


def _record_request_terminal_outcome_once(
    client_public_key: str | None,
    request_id: str | None,
    outcome: str,
) -> bool:
    """Record a terminal request outcome once for a client/request pair."""

    if METRICS_MODE == "degraded":
        return False
    if not client_public_key or not request_id:
        return False
    if outcome not in OUTCOME_ENUM:
        outcome = "failed"
    expires_at = time.time() + max(TERMINAL_REQUEST_TTL_SECONDS, 1.0)
    with client_terminal_outcomes_lock:
        recorded_ids = client_terminal_outcomes.setdefault(client_public_key, {})
        if request_id in recorded_ids:
            return False
        recorded_ids[request_id] = expires_at
    _record_terminal_outcome(outcome)
    return True


def _has_request_terminal_outcome(client_public_key: str | None, request_id: str | None) -> bool:
    if not client_public_key or not request_id:
        return False
    with client_terminal_outcomes_lock:
        recorded_ids = client_terminal_outcomes.get(client_public_key)
        if not isinstance(recorded_ids, dict):
            return False
        expires_at = recorded_ids.get(request_id)
        if isinstance(expires_at, (int, float)) and expires_at > time.time():
            return True
        if request_id in recorded_ids:
            recorded_ids.pop(request_id, None)
            if not recorded_ids:
                client_terminal_outcomes.pop(client_public_key, None)
    return False


def _is_relay_inference_route(route: str) -> bool:
    return route == "/api/v1/relay/requests"


def _terminal_outcome_from_status_reason(status: str, reason: str | None) -> str:
    if reason == "provider_timeout":
        return "timed_out"
    if status == "expired":
        return "expired"
    if status == "cancelled":
        return "cancelled"
    return "failed"


def _metrics_token_is_valid() -> bool:
    if os.environ.get("TOKENPLACE_METRICS_DISABLED", "").lower() in {"1", "true", "yes", "on"}:
        return False
    token = os.environ.get("TOKENPLACE_METRICS_TOKEN")
    if token is None:
        return True
    if token == "":
        return False
    header = request.headers.get("Authorization", "")
    prefix = "Bearer "
    if not header.startswith(prefix):
        return False
    return secrets.compare_digest(header[len(prefix):], token)


def _update_runtime_gauges() -> None:
    if METRICS_MODE == "degraded":
        return
    now_wall = time.time()
    now_mono = time.monotonic()
    queue_depth = 0
    oldest_queued_age = 0.0
    with client_inference_requests_changed:
        for queued_requests in client_inference_requests.values():
            if not isinstance(queued_requests, list):
                continue
            queue_depth += len(queued_requests)
            for item in queued_requests:
                queued_at = item.get("_queued_at") if isinstance(item, dict) else None
                if isinstance(queued_at, (int, float)):
                    oldest_queued_age = max(oldest_queued_age, now_wall - float(queued_at))

    registered = 0
    healthy = 0
    oldest_lease_age = 0.0
    in_flight = 0
    oldest_in_flight_age = 0.0
    store, close_store = _api_v1_health_store()
    try:
        registrations, queued_records, claim_records, tombstones = (
            store.runtime_metrics_snapshot()
        )
        _reconcile_api_v1_stale_lease_evictions(store, tombstones)
        registered = len(registrations)
        healthy = sum(record.lease_expires_at_epoch > now_wall for record in registrations)
        for record in registrations:
            remaining = max(record.lease_expires_at_epoch - now_wall, 0.0)
            oldest_lease_age = max(oldest_lease_age, max(_api_v1_lease_seconds() - remaining, 0.0))
        queue_depth += len(queued_records)
        in_flight += len(claim_records)
        for queued in queued_records:
            oldest_queued_age = max(oldest_queued_age, max(now_wall - queued.enqueued_at_epoch, 0.0))
        for claim in claim_records:
            oldest_in_flight_age = max(
                oldest_in_flight_age,
                max(now_wall - (claim.lease_expires_at_epoch - store.config.claim_ttl_seconds), 0.0),
            )
    finally:
        if close_store:
            store.close()
    server_snapshots: list[tuple[Any, bool, list[dict[str, Any]]]] = []
    with server_round_robin_lock:
        for payload in known_servers.values():
            if not isinstance(payload, dict) or not payload.get(API_V1_SERVER_MARKER):
                continue
            with api_v1_in_flight_requests_lock:
                in_flight_entries = [
                    dict(entry)
                    for entry in (payload.get("api_v1_in_flight_requests") or {}).values()
                    if isinstance(entry, dict)
                ]
            server_snapshots.append(
                (
                    payload.get("last_ping"),
                    _api_v1_node_is_stale(payload, now_monotonic=now_mono),
                    in_flight_entries,
                )
            )
    for last_ping, is_stale, entries in server_snapshots:
        registered += 1
        lease_age = _server_ping_age_seconds(last_ping)
        oldest_lease_age = max(oldest_lease_age, lease_age if lease_age != float("inf") else 0.0)
        if not is_stale:
            healthy += 1
        for entry in entries:
            expires_at = entry.get("expires_at")
            if isinstance(expires_at, (int, float)) and expires_at <= now_mono:
                continue
            in_flight += 1
            started = entry.get("started_at_monotonic")
            if isinstance(started, (int, float)):
                oldest_in_flight_age = max(oldest_in_flight_age, now_mono - float(started))

    RELAY_QUEUE_DEPTH.labels("relay").set(queue_depth)
    RELAY_OLDEST_QUEUED_REQUEST_AGE_SECONDS.labels("relay").set(max(oldest_queued_age, 0.0))
    COMPUTE_NODES_REGISTERED.set(registered)
    COMPUTE_NODES_HEALTHY.set(healthy)
    COMPUTE_NODE_LEASE_AGE_SECONDS.set(max(oldest_lease_age, 0.0))
    RELAY_IN_FLIGHT_REQUESTS.set(in_flight)
    RELAY_OLDEST_IN_FLIGHT_AGE_SECONDS.set(max(oldest_in_flight_age, 0.0))


try:
    INSTRUMENTATION_UP.set(0)
    _initialise_metric_labels()
except Exception:
    LOGGER.error("metrics.initialization_failed", extra={"reason": "initialization_failed"})
    try:
        INSTRUMENTATION_UP.set(0)
    except Exception:
        pass
    if METRICS_MODE == "degraded":
        raise RuntimeError("required degraded metrics initialization failed") from None



def _load_server_registration_tokens():
    """Return configured relay server registration tokens."""

    tokens: list[str] = []
    try:
        from config import get_config

        configured = get_config().get('relay.server_registration_token')
        if isinstance(configured, str):
            tokens.extend(configured.split(','))
    except (ImportError, AttributeError, KeyError, TypeError):
        tokens = []

    plural_tokens = os.environ.get('TOKEN_PLACE_RELAY_SERVER_TOKENS', '')
    if plural_tokens:
        tokens.extend(plural_tokens.replace("\n", ",").split(','))
    singular_token = os.environ.get('TOKEN_PLACE_RELAY_SERVER_TOKEN', '')
    if singular_token:
        tokens.append(singular_token)

    normalized = [candidate.strip() for candidate in tokens if isinstance(candidate, str)]
    return [token for token in normalized if token]


SERVER_REGISTRATION_TOKENS = _load_server_registration_tokens()


def _validate_server_registration():
    """Ensure relay compute nodes present the expected token when configured."""

    if not SERVER_REGISTRATION_TOKENS:
        return None

    provided = request.headers.get('X-Relay-Server-Token', '')
    candidate = provided.strip()
    if candidate:
        matched = False
        for token in SERVER_REGISTRATION_TOKENS:
            if secrets.compare_digest(candidate, token):
                matched = True
        if matched:
            return None

    return jsonify({
        'error': {
            'message': 'Missing or invalid relay server token',
            'code': 401,
        }
    }), 401


known_servers = {}
server_round_robin_lock = threading.RLock()
server_round_robin_next_index = 0
api_v1_filtered_round_robin_next_positions: dict[tuple[str, ...], int] = {}
API_V1_SELECTION_POLICY = "best_fit_smallest_capable_least_loaded_v1"
API_V1_SERVER_MARKER = "api_v1_registered"
client_inference_requests = {}
client_responses = {}
client_responses_lock = threading.Lock()
client_progress: dict[tuple[str, str], dict[str, Any]] = {}
client_progress_lock = threading.Lock()
client_pending_request_ids = {}
client_pending_request_deadlines = {}
client_pending_request_ids_lock = threading.Lock()
client_terminal_request_ids = {}
client_terminal_request_ids_lock = threading.Lock()
api_v1_terminal_transition_lock = threading.RLock()
client_terminal_outcomes: dict[str, dict[str, float]] = {}
client_terminal_outcomes_lock = threading.Lock()
TERMINAL_REQUEST_TTL_SECONDS = float(os.getenv("TOKENPLACE_TERMINAL_REQUEST_TTL_SECONDS", "300"))
PENDING_REQUEST_TTL_SECONDS = float(os.getenv("TOKENPLACE_PENDING_REQUEST_TTL_SECONDS", "300"))
client_inference_requests_lock = threading.Lock()
client_inference_requests_changed = threading.Condition(client_inference_requests_lock)
api_v1_in_flight_requests_lock = threading.Lock()
streaming_sessions = {}
streaming_sessions_by_client = {}
stream_lock = threading.Lock()

IGNORED_LOG_ENDPOINTS = {"livez", "healthz", "metrics", "api_v1_relay_availability"}
SERVER_STALE_SECONDS_ENV = "TOKEN_PLACE_RELAY_SERVER_TTL_SECONDS"
DEFAULT_SERVER_STALE_SECONDS = 30
API_V1_POLL_WAIT_SECONDS_ENV = "TOKEN_PLACE_API_V1_RELAY_POLL_WAIT_SECONDS"
DEFAULT_API_V1_POLL_WAIT_SECONDS = 10
API_V1_LEASE_SECONDS_ENV = "TOKEN_PLACE_API_V1_RELAY_SERVER_LEASE_SECONDS"
DEFAULT_API_V1_LEASE_SECONDS = 30
API_V1_IN_FLIGHT_TTL_SECONDS_ENV = "TOKEN_PLACE_API_V1_IN_FLIGHT_TTL_SECONDS"
API_V1_REQUEST_DEADLINE_SECONDS_ENV = "TOKEN_PLACE_API_V1_REQUEST_DEADLINE_SECONDS"
API_V1_REQUEST_DEADLINE_MIN_SECONDS_ENV = "TOKEN_PLACE_API_V1_REQUEST_DEADLINE_MIN_SECONDS"
API_V1_REQUEST_DEADLINE_MAX_SECONDS_ENV = "TOKEN_PLACE_API_V1_REQUEST_DEADLINE_MAX_SECONDS"
DEFAULT_API_V1_REQUEST_DEADLINE_SECONDS = DEFAULT_INFERENCE_TIMEOUT_SECONDS
DEFAULT_API_V1_REQUEST_DEADLINE_MIN_SECONDS = 1.0
DEFAULT_API_V1_REQUEST_DEADLINE_MAX_SECONDS = 3600.0
HARD_MIN_API_V1_REQUEST_DEADLINE_SECONDS = 1.0
HARD_MAX_API_V1_REQUEST_DEADLINE_SECONDS = 3600.0
HARD_MAX_API_V1_CONTROL_TOMBSTONE_TTL_SECONDS = 300.0
API_V1_CONTROL_TOMBSTONE_TTL_SECONDS_ENV = "TOKEN_PLACE_API_V1_CONTROL_TOMBSTONE_TTL_SECONDS"
DEFAULT_API_V1_CONTROL_TOMBSTONE_TTL_SECONDS = 60.0
API_V1_CONTROL_NEXT_POLL_MAX_SECONDS = 10.0
API_V1_MAX_QUEUE_DEPTH_ENV = "TOKEN_PLACE_API_V1_MAX_QUEUE_DEPTH_PER_NODE"
DEFAULT_CONTEXT_TIER = "8k-fast"
MAX_API_V1_MODEL_IDS_PER_NODE = 64
CONTEXT_TIER_ORDER = {"8k-fast": 8192, "64k-full": 65536}
DEFAULT_MODEL_IDS = ["qwen3-8b-instruct"]
# Missing capability payloads are accepted for diagnostics, but fail closed for
# model-aware API v1 scheduling until the node explicitly reports model support.
DEFAULT_CAPABILITY_MODEL_IDS: list[str] = []
MODEL_ALIASES = build_model_aliases()
ALLOWED_BACKEND_CLASSES = {"cpu", "cuda", "metal", "vulkan", "gpu", "unknown"}


def _server_ping_age_seconds(last_ping: Any) -> float:
    if isinstance(last_ping, datetime):
        age = (datetime.now() - last_ping).total_seconds()
        return max(age, 0.0)
    if isinstance(last_ping, (int, float)):
        return max(time.time() - float(last_ping), 0.0)
    return float("inf")


def _server_stale_seconds() -> int:
    raw = os.environ.get(SERVER_STALE_SECONDS_ENV, str(DEFAULT_SERVER_STALE_SECONDS))
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_SERVER_STALE_SECONDS
    return max(value, 1)


def _api_v1_poll_wait_seconds() -> float:
    raw = os.environ.get(API_V1_POLL_WAIT_SECONDS_ENV, str(DEFAULT_API_V1_POLL_WAIT_SECONDS))
    try:
        wait_seconds = float(raw)
    except ValueError:
        return float(DEFAULT_API_V1_POLL_WAIT_SECONDS)
    if wait_seconds < 0:
        return 0.0
    return wait_seconds


def _api_v1_lease_seconds() -> int:
    raw = os.environ.get(API_V1_LEASE_SECONDS_ENV, str(DEFAULT_API_V1_LEASE_SECONDS))
    try:
        value = int(raw)
    except ValueError:
        return DEFAULT_API_V1_LEASE_SECONDS
    return max(value, 1)




def _api_v1_max_queue_depth_per_node() -> int:
    raw = os.environ.get(API_V1_MAX_QUEUE_DEPTH_ENV, "1024")
    try:
        value = int(raw)
    except ValueError:
        return 1024
    return max(value, 1)


def _api_v1_in_flight_ttl_seconds() -> float:
    raw = os.environ.get(API_V1_IN_FLIGHT_TTL_SECONDS_ENV)
    if raw is None:
        return max(float(_api_v1_lease_seconds()), 1.0)
    try:
        value = float(raw)
    except ValueError:
        return max(float(_api_v1_lease_seconds()), 1.0)
    return max(value, 1.0)


API_V1_STATE_BACKEND_ENV = "TOKENPLACE_RELAY_STATE_BACKEND"
_VALKEY_ENV_PREFIX = "TOKENPLACE_RELAY_VALKEY_"
_VALKEY_SCHEMA_MAJOR = 1
_VALKEY_READER_REVISION = 1
_VALKEY_WRITER_REVISION = 1


def _required_valkey_setting(name: str) -> str:
    value = os.environ.get(_VALKEY_ENV_PREFIX + name)
    if value is None or not value.strip():
        raise RelayStateStoreError("invalid Valkey runtime configuration")
    return value.strip()


def _valkey_int_setting(name: str) -> int:
    try:
        return int(_required_valkey_setting(name))
    except ValueError:
        raise RelayStateStoreError("invalid Valkey runtime configuration") from None


def _valkey_float_setting(name: str, default: str) -> float:
    raw = os.environ.get(_VALKEY_ENV_PREFIX + name, default)
    try:
        return float(raw)
    except ValueError:
        raise RelayStateStoreError("invalid Valkey runtime configuration") from None


def _valkey_bool_setting(name: str, default: str = "false") -> bool:
    raw = os.environ.get(_VALKEY_ENV_PREFIX + name, default).strip().lower()
    if raw not in {"true", "false"}:
        raise RelayStateStoreError("invalid Valkey runtime configuration")
    return raw == "true"


def _optional_valkey_setting(name: str, *, credential: bool = False) -> str | None:
    value = os.environ.get(_VALKEY_ENV_PREFIX + name)
    if value is None:
        return None
    if not value.strip():
        raise RelayStateStoreError("invalid Valkey runtime configuration")
    # Credential whitespace is significant and must not be normalized.
    return value if credential else value.strip()


def _valkey_discovery() -> DirectPrimary | SentinelPrimary:
    mode = _required_valkey_setting("DISCOVERY")
    if mode == "direct":
        return DirectPrimary(
            _required_valkey_setting("HOST"), _valkey_int_setting("PORT")
        )
    if mode == "sentinel":
        try:
            raw_endpoints = json.loads(_required_valkey_setting("SENTINELS_JSON"))
            if (
                not isinstance(raw_endpoints, list)
                or not raw_endpoints
                or len(raw_endpoints) > 32
            ):
                raise TypeError
            if any(
                not isinstance(item, list)
                or len(item) != 2
                or not isinstance(item[0], str)
                or not item[0]
                or len(item[0]) > 253
                or any(character.isspace() for character in item[0])
                or any(character in item[0] for character in "/@")
                or isinstance(item[1], bool)
                or not isinstance(item[1], int)
                or not 1 <= item[1] <= 65535
                for item in raw_endpoints
            ):
                raise TypeError
            endpoints = tuple((item[0], item[1]) for item in raw_endpoints)
        except (TypeError, ValueError, json.JSONDecodeError, IndexError, KeyError):
            raise RelayStateStoreError("invalid Valkey runtime configuration") from None
        return SentinelPrimary(
            endpoints,
            _required_valkey_setting("SENTINEL_SERVICE"),
            _optional_valkey_setting("SENTINEL_USERNAME", credential=True),
            _optional_valkey_setting("SENTINEL_PASSWORD", credential=True),
        )
    raise RelayStateStoreError("invalid Valkey runtime configuration")


def _valkey_acknowledgement_key() -> bytes:
    encoded = _required_valkey_setting("ACKNOWLEDGEMENT_KEY_BASE64")
    try:
        key = base64.b64decode(encoded, validate=True)
    except (binascii.Error, ValueError):
        raise RelayStateStoreError("invalid Valkey runtime configuration") from None
    if not 32 <= len(key) <= 128:
        raise RelayStateStoreError("invalid Valkey runtime configuration")
    return key


def _api_v1_store_config(namespace: str) -> RelayStateStoreConfig:
    return RelayStateStoreConfig(
        namespace=namespace,
        lease_ttl_seconds=float(_api_v1_lease_seconds()),
        claim_ttl_seconds=float(_api_v1_in_flight_ttl_seconds()),
        max_request_ttl_seconds=float(HARD_MAX_API_V1_REQUEST_DEADLINE_SECONDS),
        max_queue_depth_per_node=_api_v1_max_queue_depth_per_node(),
    )


def _new_valkey_api_v1_relay_state_store(
    *, initialize_manifest: bool = True
) -> RelayStateStore:
    schema_major = _valkey_int_setting("SCHEMA_MAJOR")
    reader_revision = _valkey_int_setting("READER_REVISION")
    writer_revision = _valkey_int_setting("WRITER_REVISION")
    read_min = _valkey_int_setting("SUPPORTED_SCHEMA_READ_MIN")
    read_max = _valkey_int_setting("SUPPORTED_SCHEMA_READ_MAX")
    writer_min = _valkey_int_setting("SUPPORTED_WRITER_MIN")
    writer_max = _valkey_int_setting("SUPPORTED_WRITER_MAX")
    active_schema_revision = _valkey_int_setting("ACTIVE_SCHEMA_REVISION")
    active_writer_revision = _valkey_int_setting("ACTIVE_WRITER_REVISION")
    if (
        schema_major != _VALKEY_SCHEMA_MAJOR
        or reader_revision != _VALKEY_READER_REVISION
        or writer_revision != _VALKEY_WRITER_REVISION
        or (read_min, read_max)
        != (_VALKEY_READER_REVISION, _VALKEY_READER_REVISION)
        or (writer_min, writer_max)
        != (_VALKEY_WRITER_REVISION, _VALKEY_WRITER_REVISION)
        or active_schema_revision != _VALKEY_READER_REVISION
        or active_writer_revision != _VALKEY_WRITER_REVISION
    ):
        raise RelayStateStoreError("invalid Valkey runtime configuration")
    discovery = _valkey_discovery()
    acknowledgement_key = _valkey_acknowledgement_key()
    config = ValkeyConfig(
        environment=_required_valkey_setting("ENVIRONMENT"),
        cluster=_required_valkey_setting("CLUSTER"),
        schema_major=schema_major,
        reader_revision=reader_revision,
        writer_revision=writer_revision,
        supported_schema_read_min=read_min,
        supported_schema_read_max=read_max,
        supported_writer_min=writer_min,
        supported_writer_max=writer_max,
        direct=discovery if isinstance(discovery, DirectPrimary) else None,
        sentinel=discovery if isinstance(discovery, SentinelPrimary) else None,
        connect_timeout_seconds=_valkey_float_setting("CONNECT_TIMEOUT_SECONDS", "1"),
        socket_timeout_seconds=_valkey_float_setting("SOCKET_TIMEOUT_SECONDS", "2"),
        command_timeout_seconds=_valkey_float_setting("COMMAND_TIMEOUT_SECONDS", "2"),
        retry_timeout_seconds=_valkey_float_setting("RETRY_TIMEOUT_SECONDS", "1"),
        retry_attempts=int(os.environ.get(_VALKEY_ENV_PREFIX + "RETRY_ATTEMPTS", "1")),
        tls=_valkey_bool_setting("TLS"),
        tls_ca_cert=_optional_valkey_setting("TLS_CA_CERT"),
        tls_client_cert=_optional_valkey_setting("TLS_CLIENT_CERT"),
        tls_client_key=_optional_valkey_setting("TLS_CLIENT_KEY"),
        username=_optional_valkey_setting("USERNAME", credential=True),
        password=_optional_valkey_setting("PASSWORD", credential=True),
    )
    expected = SchemaManifest(
        schema_major=schema_major,
        active_schema_revision=active_schema_revision,
        active_writer_revision=active_writer_revision,
        reader_min=read_min,
        reader_max=read_max,
        writer_min=writer_min,
        writer_max=writer_max,
        script_digests=SCRIPT_DIGESTS,
        migration_epoch=_valkey_int_setting("MIGRATION_EPOCH"),
    )
    store_config = _api_v1_store_config(
        f"{config.environment}.{config.cluster}"
    )
    foundation = ValkeyFoundation(config, expected)
    try:
        if initialize_manifest:
            foundation.initialize_manifest()
            foundation.readiness()
        return ValkeyRegistrationStore(
            foundation,
            store_config,
            acknowledgement_key=acknowledgement_key,
        )
    except Exception:
        try:
            foundation.close()
        except Exception:
            LOGGER.warning("relay.state_backend_cleanup_failed")
        raise


def _new_api_v1_relay_state_store() -> RelayStateStore:
    """Construct the explicitly selected authoritative API-v1 state store."""
    backend = os.environ.get(API_V1_STATE_BACKEND_ENV, "memory").strip().lower()
    if backend == "memory":
        return InMemoryRelayStateStore(
            _api_v1_store_config("tokenplace.relay.memory"),
            acknowledgement_key=secrets.token_bytes(32),
        )
    if backend == "valkey":
        try:
            return _new_valkey_api_v1_relay_state_store()
        except RelayStateStoreError:
            raise
        except ValkeyFoundationError as exc:
            raise RelayStateStoreError(str(exc)) from None
        except (TypeError, ValueError):
            raise RelayStateStoreError("invalid Valkey runtime configuration") from None
    raise RelayStateStoreError("unsupported relay state backend")


api_v1_relay_state_store: RelayStateStore | None = None
_api_v1_stale_lease_eviction_lock = threading.Lock()
_api_v1_seen_stale_lease_evictions: set[tuple[str, float]] = set()


def _api_v1_store() -> RelayStateStore:
    global api_v1_relay_state_store
    if api_v1_relay_state_store is None:
        api_v1_relay_state_store = _new_api_v1_relay_state_store()
    return api_v1_relay_state_store


def _api_v1_health_store() -> tuple[RelayStateStore, bool]:
    """Return a probe store without cold-start manifest creation or repair."""

    if api_v1_relay_state_store is not None:
        return _api_v1_store(), False
    backend = os.environ.get(API_V1_STATE_BACKEND_ENV, "memory").strip().lower()
    if backend == "valkey":
        try:
            return _new_valkey_api_v1_relay_state_store(initialize_manifest=False), True
        except RelayStateStoreError:
            raise
        except ValkeyFoundationError as exc:
            raise RelayStateStoreError(str(exc)) from None
        except (TypeError, ValueError):
            raise RelayStateStoreError("invalid Valkey runtime configuration") from None
    return _api_v1_store(), False


def _reset_api_v1_relay_state_store() -> None:
    global api_v1_relay_state_store
    with _api_v1_stale_lease_eviction_lock:
        old_store = api_v1_relay_state_store
        api_v1_relay_state_store = _new_api_v1_relay_state_store()
        _api_v1_seen_stale_lease_evictions.clear()
    close = getattr(old_store, "close", None)
    if close is not None:
        try:
            close()
        except Exception:
            LOGGER.warning("relay.state_backend_cleanup_failed")


def _reconcile_api_v1_stale_lease_evictions(
    store: RelayStateStore, tombstones=None
) -> None:
    """Record each retained store-backed lease-expiry transition once."""
    if METRICS_MODE == "degraded":
        return
    with _api_v1_stale_lease_eviction_lock:
        if store is not api_v1_relay_state_store:
            return
        if tombstones is None:
            tombstones = store.node_tombstones()
        retained = {
            (record.node_identity_digest, record.transition_epoch)
            for record in tombstones
            if record.cause == "registration_lease_expired"
        }
        _api_v1_seen_stale_lease_evictions.intersection_update(retained)
        unseen = retained - _api_v1_seen_stale_lease_evictions
        if unseen:
            COMPUTE_NODE_EVICTIONS_TOTAL.labels("stale_lease").inc(len(unseen))
            _api_v1_seen_stale_lease_evictions.update(unseen)


def _credential_digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def _store_failure_response():
    return jsonify({"error": {"message": "Relay state is temporarily unavailable", "code": "state_backend_unavailable"}}), 503


def _schema_failure_response():
    return jsonify({"error": {"message": "Relay state schema is incompatible", "code": "state_schema_incompatible"}}), 503


def _draining_response():
    response = jsonify({"status": "draining", "details": {"shutdown": True}})
    response.status_code = 503
    response.headers["Retry-After"] = "0"
    response.headers["Cache-Control"] = "no-store"
    return response



def _bounded_float_env(name: str, default: float, *, floor: float) -> float:
    raw = os.environ.get(name)
    if raw is None:
        return default
    try:
        value = float(raw)
    except (TypeError, ValueError):
        return default
    if not math.isfinite(value):
        return default
    return max(value, floor)


def _api_v1_request_deadline_seconds() -> float:
    min_seconds = _bounded_float_env(
        API_V1_REQUEST_DEADLINE_MIN_SECONDS_ENV,
        DEFAULT_API_V1_REQUEST_DEADLINE_MIN_SECONDS,
        floor=0.001,
    )
    max_seconds = _bounded_float_env(
        API_V1_REQUEST_DEADLINE_MAX_SECONDS_ENV,
        DEFAULT_API_V1_REQUEST_DEADLINE_MAX_SECONDS,
        floor=min_seconds,
    )
    min_seconds = min(max(min_seconds, HARD_MIN_API_V1_REQUEST_DEADLINE_SECONDS), HARD_MAX_API_V1_REQUEST_DEADLINE_SECONDS)
    max_seconds = min(max(max_seconds, min_seconds), HARD_MAX_API_V1_REQUEST_DEADLINE_SECONDS)
    configured = _bounded_float_env(
        API_V1_REQUEST_DEADLINE_SECONDS_ENV,
        DEFAULT_API_V1_REQUEST_DEADLINE_SECONDS,
        floor=min_seconds,
    )
    return min(max(configured, min_seconds), max_seconds)


def _api_v1_control_tombstone_ttl_seconds() -> float:
    configured = _bounded_float_env(
        API_V1_CONTROL_TOMBSTONE_TTL_SECONDS_ENV,
        DEFAULT_API_V1_CONTROL_TOMBSTONE_TTL_SECONDS,
        floor=1.0,
    )
    return min(configured, HARD_MAX_API_V1_CONTROL_TOMBSTONE_TTL_SECONDS)


def _api_v1_deadline_metadata_epoch(deadline_epoch: Any) -> dict[str, float]:
    if not isinstance(deadline_epoch, (int, float)):
        return {}
    remaining = max(float(deadline_epoch) - time.time(), 0.0)
    return {"request_deadline_remaining_seconds": remaining, "request_ttl_seconds": remaining}


def _api_v1_deadline_metadata(deadline_monotonic: Any, *, now_monotonic: float | None = None) -> dict[str, float]:
    if not isinstance(deadline_monotonic, (int, float)) or not math.isfinite(float(deadline_monotonic)):
        return {}
    now_monotonic = time.monotonic() if now_monotonic is None else now_monotonic
    remaining = max(float(deadline_monotonic) - now_monotonic, 0.0)
    return {
        "request_deadline_remaining_seconds": remaining,
        "request_ttl_seconds": remaining,
    }


def _valid_request_deadline_monotonic(value: Any) -> float | None:
    if not isinstance(value, (int, float)):
        return None
    numeric = float(value)
    if not math.isfinite(numeric):
        return None
    return numeric


def _bounded_control_next_poll_seconds(*, hint: float | None = None) -> float:
    base = min(_api_v1_poll_wait_seconds(), API_V1_CONTROL_NEXT_POLL_MAX_SECONDS)
    if hint is not None:
        base = min(base, hint)
    return max(base, 1.0)




def _api_v1_control_credential_digest(credential: str) -> str:
    return hashlib.sha256(credential.encode("utf-8")).hexdigest()


def _new_api_v1_control_credential() -> str:
    return secrets.token_urlsafe(32)


def _store_api_v1_control_credential(server_payload: dict[str, Any]) -> str:
    existing_digest = server_payload.get("api_v1_control_credential_digest")
    if isinstance(existing_digest, str) and existing_digest:
        # Existing owner credentials are never disclosed or rotated by re-registering.
        return ""
    credential = _new_api_v1_control_credential()
    server_payload["api_v1_control_credential_digest"] = _api_v1_control_credential_digest(credential)
    return credential


def _api_v1_server_control_credential_valid(server_payload: Any, credential: Any) -> bool:
    if not isinstance(server_payload, dict) or not isinstance(credential, str) or not credential:
        return False
    expected_digest = server_payload.get("api_v1_control_credential_digest")
    if not isinstance(expected_digest, str) or not expected_digest:
        return False
    return secrets.compare_digest(_api_v1_control_credential_digest(credential), expected_digest)

def _api_v1_default_capabilities() -> dict[str, Any]:
    return {
        "api_version": "v1",
        "supported_model_ids": list(DEFAULT_CAPABILITY_MODEL_IDS),
        "active_context_tier": DEFAULT_CONTEXT_TIER,
        "maximum_total_context_tokens": CONTEXT_TIER_ORDER[DEFAULT_CONTEXT_TIER],
        "default_output_token_reservation": 1024,
        "maximum_output_tokens": 1024,
        "max_concurrency": 1,
        "backend_class": "unknown",
    }


def _normalise_model_ids(value: Any) -> list[str] | None:
    if not isinstance(value, list) or not value:
        return None
    if len(value) > MAX_API_V1_MODEL_IDS_PER_NODE:
        return None
    normalized: list[str] = []
    for item in value:
        if not isinstance(item, str):
            return None
        model_id = item.strip().lower()
        if not model_id or len(model_id) > 128:
            return None
        if model_id not in normalized:
            normalized.append(model_id)
    return normalized


def _normalise_positive_int(value: Any, *, min_value: int = 1, max_value: int = 1_000_000) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if min_value <= value <= max_value:
        return value
    return None


def _normalise_api_v1_capabilities(value: Any) -> tuple[dict[str, Any] | None, str | None]:
    if value is None:
        return _api_v1_default_capabilities(), None
    if not isinstance(value, dict):
        return None, "capabilities must be an object"

    api_version = value.get("api_version", "v1")
    if api_version not in {"v1", 1}:
        return None, "capabilities.api_version must be v1"

    active_context_tier = value.get("active_context_tier") or value.get("context_tier")
    if not isinstance(active_context_tier, str):
        return None, "capabilities.active_context_tier must be a string"
    active_context_tier = active_context_tier.strip()
    if active_context_tier not in CONTEXT_TIER_ORDER:
        return None, "capabilities.active_context_tier is unsupported"

    supported_model_ids = _normalise_model_ids(value.get("supported_model_ids") or value.get("model_ids"))
    if supported_model_ids is None:
        return None, "capabilities.supported_model_ids must be a non-empty string list"

    max_context = _normalise_positive_int(value.get("maximum_total_context_tokens"))
    if max_context is None:
        return None, "capabilities.maximum_total_context_tokens must be a positive integer"
    if max_context < CONTEXT_TIER_ORDER[active_context_tier]:
        return None, "capabilities.maximum_total_context_tokens is below the active tier"

    default_reservation = _normalise_positive_int(value.get("default_output_token_reservation"))
    maximum_output = _normalise_positive_int(value.get("maximum_output_tokens"))
    max_concurrency = _normalise_positive_int(value.get("max_concurrency"), max_value=128)
    if default_reservation is None or maximum_output is None or max_concurrency is None:
        return None, "capability token reservations and concurrency must be positive integers"
    if default_reservation > maximum_output:
        return None, "default output reservation cannot exceed maximum output tokens"

    backend_class = value.get("backend_class", "unknown")
    if not isinstance(backend_class, str):
        return None, "capabilities.backend_class must be a string"
    backend_class = backend_class.strip().lower() or "unknown"
    if backend_class not in ALLOWED_BACKEND_CLASSES:
        backend_class = "unknown"

    return {
        "api_version": "v1",
        "supported_model_ids": supported_model_ids,
        "active_context_tier": active_context_tier,
        "maximum_total_context_tokens": max_context,
        "default_output_token_reservation": default_reservation,
        "maximum_output_tokens": maximum_output,
        "max_concurrency": max_concurrency,
        "backend_class": backend_class,
    }, None


def _context_tier_can_satisfy(active_tier: Any, requested_tier: str) -> bool:
    if not isinstance(active_tier, str):
        return False
    return CONTEXT_TIER_ORDER.get(active_tier, 0) >= CONTEXT_TIER_ORDER[requested_tier]


def _api_v1_active_in_flight_count(payload: dict[str, Any], *, now_monotonic: float | None = None) -> int:
    now = time.monotonic() if now_monotonic is None else now_monotonic
    with api_v1_in_flight_requests_lock:
        in_flight_requests = payload.get("api_v1_in_flight_requests")
        if not isinstance(in_flight_requests, dict):
            return 0
        in_flight_entries = list(in_flight_requests.values())
    active = 0
    for entry in in_flight_entries:
        expires_at = entry.get("expires_at") if isinstance(entry, dict) else entry
        if isinstance(expires_at, (int, float)) and expires_at > now:
            active += 1
    return active


def _api_v1_in_flight_entry_can_be_pruned(entry: Any, *, now_monotonic: float) -> bool:
    """Return whether an expired accounting entry has no live owner state left.

    Lease expiry alone is not terminal: a compute node can renew an expired
    accounting lease until the absolute request deadline.  Housekeeping may only
    prune legacy entries without deadline metadata, or deadline-backed entries
    after that authoritative deadline has elapsed.
    """
    expires_at = entry.get("expires_at") if isinstance(entry, dict) else entry
    if not isinstance(expires_at, (int, float)) or expires_at > now_monotonic:
        return False
    deadline_monotonic = (
        _valid_request_deadline_monotonic(entry.get("request_deadline_monotonic"))
        if isinstance(entry, dict)
        else None
    )
    return deadline_monotonic is None or deadline_monotonic <= now_monotonic


def _prune_api_v1_stale_in_flight_entries(payload: dict[str, Any], *, now_monotonic: float) -> int:
    """Expire deadline-backed in-flight work and drop legacy stale entries.

    Deadline-backed requests must use the normal terminal-state machinery so an
    expiry races atomically with response acceptance/cancellation and produces
    the owner-authenticated tombstone.  Only legacy entries without deadline
    metadata may be raw-pruned.
    """
    removed = 0
    expired_targets: list[tuple[str, str]] = []
    with api_v1_in_flight_requests_lock:
        in_flight_requests = payload.get("api_v1_in_flight_requests")
        if not isinstance(in_flight_requests, dict):
            return 0
        for request_id, entry in list(in_flight_requests.items()):
            if not _api_v1_in_flight_entry_can_be_pruned(entry, now_monotonic=now_monotonic):
                continue
            deadline_monotonic = (
                _valid_request_deadline_monotonic(entry.get("request_deadline_monotonic"))
                if isinstance(entry, dict)
                else None
            )
            client_public_key = entry.get("client_public_key") if isinstance(entry, dict) else None
            if deadline_monotonic is not None and isinstance(client_public_key, str) and client_public_key:
                expired_targets.append((client_public_key, request_id))
                continue
            in_flight_requests.pop(request_id, None)
            removed += 1
        if not in_flight_requests:
            payload.pop("api_v1_in_flight_requests", None)
    for client_public_key, request_id in expired_targets:
        _cancel_api_v1_request(
            client_public_key,
            request_id,
            status="expired",
            reason="provider_timeout",
        )
        removed += 1
    return removed

def _api_v1_node_load_snapshot(server_public_key: str, payload: dict[str, Any], *, now_monotonic: float | None = None) -> dict[str, int | float]:
    capabilities = payload.get("capabilities") if isinstance(payload, dict) else {}
    max_concurrency = capabilities.get("max_concurrency") if isinstance(capabilities, dict) else 1
    if not isinstance(max_concurrency, int) or isinstance(max_concurrency, bool) or max_concurrency < 1:
        max_concurrency = 1
    queue_depth = len(client_inference_requests.get(server_public_key, []))
    in_flight_count = _api_v1_active_in_flight_count(payload, now_monotonic=now_monotonic)
    raw_load = queue_depth + in_flight_count
    return {
        "queue_depth": queue_depth,
        "in_flight_count": in_flight_count,
        "max_concurrency": max_concurrency,
        "load_score": round(raw_load / max_concurrency, 6),
    }


def _api_v1_node_state(payload: dict[str, Any]) -> str:
    state = payload.get("state") or payload.get("status") or payload.get("lifecycle_state")
    return state.strip().lower() if isinstance(state, str) else ""


def _api_v1_node_has_ineligible_flag(payload: dict[str, Any]) -> bool:
    return any(payload.get(flag) is True for flag in ("failed", "recovering", "draining", "unregistering"))


def _api_v1_node_is_stale(payload: dict[str, Any], *, now_monotonic: float) -> bool:
    polling_until = payload.get("polling_until_monotonic")
    if isinstance(polling_until, (int, float)) and polling_until > now_monotonic:
        return False
    stale_after = payload.get("last_ping_duration", _server_stale_seconds())
    if not isinstance(stale_after, (int, float)):
        stale_after = _server_stale_seconds()
    return _server_ping_age_seconds(payload.get("last_ping")) > max(float(stale_after), 1.0)


def _api_v1_safe_selected_server_payload(server_public_key: str, capabilities: dict[str, Any]) -> dict[str, Any]:
    return {
        "public_key": server_public_key,
        "capabilities": {
            "api_version": "v1",
            "supported_model_ids": list(capabilities.get("supported_model_ids", [])),
            "active_context_tier": capabilities.get("active_context_tier"),
            "maximum_total_context_tokens": capabilities.get("maximum_total_context_tokens"),
            "default_output_token_reservation": capabilities.get("default_output_token_reservation"),
            "maximum_output_tokens": capabilities.get("maximum_output_tokens"),
            "max_concurrency": capabilities.get("max_concurrency"),
            "backend_class": capabilities.get("backend_class", "unknown"),
        },
    }


def _api_v1_scheduler_candidate(
    server_public_key: str,
    payload: dict[str, Any],
    *,
    requested_model: str | None,
    requested_context_tier: str,
    registration_index: int,
    now_monotonic: float,
    include_capacity_limited: bool = False,
) -> dict[str, Any] | None:
    if not isinstance(payload, dict) or not bool(payload.get(API_V1_SERVER_MARKER)):
        return None
    state = _api_v1_node_state(payload)
    if state in {"failed", "recovering", "draining", "unregistering"} or _api_v1_node_has_ineligible_flag(payload):
        return None
    if _api_v1_node_is_stale(payload, now_monotonic=now_monotonic):
        return None
    capabilities = payload.get("capabilities")
    if not isinstance(capabilities, dict):
        return None
    if capabilities.get("api_version") != "v1":
        return None
    active_tier = capabilities.get("active_context_tier")
    if not _context_tier_can_satisfy(active_tier, requested_context_tier):
        return None
    supported_models = capabilities.get("supported_model_ids")
    if not isinstance(supported_models, list) or not supported_models:
        return None
    if requested_model and requested_model not in supported_models:
        return None
    context_tokens = capabilities.get("maximum_total_context_tokens")
    if not isinstance(context_tokens, int) or isinstance(context_tokens, bool):
        return None
    tier_tokens = CONTEXT_TIER_ORDER.get(active_tier)
    if not tier_tokens or context_tokens < tier_tokens:
        return None
    load = _api_v1_node_load_snapshot(server_public_key, payload, now_monotonic=now_monotonic)
    capacity_limited = (
        load["in_flight_count"] >= load["max_concurrency"]
        or load["queue_depth"] >= _api_v1_max_queue_depth_per_node()
    )
    if capacity_limited and not include_capacity_limited:
        return None
    return {
        "server_public_key": server_public_key,
        "selected_server": _api_v1_safe_selected_server_payload(server_public_key, capabilities),
        "capabilities": dict(capabilities),
        "tier": active_tier,
        "tier_tokens": CONTEXT_TIER_ORDER[active_tier],
        "context_window_tokens": context_tokens,
        "registration_index": registration_index,
        "capacity_limited": capacity_limited,
        **load,
    }


def _pop_next_api_v1_request(public_key: str):
    queued_requests = client_inference_requests.get(public_key, [])
    if not queued_requests:
        return None

    first_request = None

    def _is_legacy_ciphertext_payload(payload):
        return all(key in payload for key in ('client_public_key', 'chat_history', 'cipherkey', 'iv'))

    for idx, candidate in enumerate(queued_requests):
        if bool(candidate.get('e2ee_v1')):
            first_request = queued_requests.pop(idx)
            break

    if first_request is None:
        while queued_requests:
            candidate = queued_requests[0]
            if _is_legacy_ciphertext_payload(candidate):
                first_request = queued_requests.pop(0)
                break
            queued_requests.pop(0)

    if first_request is not None and bool(first_request.get('e2ee_v1')):
        queued_requests[:] = [item for item in queued_requests if bool(item.get('e2ee_v1'))]

    if not queued_requests:
        client_inference_requests.pop(public_key, None)

    return first_request


def _evict_stale_servers() -> list[str]:
    _prune_terminal_requests()
    _expire_stale_pending_requests()
    _prune_api_v1_control_tombstones()
    default_stale_after = _server_stale_seconds()
    now_monotonic = time.monotonic()
    evicted: list[str] = []
    stale_candidates: list[tuple[str, int, float]] = []
    with server_round_robin_lock:
        server_items = list(known_servers.items())
    for _, payload in server_items:
        if isinstance(payload, dict):
            _prune_api_v1_stale_in_flight_entries(payload, now_monotonic=now_monotonic)
    with server_round_robin_lock:
        server_items = list(known_servers.items())
        for server_public_key, payload in server_items:
            polling_until = payload.get("polling_until_monotonic")
            if isinstance(polling_until, (int, float)) and polling_until > now_monotonic:
                continue
            if _api_v1_active_in_flight_count(payload, now_monotonic=now_monotonic) > 0:
                continue

            in_flight_until = payload.get("api_v1_in_flight_until_monotonic")
            if isinstance(in_flight_until, (int, float)) and in_flight_until > now_monotonic:
                continue
            payload.pop("api_v1_in_flight_until_monotonic", None)
            payload.pop("api_v1_in_flight_request_id", None)
            stale_after = payload.get("last_ping_duration", default_stale_after)
            if not isinstance(stale_after, (int, float)):
                stale_after = default_stale_after
            stale_after = max(float(stale_after), 1.0)
            if _server_ping_age_seconds(payload.get("last_ping")) <= stale_after:
                continue
            stale_candidates.append((server_public_key, id(payload), now_monotonic))

    for server_public_key, expected_payload_id, stale_cutoff_monotonic in stale_candidates:
        if _unregister_server(
            server_public_key,
            eviction_reason="stale_lease",
            expected_payload_id=expected_payload_id,
            stale_cutoff_monotonic=stale_cutoff_monotonic,
        ):
            evicted.append(server_public_key)
    return evicted


def _health_eligible_known_server_items() -> list[tuple[str, dict[str, Any]]]:
    """Snapshot legacy registrations that eviction would currently preserve."""
    default_stale_after = _server_stale_seconds()
    now_monotonic = time.monotonic()
    eligible: list[tuple[str, dict[str, Any]]] = []
    with server_round_robin_lock:
        server_items = list(known_servers.items())
    for server_public_key, payload in server_items:
        polling_until = payload.get("polling_until_monotonic")
        if isinstance(polling_until, (int, float)) and polling_until > now_monotonic:
            eligible.append((server_public_key, payload))
            continue
        if _api_v1_active_in_flight_count(payload, now_monotonic=now_monotonic) > 0:
            eligible.append((server_public_key, payload))
            continue
        in_flight_until = payload.get("api_v1_in_flight_until_monotonic")
        if isinstance(in_flight_until, (int, float)) and in_flight_until > now_monotonic:
            eligible.append((server_public_key, payload))
            continue
        stale_after = payload.get("last_ping_duration", default_stale_after)
        if not isinstance(stale_after, (int, float)):
            stale_after = default_stale_after
        if _server_ping_age_seconds(payload.get("last_ping")) <= max(float(stale_after), 1.0):
            eligible.append((server_public_key, payload))
    return eligible


def _api_v1_server_diagnostics(
    store: RelayStateStore | None = None, *, health_probe: bool = False
) -> list[dict[str, Any]]:
    store = store or _api_v1_store()
    now = time.time()
    diagnostics = []
    if health_probe and isinstance(store, InMemoryRelayStateStore):
        registrations, queue_depths, in_flight_counts, tombstones = (
            store.health_snapshot()
        )
        _reconcile_api_v1_stale_lease_evictions(store, tombstones)
    else:
        registrations = store.list()
        queue_depths = {
            record.node_id: len(store.queued_requests(record.node_id))
            for record in registrations
        }
        in_flight_counts = {
            record.node_id: len(store.active_claims(record.node_id))
            for record in registrations
        }
        if not health_probe:
            _reconcile_api_v1_stale_lease_evictions(store)
    for record in registrations:
        capabilities = record.capabilities
        queue_depth = queue_depths[record.node_id]
        in_flight = in_flight_counts[record.node_id]
        lease_remaining = max(record.lease_expires_at_epoch - now, 0.0)
        diagnostics.append({
            "server_public_key": record.node_id,
            "age_seconds": round(max(_api_v1_lease_seconds() - lease_remaining, 0.0), 3),
            "next_ping_in_x_seconds": _api_v1_lease_seconds(),
            "queue_depth": queue_depth,
            "in_flight_count": in_flight,
            "max_concurrency": capabilities.max_concurrency,
            "load_score": queue_depth + in_flight,
            "capabilities": {
                "api_version": "v1",
                "supported_model_ids": list(capabilities.supported_model_ids),
                "active_context_tier": capabilities.active_context_tier,
                "maximum_total_context_tokens": capabilities.maximum_total_context_tokens,
                "default_output_token_reservation": capabilities.default_output_token_reservation,
                "maximum_output_tokens": capabilities.maximum_output_tokens,
                "max_concurrency": capabilities.max_concurrency,
                "backend_class": capabilities.backend_class,
            },
        })
    return diagnostics


def _live_server_diagnostics(
    *,
    api_v1_only: bool = False,
    api_v1_diagnostics: list[dict[str, Any]] | None = None,
    store: RelayStateStore | None = None,
    health_probe: bool = False,
    known_server_items: list[tuple[str, dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    if api_v1_diagnostics is None:
        api_v1_diagnostics = _api_v1_server_diagnostics(
            store, health_probe=health_probe
        )
    diagnostics_by_key: dict[str, dict[str, Any]] = {}
    if not api_v1_only:
        if known_server_items is None:
            known_server_items = list(known_servers.items())
        for server_public_key, payload in known_server_items:
            queue_depth = len(client_inference_requests.get(server_public_key, []))
            diagnostics_by_key[server_public_key] = {
                "server_public_key": server_public_key,
                "age_seconds": round(_server_ping_age_seconds(payload.get("last_ping")), 3),
                "next_ping_in_x_seconds": payload.get("last_ping_duration"),
                "queue_depth": queue_depth,
                "in_flight_count": 0,
                "max_concurrency": None,
                "load_score": queue_depth,
                "capabilities": payload.get("capabilities"),
            }
    diagnostics_by_key.update(
        (node["server_public_key"], node) for node in api_v1_diagnostics
    )
    diagnostics = list(diagnostics_by_key.values())
    diagnostics.sort(key=lambda node: node["server_public_key"])
    return diagnostics

def _api_v1_round_robin_keys() -> list[str]:
    """Return API v1-capable compute node keys in registration order."""

    return [
        server_public_key
        for server_public_key, payload in known_servers.items()
        if bool(payload.get(API_V1_SERVER_MARKER))
    ]


def _remove_known_server(server_public_key: str) -> bool:
    """Remove a known server while preserving the API v1 round-robin cursor."""

    global server_round_robin_next_index
    with server_round_robin_lock:
        api_v1_ordered_keys = _api_v1_round_robin_keys()
        if server_public_key not in known_servers:
            return False

        is_api_v1_candidate = server_public_key in api_v1_ordered_keys
        if is_api_v1_candidate:
            removed_position = api_v1_ordered_keys.index(server_public_key)
            current_position = server_round_robin_next_index % len(api_v1_ordered_keys)

        known_servers.pop(server_public_key, None)

        if is_api_v1_candidate:
            remaining_count = len(api_v1_ordered_keys) - 1
            if remaining_count <= 0:
                server_round_robin_next_index = 0
            elif removed_position < current_position:
                server_round_robin_next_index = (current_position - 1) % remaining_count
            else:
                server_round_robin_next_index = current_position % remaining_count

        return True


_OWNER_CREDENTIAL_NOT_REQUIRED = object()


def _unregister_server(
    server_public_key: str,
    *,
    eviction_reason: str = "unregistered",
    expected_payload_id: int | None = None,
    stale_cutoff_monotonic: float | None = None,
    owner_credential: Any = _OWNER_CREDENTIAL_NOT_REQUIRED,
) -> bool | None:
    """Remove a compute node and associated per-server queue/session state."""

    with api_v1_terminal_transition_lock:
        in_flight_requests: dict[str, Any] = {}
        owner_digest = None
        with server_round_robin_lock:
            server_payload = known_servers.get(server_public_key)
            if isinstance(server_payload, dict):
                if expected_payload_id is not None and id(server_payload) != expected_payload_id:
                    return False
                if stale_cutoff_monotonic is not None:
                    polling_until = server_payload.get("polling_until_monotonic")
                    if isinstance(polling_until, (int, float)) and polling_until > stale_cutoff_monotonic:
                        return False
                    in_flight_until = server_payload.get("api_v1_in_flight_until_monotonic")
                    if isinstance(in_flight_until, (int, float)) and in_flight_until > stale_cutoff_monotonic:
                        return False
                    stale_after = server_payload.get("last_ping_duration", _server_stale_seconds())
                    if not isinstance(stale_after, (int, float)):
                        stale_after = _server_stale_seconds()
                    stale_after = max(float(stale_after), 1.0)
                    if _server_ping_age_seconds(server_payload.get("last_ping")) <= stale_after:
                        return False
                    if _api_v1_active_in_flight_count(server_payload, now_monotonic=stale_cutoff_monotonic) > 0:
                        return False
                owner_digest = server_payload.get("api_v1_control_credential_digest")
                if bool(server_payload.get(API_V1_SERVER_MARKER)) and owner_credential is not _OWNER_CREDENTIAL_NOT_REQUIRED:
                    if not _api_v1_server_control_credential_valid(server_payload, owner_credential):
                        return None
                with api_v1_in_flight_requests_lock:
                    raw_in_flight = server_payload.get("api_v1_in_flight_requests")
                    if isinstance(raw_in_flight, dict):
                        in_flight_requests = dict(raw_in_flight)
            removed = _remove_known_server(server_public_key)
            if removed:
                _record_api_v1_server_unregistered(server_public_key)
                with client_inference_requests_changed:
                    dropped_requests = list(client_inference_requests.pop(server_public_key, []) or [])
                    client_inference_requests_changed.notify_all()
            else:
                dropped_requests = []

        cancelled_queue_depth = 0
        for item in dropped_requests:
            if not isinstance(item, dict) or not bool(item.get("e2ee_v1")):
                continue
            _cancel_api_v1_request(
                item.get("client_public_key"),
                item.get("request_id"),
                status="cancelled",
                reason="server_unregistered",
            )
            cancelled_queue_depth += 1

        for request_id, entry in in_flight_requests.items():
            if not isinstance(request_id, str) or not request_id or not isinstance(entry, dict):
                continue
            client_public_key = entry.get("client_public_key")
            if _has_client_response_for_request(client_public_key, request_id):
                continue
            _add_api_v1_control_tombstone(
                server_public_key,
                request_id,
                client_public_key,
                status="cancelled",
                reason="server_unregistered",
                deadline_monotonic=entry.get("request_deadline_monotonic"),
                owner_digest=owner_digest,
            )
            _cancel_api_v1_request(
                client_public_key,
                request_id,
                status="cancelled",
                reason="server_unregistered",
            )
            cancelled_queue_depth += 1

    with stream_lock:
        stale_session_ids = [
            session_id
            for session_id, session in streaming_sessions.items()
            if session.get("server_public_key") == server_public_key
        ]
        for session_id in stale_session_ids:
            session = streaming_sessions.pop(session_id, None)
            if not session:
                continue
            client_public_key = session.get("client_public_key")
            if client_public_key:
                mapped_session_id = streaming_sessions_by_client.get(client_public_key)
                if mapped_session_id == session_id:
                    streaming_sessions_by_client.pop(client_public_key, None)

    LOGGER.info(
        "server.unregistered",
        extra={
            "server_fingerprint": _safe_key_fingerprint(server_public_key),
            "removed": removed,
            "cancelled_queue_depth": cancelled_queue_depth,
        },
    )
    if METRICS_MODE == "normal" and removed and eviction_reason in EVICTION_REASON_ENUM:
        try:
            COMPUTE_NODE_EVICTIONS_TOTAL.labels(eviction_reason).inc()
        except Exception:
            LOGGER.debug("metrics.eviction_increment_failed", extra={"reason": eviction_reason})
    return removed


def _can_resolve_gpu_host(hostname: str) -> bool:
    try:
        socket.getaddrinfo(hostname, None)
        return True
    except socket.gaierror:
        return False


@app.before_request
def _record_request_start():
    g.request_start_time = time.time()
    g.request_id = request.headers.get("X-Request-Id") or secrets.token_hex(8)
    if request.path.rstrip("/") == "/metrics" and not _metrics_token_is_valid():
        return Response("unauthorized\n", status=401, mimetype="text/plain")
    if request.path.rstrip("/") == "/metrics":
        if METRICS_MODE == "normal":
            try:
                _update_runtime_gauges()
            except Exception:
                LOGGER.error("metrics.gauge_update_failed", extra={"reason": "gauge_update_failed"})
                return Response("metrics unavailable\n", status=503, mimetype="text/plain")
    return None


@app.after_request
def _log_request(response: Response):
    endpoint = request.endpoint or "unknown"
    status_code = str(response.status_code)
    route = _normalise_http_route()
    status_class = _normalise_status_class(response.status_code)
    outcome = _outcome_for_response(response)
    provider_mode = "relay"

    if METRICS_MODE == "normal":
        try:
            REQUEST_COUNTER.labels(request.method, endpoint, status_code).inc()
            HTTP_REQUESTS_TOTAL.labels(_normalise_http_method(request.method), route, status_class, provider_mode, outcome).inc()
        except Exception:  # pragma: no cover - defensive metric increment
            LOGGER.debug(
                "metrics.increment_failed",
                extra={"route": route, "status_class": status_class, "outcome": outcome},
            )

    duration = None
    if hasattr(g, "request_start_time"):
        duration = max(time.time() - g.request_start_time, 0)
    if METRICS_MODE == "normal":
        try:
            HTTP_REQUEST_DURATION_SECONDS.labels(
                _normalise_http_method(request.method), route, status_class, provider_mode, outcome,
            ).observe(duration or 0.0)
        except Exception:  # pragma: no cover - defensive metric observation
            LOGGER.debug("metrics.duration_observe_failed", extra={"route": route})
        if outcome == "rate_limited" and _is_relay_inference_route(route):
            _record_terminal_outcome("rate_limited")

    if endpoint not in IGNORED_LOG_ENDPOINTS and request.path.rstrip("/") != "/metrics":
        LOGGER.info(
            "http.request",
            extra={
                "http_method": request.method,
                "http_route": route,
                "http_path": route,
                "http_status": int(status_code),
                "status_class": status_class,
                "duration_ms": round((duration or 0) * 1000, 2),
            },
        )

    if getattr(g, "request_id", None):
        response.headers.setdefault("X-Request-Id", g.request_id)

    if request.path.rstrip("/") == "/metrics":
        response.headers.setdefault("Cache-Control", "no-store")

    return response


@app.route("/metrics", methods=["GET"])
def metrics():
    try:
        payload = generate_latest(RELAY_METRICS_REGISTRY)
    except Exception:
        LOGGER.error("metrics.serialize_failed", extra={"reason": "serialize_failed"})
        return Response("metrics unavailable\n", status=503, mimetype="text/plain")
    return Response(payload, mimetype=CONTENT_TYPE_LATEST)


@app.route("/healthz", methods=["GET"])
def healthz():
    if DRAINING.is_set():
        return _draining_response()
    store = None
    close_store = False
    try:
        store, close_store = _api_v1_health_store()
        if isinstance(store, ValkeyRegistrationStore):
            started = time.monotonic()
            try:
                store.readiness()
            finally:
                RELAY_STATE_STORE_OPERATION_DURATION_SECONDS.labels("readiness").observe(
                    max(time.monotonic() - started, 0.0)
                )
        eligible_known_servers = _health_eligible_known_server_items()
        registered_servers = _live_server_diagnostics(
            store=store,
            health_probe=True,
            known_server_items=eligible_known_servers,
        )
        RELAY_STATE_STORE_UP.set(1)
    except ValkeySchemaIncompatibleError:
        RELAY_STATE_STORE_UP.set(0)
        RELAY_STATE_STORE_ERRORS_TOTAL.labels("readiness", "schema_incompatible").inc()
        return _schema_failure_response()
    except RelayStateStoreError:
        RELAY_STATE_STORE_UP.set(0)
        RELAY_STATE_STORE_ERRORS_TOTAL.labels("readiness", "unavailable").inc()
        return _store_failure_response()
    finally:
        if close_store and store is not None:
            try:
                store.close()
            except Exception:
                LOGGER.warning("relay.state_backend_cleanup_failed")
    gpu_host = app.config.get("gpu_host")
    configured_servers = app.config.get("relay_configured_servers", [])
    require_upstream_health = _env_truthy(REQUIRE_UPSTREAM_HEALTH_ENV, default=False)
    explicit_upstream_config = _has_explicit_relay_upstream_config(configured_servers)
    relay_only_mode = (not require_upstream_health) and (not explicit_upstream_config)
    active_upstream_servers = _active_upstream_reporting_servers(
        configured_servers,
        relay_only_mode=relay_only_mode,
    )
    required_upstream_servers = (
        _required_upstream_health_servers() if require_upstream_health else []
    )
    status = {
        "status": "ok",
        "upstream": app.config.get("upstream_url"),
        "upstreamHealthRequired": require_upstream_health,
        "relayOnly": relay_only_mode,
        "activeUpstreamServers": active_upstream_servers,
        "requiredUpstreamServers": required_upstream_servers,
        "gpuHost": gpu_host,
        "knownServers": len(eligible_known_servers),
        "registeredServers": registered_servers,
    }
    status["configuredUpstreamServers"] = configured_servers
    if app.config.get("public_base_url"):
        status["publicBaseUrl"] = app.config["public_base_url"]

    if require_upstream_health and gpu_host and not _can_resolve_gpu_host(gpu_host):
        status["status"] = "degraded"
        status.setdefault("details", {})["gpuHostResolution"] = "failed"
        LOGGER.warning(
            "healthz.resolution_failed",
            extra={"gpu_host": gpu_host, "require_upstream_health": require_upstream_health},
        )
        return jsonify(status), 503

    if not eligible_known_servers:
        status.setdefault("details", {})["knownServers"] = "empty"

    return jsonify(status)


@app.route("/livez", methods=["GET"])
def livez():
    return jsonify({"status": "alive"})


def _publish_availability_metrics(
    reason: str, schedulable: int, *, store_up: bool | None
) -> None:
    """Publish only fixed-cardinality, process-local availability observations."""

    RELAY_CHAT_AVAILABLE.set(1 if reason == "available" else 0)
    RELAY_SCHEDULABLE_COMPUTE_NODES.set(schedulable)
    if store_up is not None:
        RELAY_STATE_STORE_UP.set(1 if store_up else 0)
    for state in AVAILABILITY_STATE_ENUM:
        RELAY_CHAT_AVAILABILITY_STATE.labels(state).set(1 if state == reason else 0)


@app.extensions["tokenplace_public_limiter"].exempt
@app.route("/api/v1/relay/availability", methods=["GET"])
def api_v1_relay_availability():
    """Report canonical scheduler capacity without mutating shared state."""

    if DRAINING.is_set():
        # No backend operation occurred, so preserve its last observed health.
        _publish_availability_metrics("no_available_capacity", 0, store_up=None)
        response = jsonify({
            "available": False, "reason": "no_available_capacity",
            "registered_compute_nodes": 0, "healthy_compute_nodes": 0,
            "matching_compute_nodes": 0, "schedulable_compute_nodes": 0,
        })
        response.status_code = 503
        response.headers["Cache-Control"] = "no-store"
        return response

    store = None
    close_store = False
    started = time.monotonic()
    try:
        store, close_store = _api_v1_health_store()
        snapshot = store.inspect_eligibility(
            MODEL_ALIASES.get(DEFAULT_MODEL_IDS[0], DEFAULT_MODEL_IDS[0]),
            DEFAULT_CONTEXT_TIER,
        )
        draining = DRAINING.is_set()
        reason = "no_available_capacity" if draining else snapshot.reason
        counts = (
            snapshot.registered_compute_nodes,
            snapshot.healthy_compute_nodes,
            snapshot.matching_compute_nodes,
            0 if draining else snapshot.schedulable_compute_nodes,
        )
        _publish_availability_metrics(reason, counts[3], store_up=True)
        payload = {
            "available": reason == "available",
            "reason": reason,
            "registered_compute_nodes": counts[0],
            "healthy_compute_nodes": counts[1],
            "matching_compute_nodes": counts[2],
            "schedulable_compute_nodes": counts[3],
        }
        response = jsonify(payload)
        response.status_code = 200 if reason == "available" else 503
    except ValkeySchemaIncompatibleError:
        RELAY_STATE_STORE_ERRORS_TOTAL.labels("availability", "schema_incompatible").inc()
        _publish_availability_metrics("state_backend_unavailable", 0, store_up=False)
        response = jsonify({
            "available": False, "reason": "state_backend_unavailable",
            "registered_compute_nodes": 0, "healthy_compute_nodes": 0,
            "matching_compute_nodes": 0, "schedulable_compute_nodes": 0,
        })
        response.status_code = 503
    except RelayStateStoreError:
        RELAY_STATE_STORE_ERRORS_TOTAL.labels("availability", "unavailable").inc()
        _publish_availability_metrics("state_backend_unavailable", 0, store_up=False)
        response = jsonify({
            "available": False, "reason": "state_backend_unavailable",
            "registered_compute_nodes": 0, "healthy_compute_nodes": 0,
            "matching_compute_nodes": 0, "schedulable_compute_nodes": 0,
        })
        response.status_code = 503
    finally:
        RELAY_STATE_STORE_OPERATION_DURATION_SECONDS.labels("availability").observe(
            max(time.monotonic() - started, 0.0)
        )
        if close_store and store is not None:
            try:
                store.close()
            except Exception:
                LOGGER.warning("relay.state_backend_cleanup_failed")
    response.headers["Cache-Control"] = "no-store"
    return response
def _register_stream_session(server_public_key, client_public_key):
    """Create or replace the streaming session for a client/server pair."""

    if not client_public_key:
        return None

    session_id = secrets.token_urlsafe(16)
    now = time.time()
    session = {
        'session_id': session_id,
        'server_public_key': server_public_key,
        'client_public_key': client_public_key,
        'chunks': [],
        'status': 'open',
        'created_at': now,
        'updated_at': now,
    }

    with stream_lock:
        existing_session_id = streaming_sessions_by_client.get(client_public_key)
        if existing_session_id:
            streaming_sessions.pop(existing_session_id, None)
        streaming_sessions[session_id] = session
        streaming_sessions_by_client[client_public_key] = session_id

    return session


def _append_stream_chunk(session_id, chunk, final=False):
    """Append a streaming chunk to the active session."""

    with stream_lock:
        session = streaming_sessions.get(session_id)
        if not session:
            return False

        session['chunks'].append(chunk)
        session['updated_at'] = time.time()
        if final:
            session['status'] = 'closed'

    return True


def _pop_stream_chunks_for_client(client_public_key):
    """Retrieve queued streaming chunks for a client."""

    with stream_lock:
        session_id = streaming_sessions_by_client.get(client_public_key)
        if not session_id:
            return None

        session = streaming_sessions.get(session_id)
        if not session:
            streaming_sessions_by_client.pop(client_public_key, None)
            return None

        chunks = list(session['chunks'])
        session['chunks'].clear()
        session['updated_at'] = time.time()
        final = session['status'] == 'closed'

        if final:
            streaming_sessions.pop(session_id, None)
            streaming_sessions_by_client.pop(client_public_key, None)

    return session_id, chunks, final

@app.route('/')
def index():
    response = Response(_render_index_html(request.host), mimetype='text/html')
    response.headers["Cache-Control"] = "no-store"
    return response


def _release_metadata_response():
    response = jsonify(get_release_metadata(request.host))
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/api/v1/meta', methods=['GET'])
def api_v1_meta():
    return _release_metadata_response()


@app.route('/api/v1/version', methods=['GET'])
def api_v1_version():
    return _release_metadata_response()


# Generic route for serving static files
@app.route('/static/<path:path>')
def serve_static(path):
    if path == 'index.html':
        return index()
    response = send_from_directory(STATIC_DIR_PATH, path)
    if path in {'chat.js', 'chat_typing.js'}:
        response.headers['Cache-Control'] = (
            'public, max-age=31536000, immutable'
            if 'v' in request.args
            else 'no-cache'
        )
    return response



def _legacy_routes_enabled() -> bool:
    return str(os.getenv("TOKENPLACE_ENABLE_LEGACY_RELAY_ROUTES", "0")).strip().lower() in {"1", "true", "yes", "on"}


def _legacy_route_deprecated_response(route_name: str):
    return jsonify({
        "error": {
            "message": f"Legacy relay endpoint '{route_name}' is deprecated. Use API v1 relay E2EE routes.",
            "code": "legacy_relay_endpoint_deprecated",
            "deprecated": True,
        }
    }), 410


def _select_best_fit_server_key(*, model: str | None = None, context_tier: str = DEFAULT_CONTEXT_TIER) -> tuple[str | None, dict[str, Any], dict[str, Any] | None]:
    """Select an API v1 node by smallest capable tier, then least load, then RR tie-break."""

    global server_round_robin_next_index
    requested_model = model.strip().lower() if isinstance(model, str) and model.strip() else None
    if requested_model:
        requested_model = MODEL_ALIASES.get(requested_model, requested_model)
    now_monotonic = time.monotonic()
    with server_round_robin_lock:
        all_api_v1_keys = _api_v1_round_robin_keys()
        registered_count = len(all_api_v1_keys)
        current_index = server_round_robin_next_index % registered_count if registered_count else 0
        capacity_limited_count = 0
        capacity_limited_tier_counts: dict[str, int] = {}
        candidates = []
        for registration_index, server_public_key in enumerate(all_api_v1_keys):
            candidate = _api_v1_scheduler_candidate(
                server_public_key,
                known_servers.get(server_public_key, {}),
                requested_model=requested_model,
                requested_context_tier=context_tier,
                registration_index=registration_index,
                now_monotonic=now_monotonic,
                include_capacity_limited=True,
            )
            if candidate is not None and candidate["capacity_limited"]:
                capacity_limited_count += 1
                tier = candidate["tier"]
                capacity_limited_tier_counts[tier] = capacity_limited_tier_counts.get(tier, 0) + 1
            elif candidate is not None:
                candidates.append(candidate)

        eligible_tier_counts: dict[str, int] = {}
        for candidate in candidates:
            eligible_tier_counts[candidate["tier"]] = eligible_tier_counts.get(candidate["tier"], 0) + 1

        if not candidates:
            return None, {
                "eligible_count": 0,
                "eligible_node_count": 0,
                "requested_model": requested_model,
                "eligible_tier_counts": eligible_tier_counts or capacity_limited_tier_counts,
                "capacity_limited_tier_counts": capacity_limited_tier_counts,
                "registered_api_v1_count": registered_count,
                "round_robin_index": current_index,
                "round_robin_position": None,
                "selection_policy": API_V1_SELECTION_POLICY,
                "capacity_limited_node_count": capacity_limited_count,
            }, None

        selected_tier_tokens = min(candidate["tier_tokens"] for candidate in candidates)
        tier_candidates = [candidate for candidate in candidates if candidate["tier_tokens"] == selected_tier_tokens]
        selected_load_score = min(candidate["load_score"] for candidate in tier_candidates)
        load_candidates = [candidate for candidate in tier_candidates if candidate["load_score"] == selected_load_score]

        eligible_key = tuple(candidate["server_public_key"] for candidate in load_candidates)
        if eligible_key in api_v1_filtered_round_robin_next_positions:
            selected_load_index = api_v1_filtered_round_robin_next_positions[eligible_key] % len(load_candidates)
        else:
            selected_load_index = min(
                range(len(load_candidates)),
                key=lambda index: (load_candidates[index]["registration_index"] - current_index) % registered_count,
            )
        selected = load_candidates[selected_load_index]
        api_v1_filtered_round_robin_next_positions[eligible_key] = (selected_load_index + 1) % len(load_candidates)
        server_round_robin_next_index = (selected["registration_index"] + 1) % registered_count

        requested_tokens = CONTEXT_TIER_ORDER[context_tier]
        spillover = selected["tier_tokens"] > requested_tokens
        spillover_reason = None
        if spillover:
            spillover_reason = "no_smaller_eligible_node_available"

        selection = {
            "eligible_count": len(candidates),
            "eligible_node_count": len(candidates),
            "requested_model": requested_model,
            "eligible_tier_counts": eligible_tier_counts,
            "capacity_limited_tier_counts": capacity_limited_tier_counts,
            "round_robin_index": server_round_robin_next_index,
            "round_robin_position": selected_load_index,
            "selection_policy": API_V1_SELECTION_POLICY,
            "selected_queue_depth": selected["queue_depth"],
            "selected_in_flight_count": selected["in_flight_count"],
            "selected_load_score": selected["load_score"],
            "spillover": spillover,
            "spillover_reason": spillover_reason,
        }
        return selected["server_public_key"], selection, selected["selected_server"]


def _select_next_server_payload(*, api_v1: bool = False):
    global server_round_robin_next_index
    evicted = _evict_stale_servers()
    with server_round_robin_lock:
        if not known_servers:
            server_round_robin_next_index = 0
            if api_v1:
                return jsonify({
                    'error': {
                        'message': 'No registered compute nodes are available on this relay.',
                        'code': 'no_registered_compute_nodes',
                    }
                }), 503
            return jsonify({'error': {'message': 'No servers available','code': 503}}), 503
        if not api_v1:
            server_public_key = secrets.choice(list(known_servers.keys()))
            server_payload = dict(known_servers[server_public_key])
            return jsonify({'server_public_key': server_payload['public_key']})

    model = request.args.get("model") if api_v1 else None
    if api_v1 and not (isinstance(model, str) and model.strip()):
        model = DEFAULT_MODEL_IDS[0]
    context_tier = request.args.get("context_tier") if api_v1 else None
    context_tier = context_tier.strip() if isinstance(context_tier, str) and context_tier.strip() else DEFAULT_CONTEXT_TIER
    if api_v1 and context_tier not in CONTEXT_TIER_ORDER:
        return jsonify({'error': {'message': 'Unsupported context_tier', 'code': 'invalid_context_tier'}}), 400

    server_public_key, selection, server_payload = _select_best_fit_server_key(
        model=model,
        context_tier=context_tier,
    )
    if not server_public_key or server_payload is None:
        if selection.get("registered_api_v1_count", 0):
            if selection.get("capacity_limited_node_count", 0):
                return jsonify({
                    'error': {
                        'message': 'Registered compute nodes match the requested model/context tier, but all matching nodes are at capacity. Retry with backoff.',
                        'code': 'no_available_capacity',
                        'selection_policy': API_V1_SELECTION_POLICY,
                        'requested_context_tier': context_tier,
                        'requested_model': model,
                        'eligible_node_count': selection.get("eligible_node_count", 0),
                        'eligible_tier_counts': selection.get("eligible_tier_counts", {}),
                        'capacity_limited_node_count': selection.get("capacity_limited_node_count", 0),
                        'capacity_limited_tier_counts': selection.get("capacity_limited_tier_counts", {}),
                    }
                }), 503
            return jsonify({
                'error': {
                    'message': 'Registered compute nodes are available, but none match the requested model/context tier.',
                    'code': 'no_matching_compute_node',
                    'selection_policy': API_V1_SELECTION_POLICY,
                    'requested_context_tier': context_tier,
                    'requested_model': model,
                    'eligible_node_count': selection.get("eligible_node_count", 0),
                    'eligible_tier_counts': selection.get("eligible_tier_counts", {}),
                }
            }), 503
        return jsonify({
            'error': {
                'message': 'No registered compute nodes are available on this relay.',
                'code': 'no_registered_compute_nodes',
            }
        }), 503

    capabilities = server_payload.get("capabilities") if isinstance(server_payload, dict) else {}
    LOGGER.info(
        "relay.server_selected",
        extra={
            "server_fingerprint": _safe_key_fingerprint(server_public_key),
            "selection_policy": API_V1_SELECTION_POLICY,
            "round_robin_index": selection.get("round_robin_index"),
            "round_robin_position": selection.get("round_robin_position"),
            "requested_context_tier": context_tier,
            "requested_model": model,
            "eligible_count": selection.get("eligible_count"),
            "selected_context_tier": capabilities.get("active_context_tier"),
            "selected_load_score": selection.get("selected_load_score"),
            "spillover": selection.get("spillover"),
            "evicted_stale_count": len(evicted),
            "api_v1": api_v1,
        },
    )
    return jsonify({
        'server_public_key': server_payload['public_key'],
        'requested_context_tier': context_tier,
        'requested_model': model,
        'resolved_model': selection.get('requested_model'),
        'selected_context_tier': capabilities.get("active_context_tier"),
        'selected_context_window_tokens': capabilities.get("maximum_total_context_tokens"),
        'selected_model_support': capabilities.get("supported_model_ids", []),
        'selection_policy': API_V1_SELECTION_POLICY,
        'eligible_node_count': selection.get("eligible_node_count", selection.get("eligible_count", 0)),
        'eligible_tier_counts': selection.get("eligible_tier_counts", {}),
        'selected_queue_depth': selection.get("selected_queue_depth", 0),
        'selected_in_flight_count': selection.get("selected_in_flight_count", 0),
        'selected_load_score': selection.get("selected_load_score", 0),
        'spillover': bool(selection.get("spillover")),
        **({'spillover_reason': selection.get("spillover_reason")} if selection.get("spillover_reason") else {}),
    })

@app.route('/next_server', methods=['GET'])
def next_server():
    """
    Endpoint for clients to get the next server to send a request to.
    This allows the relay to load-balance requests across heterogeneous servers and clients in a random manner.

    Returns: a json response with the following keys:
        - server_public_key: the RSA-2048 public key of the selected server to send a request to
        - error: an error message with a message and a code
    """
    if not _legacy_routes_enabled():
        return _legacy_route_deprecated_response('/next_server')
    return _select_next_server_payload()


@app.route('/api/v1/relay/servers/next', methods=['GET', 'POST'])
def api_v1_relay_servers_next():
    """Atomically select and reserve an API-v1 compute node."""
    selection_input = request.args
    if request.method == "POST":
        # POST binds an explicit identity without exposing its cancellation proof in a URL.
        # Keep the compatibility GET behavior unchanged for existing clients.
        limit = 16 * 1024
        # Read one extra byte so a terminated stream with trailing whitespace
        # cannot be accepted merely because the bounded prefix is valid JSON.
        request.max_content_length = limit + 1
        raw = request.stream.read(limit + 1)
        if len(raw) > limit:
            return jsonify({'error': {'message': 'Reservation input too large',
                                      'code': 'reservation_input_too_large'}}), 413
        try:
            selection_input = app.json.loads(raw) if request.is_json else None
        except (ValueError, UnicodeError):
            selection_input = None
        required = {"client_public_key": 8192, "request_id": 8192, "cancel_token": 1024}
        optional = {"model": 128, "context_tier": 32}
        allowed = required | optional
        if (
            request.query_string
            or not isinstance(selection_input, dict)
            or not required.keys() <= selection_input.keys() <= allowed.keys()
            or any(
                not isinstance(value, str)
                or not value.isascii()
                or not value.strip()
                or len(value) > allowed[name]
                for name, value in selection_input.items()
            )
        ):
            return jsonify({'error': {'message': 'Invalid reservation input',
                                      'code': 'invalid_reservation_input'}}), 400
    requested_model = (selection_input.get("model") or DEFAULT_MODEL_IDS[0]).strip().lower()
    canonical_model = MODEL_ALIASES.get(requested_model, requested_model)
    tier = (selection_input.get("context_tier") or DEFAULT_CONTEXT_TIER).strip()
    if tier not in CONTEXT_TIER_ORDER:
        return jsonify({'error': {'message': 'Unsupported context_tier', 'code': 'invalid_context_tier'}}), 400
    client_key = selection_input.get("client_public_key") or f"selection-{secrets.token_hex(16)}"
    request_id = selection_input.get("request_id") or f"selection-{secrets.token_hex(16)}"
    cancel_token = selection_input.get("cancel_token") or secrets.token_hex(32)
    deadline = time.time() + _api_v1_request_deadline_seconds()
    try:
        with _admission_gate():
            if DRAINING.is_set():
                return _draining_response()
            result = _api_v1_store().select_and_reserve(
                client_key, request_id, canonical_model, tier, deadline, cancel_token
            )
        registration = _api_v1_store().get(result.selected_node_id)
        if registration is None:
            raise RelayStateNoCapacity("no scheduler capacity")
        # Compatibility-only discovery has no usable proof; callers that intend
        # to dispatch must bind an identity and retain the returned reservation.
        compatibility_selection = not selection_input.get("client_public_key") or not selection_input.get("request_id")
        if compatibility_selection:
            _api_v1_store().cancel_or_expire_request(client_key, request_id, cancel_token)
        caps = registration.capabilities
        payload = {
            'server_public_key': result.selected_node_id,
            'requested_context_tier': tier, 'requested_model': requested_model,
            'resolved_model': result.requested_model_id,
            'selected_context_tier': caps.active_context_tier,
            'selected_context_window_tokens': caps.maximum_total_context_tokens,
            'selected_model_support': list(caps.supported_model_ids),
            'selection_policy': API_V1_SELECTION_POLICY, 'eligible_node_count': 1,
            'eligible_tier_counts': {caps.active_context_tier: 1}, 'selected_queue_depth': 0,
            'selected_in_flight_count': len(_api_v1_store().active_claims(result.selected_node_id)),
            'selected_load_score': len(_api_v1_store().queued_requests(result.selected_node_id)),
            'spillover': caps.active_context_tier != tier,
        }
        if result.reservation_token is not None and not compatibility_selection:
            payload['reservation_token'] = result.reservation_token
            payload['request_deadline_epoch'] = result.request_deadline_epoch
        return jsonify(payload), 200, {"Cache-Control": "no-store"}
    except RelayStateNoCapacity:
        code = 'no_registered_compute_nodes' if not _api_v1_store().list() else 'no_available_capacity'
        return jsonify({'error': {'message': 'No compatible compute node is available', 'code': code}}), 503
    except RelayStateStoreError:
        return _store_failure_response()

@app.route('/relay/diagnostics', methods=['GET'])
def relay_diagnostics():
    """Live diagnostics for legacy and API v1 relay registered compute nodes."""
    _evict_stale_servers()
    try:
        api_v1_live_nodes = _live_server_diagnostics(api_v1_only=True)
        live_nodes = _live_server_diagnostics(
            api_v1_diagnostics=api_v1_live_nodes,
        )
    except RelayStateStoreError:
        return _store_failure_response()
    configured_servers = app.config.get("relay_configured_servers", [])
    require_upstream_health = _env_truthy(REQUIRE_UPSTREAM_HEALTH_ENV, default=False)
    explicit_upstream_config = _has_explicit_relay_upstream_config(configured_servers)
    relay_only_mode = (not require_upstream_health) and (not explicit_upstream_config)
    active_upstream_servers = _active_upstream_reporting_servers(
        configured_servers,
        relay_only_mode=relay_only_mode,
    )
    required_upstream_servers = (
        _required_upstream_health_servers() if require_upstream_health else []
    )
    diagnostics = {
        "relay_only": relay_only_mode,
        "upstream_health_required": require_upstream_health,
        "active_upstream_servers": active_upstream_servers,
        "required_upstream_servers": required_upstream_servers,
        "registered_compute_nodes": live_nodes,
        "total_registered_compute_nodes": len(live_nodes),
        "api_v1_registered_compute_nodes": api_v1_live_nodes,
        "total_api_v1_registered_compute_nodes": len(api_v1_live_nodes),
        "configured_upstream_servers": configured_servers,
    }
    response = jsonify(diagnostics)
    response.headers["Cache-Control"] = "no-store"
    return response


@app.route('/relay/api/v1/chat/completions', methods=['POST'])
def relay_api_v1_chat_completions():
    """Fail closed for relay-dispatched API v1 plaintext chat payloads."""

    return jsonify(
        {
            'error': {
                'type': 'service_unavailable_error',
                'code': 'distributed_api_v1_relay_disabled',
                'message': (
                    'Distributed relay API v1 chat completions are disabled pending '
                    'an end-to-end encrypted relay design.'
                ),
            }
        }
    ), 503


@app.route('/relay/api/v1/source', methods=['POST'])
def relay_api_v1_source():
    """Fail closed for relay-dispatched API v1 plaintext completion responses."""

    return jsonify(
        {
            'error': {
                'type': 'service_unavailable_error',
                'code': 'distributed_api_v1_relay_disabled',
                'message': (
                    'Distributed relay API v1 source dispatch is disabled pending '
                    'an end-to-end encrypted relay design.'
                ),
            }
        }
    ), 503

def _extract_ciphertext_envelope(payload, *, require_server_key=False):
    if not isinstance(payload, dict):
        return None, ('Invalid request data', 400)

    required = ['cipherkey', 'iv']
    has_ciphertext = 'ciphertext' in payload
    has_chat_history = 'chat_history' in payload
    if not has_ciphertext and not has_chat_history:
        return None, ('Invalid request data', 400)
    if require_server_key:
        required.insert(0, 'server_public_key')
    missing = [field for field in required if field not in payload]
    if missing:
        return None, ('Invalid request data', 400)

    envelope = {
        'client_public_key': payload.get('client_public_key'),
        'chat_history': payload.get('ciphertext', payload.get('chat_history')),
        'ciphertext': payload.get('ciphertext', payload.get('chat_history')),
        'cipherkey': payload['cipherkey'],
        'iv': payload['iv'],
    }
    if require_server_key:
        envelope['server_public_key'] = payload['server_public_key']
    if 'request_id' in payload:
        envelope['request_id'] = payload['request_id']
    if 'protocol' in payload:
        envelope['protocol'] = payload['protocol']
    if 'version' in payload:
        envelope['version'] = payload['version']
    if 'cancel_token' in payload:
        envelope['cancel_token'] = payload['cancel_token']
    return envelope, None




def _payload_has_plaintext_fields(payload):
    if not isinstance(payload, dict):
        return False
    forbidden_plaintext_fields = {"messages", "prompt", "input", "content", "response", "text"}
    return any(field in payload for field in forbidden_plaintext_fields)


def _payload_has_unexpected_relay_fields(payload, *, allow_server_public_key):
    """Reject unknown top-level keys so relay envelopes stay ciphertext-only by schema."""
    if not isinstance(payload, dict):
        return False
    allowed_fields = {
        "client_public_key",
        "ciphertext",
        "chat_history",
        "cipherkey",
        "iv",
        "request_id",
        "protocol",
        "version",
        "cancel_token",
        "reservation_token", "requested_model", "requested_context_tier", "request_deadline_epoch",
    }
    if allow_server_public_key:
        allowed_fields.add("server_public_key")
    return any(field not in allowed_fields for field in payload)


def _payload_has_unexpected_faucet_fields(payload):
    """Reject unknown top-level keys on the legacy faucet envelopes."""
    if not isinstance(payload, dict):
        return False
    allowed_fields = {
        "client_public_key",
        "server_public_key",
        "chat_history",
        "cipherkey",
        "iv",
        "stream",
    }
    return any(field not in allowed_fields for field in payload)


def _queue_client_response(client_public_key, envelope):
    """Queue an encrypted response while preserving per-request retrieval."""
    with client_responses_lock:
        existing = client_responses.get(client_public_key)
        if existing is None:
            client_responses[client_public_key] = envelope
            return
        if isinstance(existing, list):
            existing.append(envelope)
            return
        client_responses[client_public_key] = [existing, envelope]


def _safe_key_fingerprint(value: Any) -> str:
    if not isinstance(value, str) or not value:
        return "unknown"
    return f"{value[:8]}...{value[-4:]}" if len(value) > 12 else "short-key"


_ALLOWED_API_V1_TERMINAL_STATUSES = {"cancelled", "expired"}
_API_V1_UNREGISTER_TOMBSTONE_TTL_SECONDS = 300.0
api_v1_recently_unregistered_servers: dict[str, float] = {}
api_v1_recently_unregistered_servers_lock = threading.Lock()


def _record_api_v1_server_unregistered(server_public_key: str) -> None:
    if isinstance(server_public_key, str) and server_public_key:
        with api_v1_recently_unregistered_servers_lock:
            api_v1_recently_unregistered_servers[server_public_key] = time.monotonic()


def _api_v1_server_was_recently_unregistered(server_public_key: str) -> bool:
    if not isinstance(server_public_key, str) or not server_public_key:
        return False
    now = time.monotonic()
    with api_v1_recently_unregistered_servers_lock:
        expired_keys = [
            key
            for key, removed_at in api_v1_recently_unregistered_servers.items()
            if now - removed_at > _API_V1_UNREGISTER_TOMBSTONE_TTL_SECONDS
        ]
        for key in expired_keys:
            api_v1_recently_unregistered_servers.pop(key, None)
        return server_public_key in api_v1_recently_unregistered_servers


_ALLOWED_API_V1_TERMINAL_REASONS = {
    "cancelled",
    "client_timeout",
    "expired",
    "requester_cancelled",
    "requester_gave_up",
    "provider_timeout",
    "pending_request_ttl_exceeded",
    "server_unregistered",
}
api_v1_control_tombstones: dict[str, dict[str, Any]] = {}
api_v1_control_tombstones_lock = threading.Lock()


def _record_compute_control_state(state: str) -> None:
    if state not in {"active", "cancelled", "expired", "acknowledged", "completed_unavailable"}:
        state = "completed_unavailable"
    if METRICS_MODE == "normal":
        try:
            RELAY_COMPUTE_CONTROL_REQUESTS_TOTAL.labels(state).inc()
        except Exception:
            LOGGER.debug("metrics.compute_control_increment_failed", extra={"state": state})


def _record_compute_control_lease_renewal() -> None:
    if METRICS_MODE == "normal":
        try:
            RELAY_COMPUTE_CONTROL_LEASE_RENEWALS_TOTAL.inc()
        except Exception:
            LOGGER.debug("metrics.compute_control_lease_renewal_increment_failed")


def _control_tombstone_key(server_public_key: str, request_id: str) -> str:
    return f"{server_public_key}\0{request_id}"


def _prune_api_v1_control_tombstones(*, now_monotonic: float | None = None) -> None:
    now_monotonic = time.monotonic() if now_monotonic is None else now_monotonic
    with api_v1_control_tombstones_lock:
        for key, tombstone in list(api_v1_control_tombstones.items()):
            expires_at = tombstone.get("expires_at_monotonic") if isinstance(tombstone, dict) else None
            if not isinstance(expires_at, (int, float)) or expires_at <= now_monotonic:
                api_v1_control_tombstones.pop(key, None)


def _add_api_v1_control_tombstone(
    server_public_key: str | None,
    request_id: str | None,
    client_public_key: str | None,
    *,
    status: str,
    reason: str | None,
    deadline_monotonic: Any = None,
    owner_digest: str | None = None,
) -> None:
    if not server_public_key or not request_id:
        return
    status = _sanitize_terminal_status(status)
    reason = _sanitize_terminal_reason(reason, status)
    now = time.monotonic()
    if owner_digest is None:
        with server_round_robin_lock:
            server_payload = known_servers.get(server_public_key)
            if isinstance(server_payload, dict):
                owner_digest = server_payload.get("api_v1_control_credential_digest")
    tombstone = {
        "server_public_key": server_public_key,
        "request_id": request_id,
        "client_public_key": client_public_key,
        "status": status,
        "reason": reason,
        "deadline_monotonic": deadline_monotonic,
        "control_credential_digest": owner_digest,
        "expires_at_monotonic": now + _api_v1_control_tombstone_ttl_seconds(),
    }
    _prune_api_v1_control_tombstones(now_monotonic=now)
    with api_v1_control_tombstones_lock:
        api_v1_control_tombstones[_control_tombstone_key(server_public_key, request_id)] = tombstone


def _sanitize_terminal_status(value):
    return value if isinstance(value, str) and value in _ALLOWED_API_V1_TERMINAL_STATUSES else "cancelled"


def _sanitize_terminal_reason(value, status):
    return value if isinstance(value, str) and value in _ALLOWED_API_V1_TERMINAL_REASONS else status


def _mark_request_terminal(client_public_key, request_id, *, status="cancelled", reason=None):
    if not client_public_key or not request_id:
        return False
    status = _sanitize_terminal_status(status)
    reason = _sanitize_terminal_reason(reason, status)
    expires_at = time.time() + max(TERMINAL_REQUEST_TTL_SECONDS, 1.0)
    _prune_terminal_requests(now=time.time())
    with client_terminal_request_ids_lock:
        terminal_ids = client_terminal_request_ids.setdefault(client_public_key, {})
        if request_id in terminal_ids:
            return False
        terminal_ids[request_id] = {"status": status, "reason": reason, "expires_at": expires_at}
    return _record_request_terminal_outcome_once(
        client_public_key,
        request_id,
        _terminal_outcome_from_status_reason(status, reason),
    )


def _prune_terminal_requests(*, now=None):
    now = time.time() if now is None else now
    with client_terminal_request_ids_lock:
        for client_public_key, terminal_ids in list(client_terminal_request_ids.items()):
            if not isinstance(terminal_ids, dict):
                client_terminal_request_ids.pop(client_public_key, None)
                continue
            for request_id, terminal in list(terminal_ids.items()):
                expires_at = terminal.get("expires_at") if isinstance(terminal, dict) else None
                if not isinstance(expires_at, (int, float)) or expires_at <= now:
                    terminal_ids.pop(request_id, None)
            if not terminal_ids:
                client_terminal_request_ids.pop(client_public_key, None)
    with client_terminal_outcomes_lock:
        for client_public_key, recorded_ids in list(client_terminal_outcomes.items()):
            if not isinstance(recorded_ids, dict):
                client_terminal_outcomes.pop(client_public_key, None)
                continue
            for request_id, expires_at in list(recorded_ids.items()):
                if not isinstance(expires_at, (int, float)) or expires_at <= now:
                    recorded_ids.pop(request_id, None)
            if not recorded_ids:
                client_terminal_outcomes.pop(client_public_key, None)


def _get_terminal_request(client_public_key, request_id):
    if not client_public_key or not request_id:
        return None
    now = time.time()
    with client_terminal_request_ids_lock:
        terminal_ids = client_terminal_request_ids.get(client_public_key)
        if not terminal_ids:
            return None
        terminal = terminal_ids.get(request_id)
        if not isinstance(terminal, dict):
            terminal_ids.pop(request_id, None)
            return None
        expires_at = terminal.get("expires_at")
        if isinstance(expires_at, (int, float)) and expires_at <= now:
            terminal_ids.pop(request_id, None)
            if not terminal_ids:
                client_terminal_request_ids.pop(client_public_key, None)
            return None
        return terminal


def _remove_request_from_server_queues(client_public_key, request_id):
    removed = 0
    with client_inference_requests_changed:
        for server_public_key, queued_requests in list(client_inference_requests.items()):
            if not isinstance(queued_requests, list):
                continue
            kept = []
            removed_for_server = 0
            for item in queued_requests:
                if (
                    isinstance(item, dict)
                    and item.get("client_public_key") == client_public_key
                    and item.get("request_id") == request_id
                ):
                    removed += 1
                    removed_for_server += 1
                    LOGGER.info(
                        "relay.api_v1.request_removed_from_queue",
                        extra={
                            "server_fingerprint": _safe_key_fingerprint(server_public_key),
                        },
                    )
                    continue
                kept.append(item)
            if kept:
                client_inference_requests[server_public_key] = kept
            elif removed_for_server:
                client_inference_requests.pop(server_public_key, None)
        if removed:
            client_inference_requests_changed.notify_all()
    return removed


def _remove_client_responses_for_request(client_public_key, request_id):
    if not client_public_key or not request_id:
        return 0
    removed = 0
    with client_responses_lock:
        queued = client_responses.get(client_public_key)
        if queued is None:
            return 0
        if isinstance(queued, list):
            kept = []
            for candidate in queued:
                if isinstance(candidate, dict) and candidate.get("request_id") == request_id:
                    removed += 1
                    continue
                kept.append(candidate)
            if not kept:
                client_responses.pop(client_public_key, None)
            elif len(kept) == 1:
                client_responses[client_public_key] = kept[0]
            else:
                client_responses[client_public_key] = kept
            return removed
        if isinstance(queued, dict) and queued.get("request_id") == request_id:
            client_responses.pop(client_public_key, None)
            return 1
    return 0


def _clear_client_progress(client_public_key, request_id):
    if client_public_key and request_id:
        with client_progress_lock:
            return client_progress.pop((client_public_key, request_id), None) is not None
    return False


def _pop_client_progress(client_public_key, request_id):
    if not client_public_key or not request_id:
        return None
    with client_progress_lock:
        return client_progress.pop((client_public_key, request_id), None)


def _has_client_response_for_request(client_public_key, request_id):
    if not client_public_key or not request_id:
        return False
    with client_responses_lock:
        queued = client_responses.get(client_public_key)
        if isinstance(queued, list):
            return any(
                isinstance(candidate, dict) and candidate.get("request_id") == request_id
                for candidate in queued
            )
        return isinstance(queued, dict) and queued.get("request_id") == request_id


def _in_flight_entry_matches_client(entry, client_public_key):
    if isinstance(entry, dict):
        return entry.get("client_public_key") == client_public_key
    return False


def _cancel_api_v1_request(client_public_key, request_id, *, status="cancelled", reason=None):
    if not client_public_key or not request_id:
        return 0
    status = _sanitize_terminal_status(status)
    reason = _sanitize_terminal_reason(reason, status)
    with api_v1_terminal_transition_lock:
        _clear_client_progress(client_public_key, request_id)
        completed_won = _has_client_response_for_request(client_public_key, request_id)
        removed = _remove_request_from_server_queues(client_public_key, request_id)
        pending_removed = _clear_pending_request(client_public_key, request_id)
        in_flight_removed = 0
        with server_round_robin_lock:
            with api_v1_in_flight_requests_lock:
                for server_payload in known_servers.values():
                    server_public_key = server_payload.get("public_key") if isinstance(server_payload, dict) else None
                    in_flight_requests = server_payload.get("api_v1_in_flight_requests")
                    if not isinstance(in_flight_requests, dict) or request_id not in in_flight_requests:
                        continue
                    entry = in_flight_requests.get(request_id)
                    if _in_flight_entry_matches_client(entry, client_public_key):
                        deadline_monotonic = entry.get("request_deadline_monotonic") if isinstance(entry, dict) else None
                        in_flight_requests.pop(request_id, None)
                        in_flight_removed += 1
                        if not completed_won:
                            _add_api_v1_control_tombstone(
                                server_public_key,
                                request_id,
                                client_public_key,
                                status=status,
                                reason=reason,
                                deadline_monotonic=deadline_monotonic,
                            )
                        if not in_flight_requests:
                            server_payload.pop("api_v1_in_flight_requests", None)
        lifecycle_removed = bool(removed or pending_removed or in_flight_removed)
        if lifecycle_removed and not completed_won and not _has_client_response_for_request(client_public_key, request_id):
            _mark_request_terminal(client_public_key, request_id, status=status, reason=reason)
    LOGGER.info(
        "relay.api_v1.request_cancelled",
        extra={
            "client_fingerprint": _safe_key_fingerprint(client_public_key),
            "status": status,
            "reason": reason or status,
            "removed_from_queue": removed,
        },
    )
    return removed


def _mark_request_pending(client_public_key, request_id, *, cancel_token=None, deadline_monotonic=None):
    if not client_public_key or not request_id:
        return
    with client_pending_request_ids_lock:
        pending_ids = client_pending_request_ids.setdefault(client_public_key, {})
        pending_entry = {
            "queued_at": time.time(),
            "request_deadline_monotonic": _valid_request_deadline_monotonic(deadline_monotonic),
        }
        if isinstance(cancel_token, str) and cancel_token:
            pending_entry["cancel_token"] = cancel_token
        pending_ids[request_id] = pending_entry
        if pending_entry["request_deadline_monotonic"] is not None:
            client_pending_request_deadlines.setdefault(client_public_key, {})[request_id] = pending_entry["request_deadline_monotonic"]


def _clear_pending_request(client_public_key, request_id):
    if not client_public_key or not request_id:
        return False
    with client_pending_request_ids_lock:
        pending_ids = client_pending_request_ids.get(client_public_key)
        if not pending_ids:
            return False
        existed = request_id in pending_ids
        pending_ids.pop(request_id, None)
        if not pending_ids:
            client_pending_request_ids.pop(client_public_key, None)
        deadline_ids = client_pending_request_deadlines.get(client_public_key)
        if isinstance(deadline_ids, dict):
            deadline_ids.pop(request_id, None)
            if not deadline_ids:
                client_pending_request_deadlines.pop(client_public_key, None)
        return existed


def _clear_pending_requests_for_queued_items(queued_items):
    """Clear pending markers for queued API v1 envelopes that are being dropped."""
    for item in queued_items or []:
        if not isinstance(item, dict):
            continue
        if not bool(item.get("e2ee_v1")):
            continue
        _clear_pending_request(item.get("client_public_key"), item.get("request_id"))


def _pending_request_entry_is_expired(pending_entry, *, now=None, deadline_monotonic=None):
    entry_deadline = pending_entry.get("request_deadline_monotonic") if isinstance(pending_entry, dict) else None
    deadline = _valid_request_deadline_monotonic(entry_deadline)
    if deadline is None:
        deadline = _valid_request_deadline_monotonic(deadline_monotonic)
    if deadline is not None:
        return deadline <= time.monotonic()
    if PENDING_REQUEST_TTL_SECONDS <= 0:
        return False
    now = time.time() if now is None else now
    queued_at = pending_entry.get("queued_at") if isinstance(pending_entry, dict) else pending_entry
    try:
        return (now - float(queued_at)) > PENDING_REQUEST_TTL_SECONDS
    except (TypeError, ValueError):
        return True


def _pending_request_deadline(client_public_key, request_id):
    with client_pending_request_ids_lock:
        deadline_ids = client_pending_request_deadlines.get(client_public_key)
        if isinstance(deadline_ids, dict):
            return deadline_ids.get(request_id)
    return None


def _expire_pending_request_if_stale(client_public_key, request_id):
    if not client_public_key or not request_id:
        return False
    with client_pending_request_ids_lock:
        pending_entry = client_pending_request_ids.get(client_public_key, {}).get(request_id)
    if pending_entry is None or not _pending_request_entry_is_expired(pending_entry):
        deadline = _pending_request_deadline(client_public_key, request_id)
        if not isinstance(deadline, (int, float)) or deadline > time.monotonic():
            return False
    _cancel_api_v1_request(
        client_public_key,
        request_id,
        status="expired",
        reason="pending_request_ttl_exceeded",
    )
    return True


def _is_request_pending(client_public_key, request_id):
    if not client_public_key or not request_id:
        return False
    with client_pending_request_ids_lock:
        pending_entry = client_pending_request_ids.get(client_public_key, {}).get(request_id)
    if pending_entry is None:
        return False
    deadline = _pending_request_deadline(client_public_key, request_id)
    if _pending_request_entry_is_expired(pending_entry) or (
        isinstance(deadline, (int, float)) and deadline <= time.monotonic()
    ):
        _expire_pending_request_if_stale(client_public_key, request_id)
        return False
    return True


def _get_pending_cancel_token(client_public_key, request_id):
    if not client_public_key or not request_id:
        return None
    with client_pending_request_ids_lock:
        pending_entry = client_pending_request_ids.get(client_public_key, {}).get(request_id)
    if isinstance(pending_entry, dict):
        token = pending_entry.get("cancel_token")
        return token if isinstance(token, str) and token else None
    return None


def _cancel_token_for_queued_or_in_flight_request(client_public_key, request_id):
    token = _get_pending_cancel_token(client_public_key, request_id)
    if token:
        return token
    with client_inference_requests_changed:
        for queued_requests in client_inference_requests.values():
            if not isinstance(queued_requests, list):
                continue
            for item in queued_requests:
                if (
                    isinstance(item, dict)
                    and item.get("client_public_key") == client_public_key
                    and item.get("request_id") == request_id
                ):
                    token = item.get("cancel_token")
                    return token if isinstance(token, str) and token else None
    with server_round_robin_lock:
        with api_v1_in_flight_requests_lock:
            for server_payload in known_servers.values():
                in_flight_requests = server_payload.get("api_v1_in_flight_requests")
                if not isinstance(in_flight_requests, dict):
                    continue
                entry = in_flight_requests.get(request_id)
                if isinstance(entry, dict) and entry.get("client_public_key") == client_public_key:
                    token = entry.get("cancel_token")
                    return token if isinstance(token, str) and token else None
    return None


def _expire_stale_pending_requests():
    now = time.time()
    expired = []
    with client_pending_request_ids_lock:
        for client_public_key, pending_ids in list(client_pending_request_ids.items()):
            if not isinstance(pending_ids, dict):
                client_pending_request_ids.pop(client_public_key, None)
                continue
            deadline_ids = client_pending_request_deadlines.get(client_public_key)
            for request_id, pending_entry in list(pending_ids.items()):
                deadline = deadline_ids.get(request_id) if isinstance(deadline_ids, dict) else None
                if _pending_request_entry_is_expired(pending_entry, now=now, deadline_monotonic=deadline):
                    expired.append((client_public_key, request_id))
    for client_public_key, request_id in expired:
        if _has_client_response_for_request(client_public_key, request_id):
            continue
        _cancel_api_v1_request(
            client_public_key,
            request_id,
            status="expired",
            reason="pending_request_ttl_exceeded",
        )


def _pop_client_response(client_public_key, request_id=None):
    """Pop a queued encrypted response, optionally matching API v1 request id."""
    with client_responses_lock:
        if client_public_key not in client_responses:
            return None

        queued = client_responses[client_public_key]
        if isinstance(queued, list):
            if request_id:
                for idx, candidate in enumerate(queued):
                    if candidate.get('request_id') == request_id:
                        response = queued.pop(idx)
                        if not queued:
                            client_responses.pop(client_public_key, None)
                        elif len(queued) == 1:
                            client_responses[client_public_key] = queued[0]
                        _clear_pending_request(client_public_key, response.get('request_id'))
                        return response
                return None
            response = queued.pop(0)
            if not queued:
                client_responses.pop(client_public_key, None)
            elif len(queued) == 1:
                client_responses[client_public_key] = queued[0]
            _clear_pending_request(client_public_key, response.get('request_id'))
            return response

        if request_id and queued.get('request_id') != request_id:
            return None
        response = client_responses.pop(client_public_key)
        _clear_pending_request(client_public_key, response.get('request_id'))
        return response


@app.route('/api/v1/relay/servers/register', methods=['POST'])
def api_v1_relay_servers_register():
    auth_error = _validate_server_registration()
    if auth_error: return auth_error
    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400
    public_key = data.get('server_public_key')
    if not public_key:
        return jsonify({'error': {'message': 'Missing server public key', 'code': 400}}), 400
    capabilities, error = _normalise_api_v1_capabilities(data.get('capabilities'))
    if error:
        return jsonify({'error': {'message': error, 'code': 'invalid_capabilities'}}), 400
    typed = ComputeNodeCapabilities(
        tuple(capabilities['supported_model_ids'] or ('__unconfigured__',)), capabilities['active_context_tier'],
        capabilities['maximum_total_context_tokens'], capabilities['default_output_token_reservation'],
        capabilities['maximum_output_tokens'], capabilities['max_concurrency'], capabilities['backend_class'],
    )
    raw_credential = data.get('control_credential')
    created_credential = False
    try:
        store = _api_v1_store()
        existing = store.get(public_key)
        if existing:
            if not isinstance(raw_credential, str) or not raw_credential:
                return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
            store.renew(public_key, _credential_digest(raw_credential), capabilities=typed)
        else:
            raw_credential = secrets.token_urlsafe(32)
            created_credential = True
            store.register(public_key, typed, _credential_digest(raw_credential))
    except RelayStateCredentialMismatch:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    except RelayStateStoreError:
        return _store_failure_response()
    response = {'next_ping_in_x_seconds': _api_v1_lease_seconds(), 'poll_wait_seconds': _api_v1_poll_wait_seconds(),
                'relay_capabilities': {'encrypted_progress_v1': True}}
    if created_credential:
        response['control_credential'] = raw_credential
    return jsonify(response), 200



def _handle_server_unregister_request(*, invalid_error_shape: str = "api_v1"):
    """Handle idempotent compute-node unregister requests for relay routes."""

    auth_error = _validate_server_registration()
    if auth_error:
        return auth_error

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        if invalid_error_shape == "legacy":
            return jsonify({'error': 'Invalid request data'}), 400
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400

    public_key = data.get('server_public_key')
    if not isinstance(public_key, str) or not public_key.strip():
        if invalid_error_shape == "legacy":
            return jsonify({'error': 'Invalid public key'}), 400
        return jsonify({'error': {'message': 'Invalid public key', 'code': 400}}), 400

    removed = _unregister_server(public_key, owner_credential=data.get('control_credential'))
    if removed is None:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    return jsonify({'message': 'Server unregistered', 'removed': removed}), 200


@app.route('/api/v1/relay/servers/unregister', methods=['POST'])
def api_v1_relay_servers_unregister():
    auth_error = _validate_server_registration()
    if auth_error: return auth_error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not isinstance(data.get('server_public_key'), str):
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400
    credential = data.get('control_credential')
    if not isinstance(credential, str) or not credential:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    try:
        store = _api_v1_store()
        result = store.unregister_node_and_transition_work(data['server_public_key'], _credential_digest(credential))
        for _ in range(store.config.max_request_lifecycles + 1):
            if not result.continuation_required:
                break
            result = store.unregister_node_and_transition_work(data['server_public_key'], _credential_digest(credential))
        if result.continuation_required:
            raise RelayStateStoreError("unregister continuation exceeded lifecycle bound")
    except RelayStateCredentialMismatch:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    except RelayStateStoreError:
        return _store_failure_response()
    return jsonify({'message': 'Server unregistered', 'removed': result.state != 'not_found'}), 200

@app.route('/api/v1/relay/servers/poll', methods=['POST'])
def api_v1_relay_servers_poll():
    auth_error = _validate_server_registration()
    if auth_error: return auth_error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get('server_public_key'):
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400
    node = data['server_public_key']; credential = data.get('control_credential')
    if not isinstance(credential, str) or not credential:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    try:
        store = _api_v1_store()
        registration = store.get(node)
        if registration is None:
            return jsonify({'error': {'message': 'Server with the specified public key not found', 'code': 404}}), 404
        digest = _credential_digest(credential)
        registration = store.renew(node, digest)
        if registration is None:
            return jsonify({'error': {'message': 'Server with the specified public key not found', 'code': 404}}), 404
        lease_refresh_interval = max(min(store.config.lease_ttl_seconds / 2.0, 1.0), 0.05)
        next_lease_refresh = time.monotonic() + lease_refresh_interval
        wait_deadline = time.monotonic() + _api_v1_poll_wait_seconds()
        while True:
            if time.monotonic() >= next_lease_refresh:
                registration = store.renew(node, digest)
                if registration is None:
                    return jsonify({'error': {'message': 'Server with the specified public key not found', 'code': 404}}), 404
                next_lease_refresh = time.monotonic() + lease_refresh_interval
            with _admission_gate():
                if DRAINING.is_set():
                    return jsonify({'message': 'No requests available', 'next_ping_in_x_seconds': 0,
                                    'poll_wait_seconds': _api_v1_poll_wait_seconds()}), 200
                result = store.claim_queued_request(node, digest, node)
            if result.state != 'empty' or time.monotonic() >= wait_deadline:
                break
            time.sleep(min(0.05, max(wait_deadline - time.monotonic(), 0.0)))
    except RelayStateCredentialMismatch:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    except RelayStateStoreError:
        return _store_failure_response()
    if result.state == 'empty':
        return jsonify({'message': 'No requests available', 'next_ping_in_x_seconds': 0, 'poll_wait_seconds': _api_v1_poll_wait_seconds()}), 200
    env=result.envelope
    return jsonify({'client_public_key': result.client_public_key, 'request_id': result.request_id,
                    'chat_history': env.ciphertext, 'ciphertext': env.ciphertext, 'cipherkey': env.cipherkey, 'iv': env.iv,
                    'protocol': env.protocol, 'version': env.version, 'e2ee_v1': True,
                    'claim_generation': result.generation, **_api_v1_deadline_metadata_epoch(result.request_deadline_epoch)}), 200

@app.route('/api/v1/relay/servers/control', methods=['POST'])
def api_v1_relay_servers_control():
    auth_error = _validate_server_registration()
    if auth_error: return auth_error
    data = request.get_json(silent=True)
    if not isinstance(data, dict) or not data.get('server_public_key') or not data.get('request_id'):
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400
    node=data['server_public_key']; credential=data.get('control_credential')
    if not isinstance(credential, str) or not credential:
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    client_key=data.get('client_public_key'); generation=data.get('claim_generation')
    try:
        store = _api_v1_store()
        request_deadline = None
        if not client_key or not isinstance(generation, int):
            claimed = store.claimed_request(node, data['request_id'])
            if claimed is None:
                _record_compute_control_state("completed_unavailable")
                return jsonify({'status': 'completed/unavailable', 'next_poll_seconds': _bounded_control_next_poll_seconds()}), 200
            queued, claim = claimed
            client_key = queued.client_public_key
            generation = claim.generation
            request_deadline = claim.request_deadline_epoch
        result=store.renew_claim_or_read_control(node, _credential_digest(credential), node, client_key, data['request_id'], generation, acknowledge=data.get('acknowledge') is True or data.get('ack') is True)
    except RelayStateStoreError:
        return _store_failure_response()
    if result.state == 'owner_mismatch':
        return jsonify({'error': {'message': 'Missing or invalid relay server control credential', 'code': 403}}), 403
    status={'continued':'active','missing_or_expired':'completed/unavailable','stale_generation':'completed/unavailable','acknowledged':'completed/unavailable'}.get(result.state,result.state)
    metric_state = {
        'continued': 'active',
        'missing_or_expired': 'completed_unavailable',
        'stale_generation': 'completed_unavailable',
    }.get(result.state, result.state)
    _record_compute_control_state(metric_state)
    if result.state == 'continued':
        _record_compute_control_lease_renewal()
    return jsonify({'status': status, 'next_poll_seconds': _bounded_control_next_poll_seconds(), **(_api_v1_deadline_metadata_epoch(request_deadline) if request_deadline else {})}), 200

@app.route('/api/v1/relay/requests', methods=['POST'])
def api_v1_relay_requests():
    data=request.get_json(silent=True)
    envelope,error=_extract_ciphertext_envelope(data, require_server_key=True)
    if _payload_has_plaintext_fields(data) or _payload_has_unexpected_relay_fields(data, allow_server_public_key=True):
        return jsonify({'error': {'message': 'Unexpected relay payload fields are forbidden; send ciphertext envelope only', 'code': 400}}), 400
    if error:
        return jsonify({'error': {'message': error[0], 'code': error[1]}}), error[1]
    client_key=envelope.get('client_public_key'); request_id=envelope.get('request_id'); cancel=envelope.get('cancel_token')
    if not all(isinstance(x,str) and x for x in (client_key,request_id,cancel)):
        return jsonify({'error': {'message': 'Invalid request data', 'code': 400}}), 400
    node=envelope.pop('server_public_key'); model=data.get('requested_model') or DEFAULT_MODEL_IDS[0]; tier=data.get('requested_context_tier') or DEFAULT_CONTEXT_TIER
    deadline=data.get('request_deadline_epoch') or time.time()+_api_v1_request_deadline_seconds()
    token=data.get('reservation_token')
    try:
        store = _api_v1_store()
        if not isinstance(token,str) or not token:
            with _admission_gate():
                if DRAINING.is_set():
                    return _draining_response()
                selection=store.select_and_reserve(client_key,request_id,model,tier,deadline,cancel)
            token=selection.reservation_token
            if selection.selected_node_id != node or token is None:
                raise RelayStateInvalidReservation('reservation invalid')
        protocol = data.get('protocol', 'tokenplace_api_v1_relay_e2ee')
        if protocol == 'e2ee_v1':
            protocol = 'tokenplace_api_v1_relay_e2ee'
        result=store.enqueue_encrypted_request(client_key,request_id,token,node,model,tier,deadline,
            EncryptedRequestEnvelope(protocol,data.get('version',1),envelope['ciphertext'],envelope['cipherkey'],envelope['iv']),cancel)
        if result.created:
            LOGGER.info(
                "relay.api_v1.request_queued",
                extra={
                    "server_fingerprint": _safe_key_fingerprint(node),
                    "queue_depth": len(store.queued_requests(node)),
                },
            )
    except RelayStateInvalidReservation:
        return jsonify({'error': {'message': 'Invalid or stale reservation token', 'code': 'invalid_reservation'}}), 409
    except RelayStateConflict:
        return jsonify({'error': {'message': 'Request identity conflicts with existing lifecycle', 'code': 'request_conflict'}}), 409
    except (RelayStateNoCapacity,RelayStateCapacityExceeded):
        return jsonify({'error': {'message': 'Relay queue is at capacity', 'code': 'no_available_capacity'}}), 503
    except RelayStateStoreError:
        return _store_failure_response()
    return jsonify({'message':'Request received', 'retrieval_credential': token, **_api_v1_deadline_metadata_epoch(result.request_deadline_epoch)}),200

@app.route('/api/v1/relay/requests/cancel', methods=['POST'])
def api_v1_relay_requests_cancel():
    data=request.get_json(silent=True)
    if not isinstance(data,dict) or not data.get('client_public_key') or not data.get('request_id'):
        return jsonify({'error': {'message':'Invalid request data','code':400}}),400
    status = _sanitize_terminal_status(data.get('status'))
    requested_reason = _sanitize_terminal_reason(data.get('reason'), status)
    store_reason = 'request_deadline_expired' if status == 'expired' else 'requester_cancelled'
    try:
        result=_api_v1_store().cancel_or_expire_request(data['client_public_key'],data['request_id'],data.get('cancel_token'),status=status,reason=store_reason)
    except RelayStateCredentialMismatch:
        return jsonify({'error': {'message':'Missing or invalid cancel proof','code':403}}),403
    except RelayStateStoreError:
        return _store_failure_response()
    if result.state == 'invalid_cancellation_proof':
        return jsonify({'error': {'message':'Missing or invalid cancel proof','code':403}}),403
    if result.state in {'cancelled', 'expired'}:
        metric_reason = requested_reason if result.state == status else result.reason
        _record_request_terminal_outcome_once(
            data['client_public_key'], data['request_id'],
            _terminal_outcome_from_status_reason(result.state, metric_reason),
        )
    return jsonify({'status':result.state,'request_id':data['request_id'],'removed_from_queue':result.new_outcome}),200

@app.route('/api/v1/relay/responses', methods=['POST'])
def api_v1_relay_responses():
    auth_error=_validate_server_registration()
    if auth_error: return auth_error
    data=request.get_json(silent=True); envelope,error=_extract_ciphertext_envelope(data,require_server_key=False)
    response_fields = {
        'server_public_key', 'control_credential', 'claim_generation',
        'client_public_key', 'request_id', 'protocol', 'version',
        'ciphertext', 'chat_history', 'cipherkey', 'iv',
    }
    if _payload_has_plaintext_fields(data) or not isinstance(data, dict) or any(field not in response_fields for field in data):
        return jsonify({'error': {'message':'Unexpected relay payload fields are forbidden; send ciphertext envelope only','code':400}}),400
    if error:
        return jsonify({'error': {'message':'Invalid request data','code':400}}),400
    client_key=envelope.get('client_public_key'); request_id=envelope.get('request_id')
    if not client_key or not request_id:
        return jsonify({'error': {'message':'Invalid request data','code':400}}),400
    node=data.get('server_public_key'); credential=data.get('control_credential'); generation=data.get('claim_generation')
    if not isinstance(credential, str) or not credential:
        return jsonify({'error': {'message':'Missing or invalid relay server control credential','code':403}}),403
    try:
        store = _api_v1_store()
        lifecycle = None
        if isinstance(node, str) and isinstance(generation, int):
            request_digest = hashlib.sha256(b'request\0' + request_id.encode()).hexdigest()
            client_digest = hashlib.sha256(b'client\0' + client_key.encode()).hexdigest()
            claim = next((candidate for candidate in store.active_claims(node)
                          if candidate.request_identity_digest == request_digest
                          and candidate.client_identity_digest == client_digest
                          and candidate.generation == generation), None)
            if claim is not None:
                lifecycle = (None, claim)
        elif isinstance(node, str):
            request_digest = hashlib.sha256(b'request\0' + request_id.encode()).hexdigest()
            client_digest = hashlib.sha256(b'client\0' + client_key.encode()).hexdigest()
            claim = next((candidate for candidate in store.active_claims(node)
                          if candidate.request_identity_digest == request_digest
                          and candidate.client_identity_digest == client_digest), None)
            if claim is not None:
                lifecycle = (None, claim)
        if lifecycle is None:
            request_digest = hashlib.sha256(b'request\0' + request_id.encode()).hexdigest()
            client_digest = hashlib.sha256(b'client\0' + client_key.encode()).hexdigest()
            for registration in store.list():
                claim = next((candidate for candidate in store.active_claims(registration.node_id)
                              if candidate.request_identity_digest == request_digest
                              and candidate.client_identity_digest == client_digest), None)
                if claim is not None:
                    node = registration.node_id
                    lifecycle = (None, claim)
                    break
        if lifecycle is None:
            raise RelayStateConflict("request is not actively claimed")
        _, claim = lifecycle
        generation = generation if isinstance(generation, int) else claim.generation
        if store.get(node) is None:
            raise RelayStateConflict("request owner is unavailable")
        owner_digest = _credential_digest(credential)
        protocol = data.get('protocol', 'tokenplace_api_v1_relay_e2ee')
        if protocol == 'e2ee_v1':
            protocol = 'tokenplace_api_v1_relay_e2ee'
        result=store.accept_encrypted_response(node,owner_digest,node,client_key,request_id,generation,
            EncryptedResponseEnvelope(protocol,data.get('version',1),envelope['ciphertext'],envelope['cipherkey'],envelope['iv']))
    except RelayStateCredentialMismatch:
        return jsonify({'error': {'message':'Missing or invalid relay server control credential','code':403}}),403
    except RelayStateConflict:
        return jsonify({'error': {'message':'Request is no longer waiting for a response','code':'gone','status':'gone'}}),410
    except RelayStateStoreError:
        return _store_failure_response()
    if result.new_outcome:
        _record_request_terminal_outcome_once(client_key, request_id, "completed")
        LOGGER.info(
            "relay.api_v1.response_received",
            extra={"client_fingerprint": _safe_key_fingerprint(client_key)},
        )
    return jsonify({'message':'Response received and queued for client'}),200




_API_V1_PROGRESS_FIELDS = {
    "server_public_key", "client_public_key", "request_id", "control_credential",
    "protocol", "version", "ciphertext", "cipherkey", "iv",
}
_API_V1_PROGRESS_CLIENT_FIELDS = {
    "client_public_key", "request_id", "protocol", "version", "ciphertext", "cipherkey", "iv",
}


@app.route('/api/v1/relay/progress', methods=['POST'])
def api_v1_relay_progress():
    auth_error=_validate_server_registration()
    if auth_error: return auth_error
    data=request.get_json(silent=True)
    if (not isinstance(data,dict) or set(data)!=_API_V1_PROGRESS_FIELDS or _payload_has_plaintext_fields(data)
            or data.get('protocol') not in {'e2ee_v1', 'tokenplace_api_v1_relay_e2ee'}
            or data.get('version') != 1
            or any(not isinstance(data.get(field), str) or not data.get(field)
                   for field in ('server_public_key', 'client_public_key', 'request_id', 'control_credential',
                                 'ciphertext', 'cipherkey', 'iv'))):
        LOGGER.info("relay.api_v1.progress", extra={"progress_outcome": "rejected_schema"})
        return jsonify({'error': {'message':'Invalid encrypted progress schema','code':400}}),400
    node=data['server_public_key']; client_key=data['client_public_key']; request_id=data['request_id']
    protocol = ('tokenplace_api_v1_relay_e2ee'
                if data['protocol'] == 'e2ee_v1' else data['protocol'])
    cd=hashlib.sha256(b'client\0'+client_key.encode()).hexdigest(); rd=hashlib.sha256(b'request\0'+request_id.encode()).hexdigest()
    try:
        store = _api_v1_store()
        claim=next((c for c in store.active_claims(node) if c.client_identity_digest==cd and c.request_identity_digest==rd),None)
        if claim is None:
            LOGGER.info("relay.api_v1.progress", extra={"progress_outcome": "rejected_lifecycle"})
            return jsonify({'error': {'message':'Progress request is not active for this owner','code':410}}),410
        result=store.replace_encrypted_progress_if_claimed(node,_credential_digest(data['control_credential']),node,client_key,request_id,claim.generation,
            EncryptedProgressEnvelope(protocol,data['version'],data['ciphertext'],data['cipherkey'],data['iv']))
    except RelayStateCredentialMismatch:
        LOGGER.info("relay.api_v1.progress", extra={"progress_outcome": "rejected_auth"})
        return jsonify({'error': {'message':'Missing or invalid relay server control credential','code':403}}),403
    except RelayStateConflict:
        LOGGER.info("relay.api_v1.progress", extra={"progress_outcome": "rejected_lifecycle"})
        return jsonify({'error': {'message':'Progress request is not active for this owner','code':410}}),410
    except RelayStateStoreError:
        return _store_failure_response()
    LOGGER.info("relay.api_v1.progress", extra={"progress_outcome": result.state})
    return jsonify({'message':'Encrypted progress accepted'}),202

@app.route('/api/v1/relay/responses/retrieve', methods=['POST'])
def api_v1_relay_responses_retrieve():
    data=request.get_json(silent=True)
    if not isinstance(data,dict) or not data.get('client_public_key') or not data.get('request_id'):
        return jsonify({'error': {'message':'Invalid request data','code':400}}),400
    try:
        result=_api_v1_store().retrieve_encrypted_response(data['client_public_key'],data['request_id'],data.get('retrieval_credential'),data.get('acknowledgement_token'))
    except RelayStateStoreError:
        return _store_failure_response()
    if result.state=='pending':
        progress=result.progress
        return jsonify({'status':'pending',**_api_v1_deadline_metadata_epoch(result.request_deadline_epoch),**({'encrypted_progress': {'client_public_key':data['client_public_key'],'request_id':data['request_id'],'protocol':progress.protocol,'version':progress.version,'ciphertext':progress.ciphertext,'cipherkey':progress.cipherkey,'iv':progress.iv}} if progress else {})}),202
    if result.state=='response_ready':
        env=result.envelope
        LOGGER.info(
            "relay.api_v1.response_retrieved",
            extra={
                "client_fingerprint": _safe_key_fingerprint(
                    data['client_public_key']
                )
            },
        )
        return jsonify({'client_public_key':data['client_public_key'],'request_id':data['request_id'],'protocol':env.protocol,'version':env.version,'ciphertext':env.ciphertext,'chat_history':env.ciphertext,'cipherkey':env.cipherkey,'iv':env.iv,'acknowledgement_token':result.acknowledgement_token}),200
    if result.state=='acknowledged': return jsonify({'status':'acknowledged'}),200
    if result.state in {'cancelled','expired','completed_unavailable','retrieval_expired'}:
        return jsonify({'error': {'message':f'Request {result.state}','code':result.state,'status':result.state,'reason':result.state}}),410
    if result.state in {'invalid_retrieval_credential','invalid_acknowledgement'}:
        return jsonify({'error': {'message':'Missing or invalid retrieval proof','code':403}}),403
    return jsonify({'error': {'message':f"Unknown request_id: {data['request_id']}",'code':404}}),404

@app.route('/faucet', methods=['POST'])
def faucet():
    """
    Endpoint for clients to request inference given a public key.
    The public key uniquely identifies the server to send the request to,
    mitigating the need to expose server URLs and force the servers to expose certain ports (as these
    servers interact in a RESTful way to maximize ease of use on consumer devices).

    The request body should be application/json and contain the following keys:
        - client_public_key: a unique identifier for the client (RSA-2048 public key) requesting inference
        - server_public_key: a unique identifier for the server (RSA-2048 public key) from which to request
            inference
        - chat_history: a string of ciphertext, encrypted with the server_public_key, which when decrypted,
            conforms to a list of objects with the the following JSON format:
            - role: the role of the message sender (either 'user' or 'assistant')
            - content: the message content
        - cipherkey: the AES key used to encrypt the chat_history, encrypted with the server_public_key
        - iv: the initialization vector used in the AES encryption of the chat_history

    Returns: a json response with the following keys:
        - chat_history: a string of ciphertext encrypted with the client_public_key, which when decrypted,
            conforms to a list of objects with the the following JSON format:
            - role: the role of the message sender (either 'user' or 'assistant')
            - content: the message content

    The request can either start a conversation with a single user message, or continue a conversation
    with a list of chat messages between the user and the assistant. Clients and servers may implement
    diffing mechanisms to determine if conversations were altered, but this is intentionally built in a
    stateless manner to minimize complexity and maximize scalability. It's trivially easy to identify
    tampering from either party, so enforcing it on the relay is a non-goal, especially since communication
    between the client and the server uses mandatory end-to-end encryption. This relay path must remain
    ciphertext-only (+ safe routing metadata) and fail closed for plaintext payloads or bypass attempts.

    Example request:

    {
        "client_public_key": "LS0tLS1CRUdJTiBQVUJMSUMgS0VZLS0tLS0KTUlJQklqQU5CZ2txaGtpRzl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUF3ZFpidTljcGwvclk4dFVrM3BoQwoxNTVnRm02OTRJOTd5YUJURkZSZ25PQjhlbXlZWWJCbDdlTFNTcVJOUTg2cDQzK1hldXdYcHpTcnc4SXJRdTZaCjA2cWJ0SlJmcy93bC84Y1BJZzVWdWtVRjBPSEJ2MFFnRkxwdFBSZUVUOXlKMFNEbUcxQlhwazJieXE2YUI3bG4KbFBNSytZb1VxQ0dLSzVRMXlHVFUzNC9YOHE0Q1VlYWJjL0RVRFRsNEUxdlkwK3EzaTZIMEZrd1Z3TGQ1bWpoegpzeHlqNjZxRU5kblF5RkEyVTZlU0tORHhaOGdLMC84YzVHbGhDV3ZTUmF1ZE10R2ZVNkZTTzJoSmMyb0NKYW5vCmtFNWNGeEFLQjY1eHRWRXdJYUY1UTVYUm0zajg5Ym1tWGFSYzBjcGZlMFhJYW9qQ3YvdTcxWi9wRjU4clJKOGsKQndJREFRQUIKLS0tLS1FTkQgUFVCTElDIEtFWS0tLS0tCg==",
        "server_public_key": "LS0tLS1CRUdJTiBQVUJMSUMgS0VZLS0tLS0KTUlJQklqQU5CZ2txaGtpRzl3MEJBUUVGQUFPQ0FROEFNSUlCQ2dLQ0FRRUF4M0VLUGkvNVNGc3JsaUZVQnMvagphcW8xY2RUKzl4cUNoZUt2bHl1dVpGNG5JVFVLbW5ZSmtUVE9GL3JNME9nMTM3b1d6RzhwOWdBREtOMWxoYWtVCjBwdkNZeVh3c3dEV3JMU0ZOTVc0d1B0cWpjaUxIbGhrQ3REQ3N3WjhMazd4NE1IOExHYTVTVzkzdHc4eWQrSGIKNTd0N1NaL0pneEtIZE5QUmh4Tjh2Q1pOOXQ4OWIxaklxaHZyNVBIZk9LSC9pc0hxWXIwdUxsVW9XaTdzenVpVApJZEcrS1UyNFFqQkxCK1RZaDdpVy9XTWF2VEhzRSt6dUxlVkJKSmdYTmZuNk15K3ZxaEJyY2RDeWZ2VG1vQVZ1CkRjckFkZ1NoQ1plL01GT3RRdDlEb3loNUx3ck03U3NmQVoxa0x1Rm43VjloNGw4V3JVOFdWaHdGYmE4TlNmUFMKalFJREFRQUIKLS0tLS1FTkQgUFVCTElDIEtFWS0tLS0tCg==",
        "chat_history": "v61G8y7z1WYGLnGJ27f+A0daaxNWexT9Tm6uN/yibmvZTuQQGuQPaoczVXigZayK",
        "cipherkey": "B+ewTtXyl0dezVTQ1gTXxASj4PqKKfqdfcBrSV5yyKQnIz8voK2+dFUnJx6EXxEIpyXZ/BymXCs9YLOJceCsaYyQCRvWYEzLWrKDJpGpkKWZNkpKigqsGBwD+qZlW7Vxjj91eqVunLBxpUTB3rcsw7zuuW/jTtWnRe8UW/y0c8ZDw8rYbIHmDs3IykNfThWhE2K0olMLkUTOhr6+yfRh4fb3WHvTdUtCzIrjOSwaA7OgpdlaqiZ/qbLsdfaSmNCKNh6AL4eJN0ifYq89ETeTA77IDyww2YIvJqWm4DdlgV4I14Ker5RCmdTBabPLJjFuXm7YaI57IfSsTAghLYX+Ww==",
        "iv": "yUR11oNkM/ZQeGuRF6JHAw=="
    }
    """
    if not _legacy_routes_enabled():
        return _legacy_route_deprecated_response('/faucet')

    _evict_stale_servers()
    # Parse the request data
    data = request.get_json()
    if _payload_has_plaintext_fields(data):
        return jsonify({
            'error': {
                'message': 'Plaintext relay payload fields are forbidden; send ciphertext envelope only',
                'code': 400
            }
        }), 400
    if _payload_has_unexpected_faucet_fields(data):
        return jsonify({
            'error': {
                'message': 'Unexpected relay payload fields are forbidden; send ciphertext envelope only',
                'code': 400,
            }
        }), 400

    if not data or 'server_public_key' not in data or 'chat_history' not in data or 'cipherkey' not in data or 'iv' not in data:
        return jsonify({
            'error': {
                'message': 'Invalid request data',
                'code': 400
            }
        }), 400

    server_public_key = data['server_public_key']
    chat_history_ciphertext = data['chat_history']
    cipherkey = data['cipherkey']
    iv = data['iv']  # Extract the IV from the request data
    stream_requested = bool(data.get('stream', False))
    client_public_key = data.get('client_public_key', None)

    if stream_requested and not client_public_key:
        return jsonify({
            'error': {
                'message': 'Streaming requests require a client public key',
                'code': 400,
            }
        }), 400

    # Check if the server with the specified public key is known
    if server_public_key not in known_servers:
        return jsonify({'error': {'message': 'Server with the specified public key not found', 'code': 404}}), 404

    # Append the client's request to the list of requests for the server
    with client_inference_requests_changed:
        client_inference_requests.setdefault(server_public_key, []).append({
            'chat_history': chat_history_ciphertext,
            'client_public_key': client_public_key,
            'cipherkey': cipherkey,
            'iv': iv,  # Include the IV in the saved client's request
            'stream': stream_requested,
        })
        client_inference_requests_changed.notify_all()
    return jsonify({'message': 'Request received'}), 200

@app.route('/sink', methods=['POST'])
def sink():
    """
    Endpoint for server instances to announce their availability (offering a compute sink).
    The request body should be application/json and contain the following keys:
        - server_public_key: a unique identifier for the server

    Returns: a json response with the following keys:
        - client_public_key: if present, chat_history will be present as well, and the client_public_key
            will be the public key used by the server when it returns the chat_history in ciphertext.
        - chat_history: a string of ciphertext, encrypted with the server's public key.
            Conforms to the same JSON format as the request body.
        - next_ping_in_x_seconds: the number of seconds after which the server should send the next ping
    """
    if not _legacy_routes_enabled():
        return _legacy_route_deprecated_response('/sink')

    _evict_stale_servers()
    auth_error = _validate_server_registration()
    if auth_error:
        return auth_error

    data = request.get_json()
    if not isinstance(data, dict):
        return jsonify({'error': 'Invalid request data'}), 400
    public_key = data.get('server_public_key', None)

    raw_batch_size = data.get('max_batch_size') if isinstance(data, dict) else None
    max_batch_size = 1
    if raw_batch_size is not None:
        try:
            max_batch_size = int(raw_batch_size)
        except (TypeError, ValueError):
            return jsonify({'error': 'Invalid max_batch_size'}), 400
        if max_batch_size < 1:
            return jsonify({'error': 'Invalid max_batch_size'}), 400

    if public_key is None:
        return jsonify({'error': 'Invalid public key'}), 400

    # Update or add the server to known_servers
    with server_round_robin_lock:
        if public_key in known_servers:
            known_servers[public_key]['last_ping'] = datetime.now()
        else:
            known_servers[public_key] = {
                'public_key': public_key,
                'last_ping': datetime.now(),
                'last_ping_duration': 10
            }
        next_ping_duration = known_servers[public_key]['last_ping_duration']

    response_data = {
        'next_ping_in_x_seconds': next_ping_duration
    }

    # Check if there are any client requests for this server
    with client_inference_requests_changed:
        queued_requests = client_inference_requests.get(public_key, [])
        if queued_requests:
            batch = []
            while queued_requests and len(batch) < max_batch_size:
                request_payload = queued_requests[0]
                if 'api_v1_request' in request_payload:
                    queued_requests.pop(0)
                    LOGGER.warning(
                        "relay.api_v1_plaintext_payload_dropped",
                        extra={"server_public_key": public_key},
                    )
                    continue
                if request_payload.get('e2ee_v1'):
                    LOGGER.warning(
                        "relay.api_v1_ciphertext_payload_skipped",
                        extra={"server_public_key": public_key},
                    )
                    break
                request_payload = queued_requests.pop(0)
                if request_payload.get('stream'):
                    session = _register_stream_session(
                        public_key,
                        request_payload.get('client_public_key'),
                    )
                    if session is not None:
                        request_payload['stream_session_id'] = session['session_id']
                batch.append(request_payload)
            if batch:
                first_request = batch[0]
                response_data['client_public_key'] = first_request.get('client_public_key')
                response_data['chat_history'] = first_request.get('chat_history')
                response_data['cipherkey'] = first_request.get('cipherkey')
                response_data['iv'] = first_request.get('iv')

                if first_request.get('stream') and first_request.get('stream_session_id'):
                    response_data['stream'] = True
                    response_data['stream_session_id'] = first_request['stream_session_id']

                if max_batch_size > 1:
                    response_data['batch'] = batch

    return jsonify(response_data)


@app.route('/unregister', methods=['POST'])
def unregister():
    """Explicitly unregister a compute node and clear relay queue/session state."""
    return _handle_server_unregister_request(invalid_error_shape="legacy")

@app.route('/source', methods=['POST'])
def source():
    """
    Receives encrypted responses from the server and queues them for the client to retrieve.
    """
    if not _legacy_routes_enabled():
        return _legacy_route_deprecated_response('/source')

    auth_error = _validate_server_registration()
    if auth_error:
        return auth_error

    data = request.get_json()
    if not data or 'client_public_key' not in data or 'chat_history' not in data or 'cipherkey' not in data or 'iv' not in data:
        return jsonify({'error': 'Invalid request data'}), 400

    client_public_key = data['client_public_key']
    encrypted_chat_history = data['chat_history']
    encrypted_cipherkey = data['cipherkey']
    iv = data['iv']

    # Store the response in the client_responses dictionary
    with client_responses_lock:
        client_responses[client_public_key] = {
            'chat_history': encrypted_chat_history,
            'cipherkey': encrypted_cipherkey,
            'iv': iv
        }
    return jsonify({'message': 'Response received and queued for client'}), 200


@app.route('/stream/source', methods=['POST'])
def stream_source():
    """Accept streaming chunks emitted by compute nodes."""

    auth_error = _validate_server_registration()
    if auth_error:
        return auth_error

    data = request.get_json()
    if not data or 'session_id' not in data or 'chunk' not in data:
        return jsonify({'error': 'Invalid request data'}), 400

    session_id = data['session_id']
    chunk = data['chunk']
    final = bool(data.get('final', False))

    if not _append_stream_chunk(session_id, chunk, final=final):
        return jsonify({'error': 'Unknown stream session'}), 404

    return jsonify({'message': 'Chunk stored', 'final': final}), 200


@app.route('/retrieve', methods=['POST'])
def retrieve():
    """
    Endpoint for clients to retrieve responses queued by the /source endpoint.
    """
    if not _legacy_routes_enabled():
        return _legacy_route_deprecated_response('/retrieve')

    data = request.get_json()
    if not data or 'client_public_key' not in data:
        return jsonify({'error': 'Invalid request data'}), 400

    client_public_key = data['client_public_key']

    # Check if there's a response for the given client public key
    with client_responses_lock:
        response_data = client_responses.pop(client_public_key, None)
    if response_data is not None:
        return jsonify(response_data), 200
    return jsonify({'error': 'No response available for the given public key'}), 200


@app.route('/stream/retrieve', methods=['POST'])
def stream_retrieve():
    """Return queued streaming chunks for the requesting client."""

    data = request.get_json()
    if not data or 'client_public_key' not in data:
        return jsonify({'error': 'Invalid request data'}), 400

    client_public_key = data['client_public_key']
    popped = _pop_stream_chunks_for_client(client_public_key)
    if popped is None:
        return jsonify({'error': 'No active stream for the given public key'}), 200

    session_id, chunks, final = popped
    response_payload = {
        'stream': True,
        'session_id': session_id,
        'chunks': chunks,
    }
    if final:
        response_payload['final'] = True

    return jsonify(response_payload), 200


def serve(host: str, port: int) -> None:
    """Run the relay application using Werkzeug's production server."""

    server = make_server(host, port, app, threaded=True)
    ctx = app.app_context()
    ctx.push()

    shutdown_requested = threading.Event()
    shutdown_thread: threading.Thread | None = None

    def _shutdown_server_async() -> None:
        nonlocal shutdown_thread

        def _shutdown_server() -> None:
            try:
                server.shutdown()
            except Exception:  # pragma: no cover - defensive logging path
                LOGGER.exception("relay.shutdown.error")

        thread = threading.Thread(
            target=_shutdown_server,
            name="relay-server-shutdown",
            daemon=False,
        )
        thread.start()
        shutdown_thread = thread

    def _handle_signal(signum, _frame):
        if shutdown_requested.is_set():
            return
        shutdown_requested.set()
        _begin_draining_async(signum, _shutdown_server_async)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    LOGGER.info(
        "relay.startup",
        extra={
            "host": host,
            "port": port,
            "upstream": app.config.get("upstream_url"),
        },
    )

    try:
        server.serve_forever()
    finally:
        if shutdown_thread is not None:
            shutdown_thread.join(timeout=1.0)
        ctx.pop()
        LOGGER.info(
            "relay.shutdown",
            extra={"requested": shutdown_requested.is_set()},
        )


def main(argv: list[str] | None = None) -> None:
    args = parse_cli_args(argv)
    host = os.environ.get("RELAY_HOST") or args.host
    port_value = os.environ.get("RELAY_PORT") or str(args.port)
    try:
        port = int(port_value)
    except ValueError:
        LOGGER.warning("relay.invalid_port", extra={"port": port_value})
        port = args.port

    _configure_mock_mode(args.use_mock_llm)
    serve(host, port)


if __name__ == '__main__':  # pragma: no cover
    main()
