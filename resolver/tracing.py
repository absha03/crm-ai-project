"""Tracing with no required dependency, plus optional OpenTelemetry export.

Every span is always written as a JSON line (trace_id, span_id, parent_id, name, start/end, attributes).
When RESOLVER_OTEL is set (see otel.py), the same spans are also sent through the OpenTelemetry SDK to
Phoenix, Langfuse or any OTLP collector, and the JSONL then uses the OTel trace and span ids, so the
trace_id in an API response or audit line opens the same trace in the backend.

Callers only use `trace.span(name, **attributes)` and `trace.end(path)`.
Never put customer question or answer text in span attributes (policy.toml [data]).
"""
from __future__ import annotations

import json
import time
import uuid
from contextlib import contextmanager
from pathlib import Path

from . import otel


class Trace:
    def __init__(self, name: str, **attributes):
        self._tracer = otel.tracer()
        self.trace_id = uuid.uuid4().hex
        self.spans: list[dict] = []
        self._stack: list[tuple[str, object]] = []      # (span_id, otel span or None)
        self._root = self.span(name, **attributes)
        self._root.__enter__()

    def _start_otel(self, name: str, attributes: dict):
        from opentelemetry import trace as trace_api
        parent = self._stack[-1][1] if self._stack else None
        ctx = trace_api.set_span_in_context(parent) if parent is not None else None
        span = self._tracer.start_span(name, context=ctx, attributes={
            "openinference.span.kind": otel.SPAN_KIND.get(name, "CHAIN"),
            **{k: otel.attr_value(v) for k, v in attributes.items() if v is not None}})
        sc = span.get_span_context()
        if not self._stack:
            self.trace_id = format(sc.trace_id, "032x")
        return span, format(sc.span_id, "016x")

    @contextmanager
    def span(self, name: str, **attributes):
        o_span, span_id = (self._start_otel(name, attributes) if self._tracer else (None, uuid.uuid4().hex[:16]))
        span = {"trace_id": self.trace_id, "span_id": span_id,
                "parent_id": self._stack[-1][0] if self._stack else None, "name": name,
                "start_ms": time.time() * 1000, "attributes": dict(attributes)}
        self._stack.append((span_id, o_span))
        error = None
        try:
            yield span["attributes"]
        except BaseException as e:
            error = e
            span["error"] = type(e).__name__
            raise
        finally:
            self._stack.pop()
            span["end_ms"] = time.time() * 1000
            span["duration_ms"] = round(span["end_ms"] - span["start_ms"], 2)
            self.spans.append(span)
            if o_span is not None:
                self._end_otel(o_span, span["attributes"], error)

    @staticmethod
    def _end_otel(o_span, attributes: dict, error: BaseException | None) -> None:
        from opentelemetry.trace import Status, StatusCode
        for k, v in attributes.items():            # attributes set inside the block (counts, decision, risk)
            if v is not None:
                o_span.set_attribute(k, otel.attr_value(v))
        if error is not None:
            o_span.record_exception(error)
            o_span.set_status(Status(StatusCode.ERROR, type(error).__name__))
        o_span.end()

    def end(self, path: Path | None = None) -> list[dict]:
        if self._stack:
            self._root.__exit__(None, None, None)
        if path:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a") as f:
                for s in self.spans:
                    f.write(json.dumps(s) + "\n")
        return self.spans
