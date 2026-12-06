"""OpenTelemetry export: span tree, ids that match the API response, no question text, real OTLP/HTTP POST."""
import importlib.util
import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer

from resolver import config, otel
from resolver.service import Service
from tests.helpers import TempPaths

HAS_OTEL = importlib.util.find_spec("opentelemetry") is not None and \
    importlib.util.find_spec("opentelemetry.sdk") is not None
QUESTION = "What is the maximum number of rows allowed in a CSV import file?"


@unittest.skipUnless(HAS_OTEL, 'needs pip install -e ".[otel]"')
class OtelSpanTest(TempPaths):
    def setUp(self):
        super().setUp()
        from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
        self.exporter = InMemorySpanExporter()
        otel.configure(self.exporter, simple=True)

    def tearDown(self):
        otel.configure(mode="off")
        super().tearDown()

    def test_resolve_exports_span_tree_matching_response_and_jsonl(self):
        out = Service().resolve("C002", QUESTION, "B")
        spans = self.exporter.get_finished_spans()
        by_name = {s.name: s for s in spans}
        for name in ("resolve", "retrieve", "grade", "stale_check", "draft", "verify", "decide"):
            self.assertIn(name, by_name)

        root = by_name["resolve"]
        self.assertIsNone(root.parent)
        self.assertEqual(format(root.context.trace_id, "032x"), out["trace_id"])       # response id opens the trace
        for s in spans:
            self.assertEqual(s.context.trace_id, root.context.trace_id)
            if s is not root:
                self.assertEqual(s.parent.span_id, root.context.span_id)

        self.assertEqual(by_name["retrieve"].attributes["openinference.span.kind"], "RETRIEVER")
        self.assertEqual(by_name["draft"].attributes["openinference.span.kind"], "LLM")
        self.assertEqual(by_name["decide"].attributes["decision"], out["decision"])   # set inside the block
        self.assertEqual(root.resource.attributes["service.name"], "g3-support-resolver")

        jsonl = [json.loads(line) for line in config.TRACE_PATH.read_text().splitlines()]
        self.assertEqual({s["trace_id"] for s in jsonl}, {out["trace_id"]})
        self.assertEqual({s["span_id"] for s in jsonl}, {format(s.context.span_id, "016x") for s in spans})

        for s in spans:
            for v in s.attributes.values():
                self.assertNotIn(QUESTION.lower(), str(v).lower())

    def test_exception_marks_span_as_error(self):
        from opentelemetry.trace import StatusCode
        from resolver.tracing import Trace
        t = Trace("resolve")
        with self.assertRaises(ValueError):
            with t.span("retrieve"):
                raise ValueError("boom")
        t.end()
        failed = [s for s in self.exporter.get_finished_spans() if s.name == "retrieve"][0]
        self.assertEqual(failed.status.status_code, StatusCode.ERROR)

    def test_unknown_mode_is_refused(self):
        with self.assertRaises(RuntimeError):
            otel.configure(mode="bogus")


@unittest.skipUnless(HAS_OTEL and importlib.util.find_spec("opentelemetry.exporter.otlp") is not None,
                     'needs pip install -e ".[otel]"')
class OtlpHttpExportTest(TempPaths):
    """Stands up a local HTTP endpoint and checks the OTLP exporter really POSTs the trace to it."""

    def setUp(self):
        super().setUp()
        received = self.received = []

        class Collector(BaseHTTPRequestHandler):
            def do_POST(self):
                body = self.rfile.read(int(self.headers["Content-Length"]))
                received.append((self.path, self.headers.get("Content-Type"), body))
                self.send_response(200)
                self.send_header("Content-Type", "application/x-protobuf")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Collector)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self._env = os.environ.get("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT")
        os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = f"http://127.0.0.1:{self.server.server_port}/v1/traces"
        otel.configure(mode="otlp", simple=True)

    def tearDown(self):
        otel.configure(mode="off")
        self.server.shutdown()
        self.server.server_close()
        if self._env is None:
            os.environ.pop("OTEL_EXPORTER_OTLP_TRACES_ENDPOINT", None)
        else:
            os.environ["OTEL_EXPORTER_OTLP_TRACES_ENDPOINT"] = self._env
        super().tearDown()

    def test_spans_are_posted_over_otlp_http_without_question_text(self):
        Service().resolve("C002", QUESTION, "B")
        self.assertTrue(self.received, "no OTLP request reached the collector")
        paths = {p for p, _, _ in self.received}
        self.assertEqual(paths, {"/v1/traces"})
        self.assertTrue(all(ct == "application/x-protobuf" for _, ct, _ in self.received))
        payload = b"".join(body for _, _, body in self.received)
        for marker in (b"g3-support-resolver", b"retrieve", b"verify", b"decide"):
            self.assertIn(marker, payload)
        self.assertNotIn(QUESTION.encode(), payload)


@unittest.skipIf(HAS_OTEL, "only meaningful when OpenTelemetry is not installed")
class OtelMissingTest(unittest.TestCase):
    def tearDown(self):
        otel.configure(mode="off")

    def test_asking_for_export_without_packages_fails_loudly(self):
        with self.assertRaises(RuntimeError):
            otel.configure(mode="otlp")


if __name__ == "__main__":
    unittest.main()
