"""MCP server over stdio (newline-delimited JSON-RPC 2.0), no SDK needed.

Exposes the resolver's tools to any MCP client (Claude Desktop, Claude Code, an agent framework):
  doc_search, ticket_search, resolve
The customer is fixed when the server starts, from RESOLVER_CUSTOMER_TOKEN. Tools have no customer
argument, so a model calling them cannot ask for another customer's data.

    RESOLVER_CUSTOMER_TOKEN=demo-acme python -m resolver mcp
"""
from __future__ import annotations

import json
import os
import sys

from .service import ApiError, Service

SERVER_INFO = {"name": "g3-support-resolver", "version": "0.1.0"}
SUPPORTED_VERSIONS = ("2025-06-18", "2025-03-26", "2024-11-05")


def _schema(props: dict, required: list[str]) -> dict:
    return {"type": "object", "properties": props, "required": required, "additionalProperties": False}


QUERY = {"query": {"type": "string", "description": "Search text"}, "k": {"type": "integer", "minimum": 1, "maximum": 10, "default": 5}}
TOOLS = [
    {"name": "doc_search", "description": "Search Pipewise CRM product documentation.", "inputSchema": _schema(QUERY, ["query"])},
    {"name": "ticket_search", "description": "Search resolved support tickets this customer may see (their own, plus redacted shared fixes).",
     "inputSchema": _schema(QUERY, ["query"])},
    {"name": "resolve", "description": "Answer a support question with citations, stale-doc flags and an answer/abstain/escalate decision.",
     "inputSchema": _schema({"question": {"type": "string"}, "approach": {"type": "string", "enum": ["A", "B"], "default": "B"}}, ["question"])},
]


class McpServer:
    def __init__(self, svc: Service, customer_id: str):
        self.svc, self.customer_id = svc, customer_id

    def call_tool(self, name: str, args: dict) -> dict:
        allowed = set(next((t for t in TOOLS if t["name"] == name), {"inputSchema": {"properties": {}}})["inputSchema"]["properties"])
        if name not in {t["name"] for t in TOOLS}:
            raise ApiError(404, f"unknown tool {name}")
        if set(args) - allowed:
            raise ApiError(400, f"unexpected arguments {sorted(set(args) - allowed)}; the customer is fixed by the server")
        if name == "doc_search":
            return {"results": self.svc.search(self.customer_id, args["query"], ("doc",), args.get("k", 5))}
        if name == "ticket_search":
            return {"results": self.svc.search(self.customer_id, args["query"], ("ticket", "account"), args.get("k", 5))}
        return self.svc.resolve(self.customer_id, args["question"], args.get("approach", "B"))

    def handle(self, msg: dict) -> dict | None:
        method, mid = msg.get("method"), msg.get("id")
        if mid is None:          # notification, e.g. notifications/initialized
            return None
        try:
            if method == "initialize":
                asked = (msg.get("params") or {}).get("protocolVersion")
                result = {"protocolVersion": asked if asked in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0],
                          "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO}
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": TOOLS}
            elif method == "tools/call":
                p = msg.get("params") or {}
                try:
                    payload = self.call_tool(p.get("name", ""), p.get("arguments") or {})
                    result = {"content": [{"type": "text", "text": json.dumps(payload)}], "isError": False}
                except (ApiError, KeyError) as e:
                    result = {"content": [{"type": "text", "text": getattr(e, "message", str(e))}], "isError": True}
            else:
                return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"method not found: {method}"}}
            return {"jsonrpc": "2.0", "id": mid, "result": result}
        except Exception as e:  # never crash the stdio loop
            return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32603, "message": str(e)}}


def main() -> None:
    svc = Service()
    customer = svc.store.customer_for_token(os.environ.get("RESOLVER_CUSTOMER_TOKEN"))
    if not customer:
        print("Set RESOLVER_CUSTOMER_TOKEN to a customer token (e.g. demo-acme).", file=sys.stderr)
        sys.exit(2)
    server = McpServer(svc, customer)
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            print(json.dumps({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}), flush=True)
            continue
        reply = server.handle(msg)
        if reply is not None:
            print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()
