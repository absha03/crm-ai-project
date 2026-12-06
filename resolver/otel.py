"""Optional OpenTelemetry export. Off unless RESOLVER_OTEL is set; the JSONL spans are written either way.

    RESOLVER_OTEL=otlp      send spans over OTLP/HTTP (Phoenix, Langfuse, Jaeger, any OTel collector)
    RESOLVER_OTEL=console   print spans to stdout (quick local check)

The OTLP exporter reads the standard OTel variables, for example
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=http://localhost:6006/v1/traces      (Phoenix)
    OTEL_EXPORTER_OTLP_TRACES_ENDPOINT=https://cloud.langfuse.com/api/public/otel/v1/traces
    OTEL_EXPORTER_OTLP_HEADERS=Authorization=Basic <base64 of public_key:secret_key>   (Langfuse)

Needs `pip install -e ".[otel]"`. If RESOLVER_OTEL is set and the packages are missing, start-up fails
loudly instead of silently dropping traces.

Spans also carry an `openinference.span.kind` attribute so Phoenix shows retrieval, LLM, guardrail and
evaluator steps with the right icons; other backends just see an extra attribute.
"""
from __future__ import annotations

import os
import threading

SERVICE_NAME = "g3-support-resolver"

SPAN_KIND = {
    "resolve": "CHAIN", "eval_case": "CHAIN",
    "retrieve": "RETRIEVER",
    "generate": "LLM", "draft": "LLM", "rewrite": "LLM", "grade": "LLM", "stale_check": "LLM",
    "verify": "GUARDRAIL", "attribute": "GUARDRAIL", "claim_check": "GUARDRAIL", "decide": "GUARDRAIL",
    "judge": "EVALUATOR",
}

_lock = threading.Lock()
_tracer = None
_configured = False


def configure(exporter=None, mode: str | None = None, simple: bool = False):
    """Build a private TracerProvider (never the global one) and return its tracer.

    Tests pass an in-memory exporter with simple=True; normal use reads RESOLVER_OTEL.
    Returns None when tracing export is off.
    """
    global _tracer, _configured
    with _lock:
        mode = (mode if mode is not None else os.environ.get("RESOLVER_OTEL", "")).strip().lower()
        if exporter is None and mode in ("", "0", "off", "false", "none"):
            _tracer, _configured = None, True
            return None
        try:
            from opentelemetry.sdk.resources import Resource
            from opentelemetry.sdk.trace import TracerProvider
            from opentelemetry.sdk.trace.export import (BatchSpanProcessor, ConsoleSpanExporter,
                                                        SimpleSpanProcessor)
        except ImportError as e:
            raise RuntimeError('RESOLVER_OTEL is set but OpenTelemetry is not installed: pip install -e ".[otel]"') from e

        if exporter is None:
            if mode == "otlp":
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                exporter = OTLPSpanExporter()
            elif mode == "console":
                exporter = ConsoleSpanExporter()
            else:
                raise RuntimeError(f"RESOLVER_OTEL must be 'otlp', 'console' or unset, not {mode!r}")

        provider = TracerProvider(resource=Resource.create({"service.name": SERVICE_NAME}))
        provider.add_span_processor(SimpleSpanProcessor(exporter) if simple else BatchSpanProcessor(exporter))
        _tracer, _configured = provider.get_tracer("resolver"), True
        return _tracer


def tracer():
    """The tracer to use, or None when export is off. Configured once, on first use."""
    if not _configured:
        configure()
    return _tracer


def attr_value(v):
    """OTel attributes take str/bool/int/float or lists of one of those; anything else becomes a string."""
    if isinstance(v, (str, bool, int, float)):
        return v
    if isinstance(v, (list, tuple)) and all(isinstance(x, (str, bool, int, float)) for x in v):
        return list(v)
    return str(v)
