"""Forward newline-delimited MCP requests over an authenticated loopback connection."""

from __future__ import annotations

import http.client
import json
import os
import sys
import threading
from urllib.parse import urlsplit

MAX_BODY = 2 * 1024 * 1024
MAX_CALLS = 4


def _post(port: int, path: str, data: dict, token: str = "", *, timeout: float) -> dict | None:
    # HTTPConnection avoids proxy lookup and credential-bearing redirects.
    connection = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
    try:
        headers = {"Content-Type": "application/json"}
        if token:
            headers["Authorization"] = "Bearer " + token
        body = json.dumps(data, ensure_ascii=False).encode("utf-8")
        connection.request("POST", path, body=body, headers=headers)
        response = connection.getresponse()
        if response.status == 204:
            return None
        if response.status != 200:
            raise ValueError("Bridge request failed")
        raw = response.read(MAX_BODY + 1)
        if len(raw) > MAX_BODY:
            raise ValueError("Bridge response too large")
        return json.loads(raw)
    finally:
        connection.close()


def main() -> None:
    output = threading.Lock()
    capacity = threading.BoundedSemaphore(MAX_CALLS)
    closed = threading.Event()
    token = ""
    try:
        address = urlsplit(os.environ.get("AGY_BRIDGE_URL", ""))
        if (
            address.scheme != "http"
            or address.hostname != "127.0.0.1"
            or address.port is None
            or address.netloc != f"127.0.0.1:{address.port}"
            or address.path not in ("", "/")
            or address.query
            or address.fragment
        ):
            raise ValueError("Invalid loopback endpoint")
        port = address.port
        handshake = _post(
            port,
            "/bridge/handshake",
            {
                "bootstrap_token": os.environ.pop("AGY_BRIDGE_BOOTSTRAP_TOKEN", ""),
            },
            timeout=5,
        )
        token = handshake["process_token"]
    except (ValueError, KeyError, TypeError, OSError, http.client.HTTPException):
        os.environ.pop("AGY_BRIDGE_BOOTSTRAP_TOKEN", None)

    def reply(payload: dict) -> None:
        encoded = json.dumps(payload, ensure_ascii=True, separators=(",", ":")).encode("ascii")
        with output:
            if not closed.is_set():
                sys.stdout.buffer.write(encoded + b"\n")
                sys.stdout.buffer.flush()

    def error(rid, code: int, message: str) -> None:
        reply({"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}})

    def forward(request: dict, worker: bool = False) -> None:
        try:
            if not token:
                raise ValueError("Bridge unavailable")
            result = _post(port, "/bridge/mcp", request, token, timeout=310 if worker else 5)
            if "id" in request and result is not None:
                reply(result)
        except (OSError, ValueError, http.client.HTTPException, RecursionError):
            if "id" in request:
                error(request["id"], -32603, "Bridge request failed")
        finally:
            if worker:
                capacity.release()

    try:
        while line := sys.stdin.buffer.readline(MAX_BODY + 1):
            if len(line) > MAX_BODY:
                # Drop the complete frame rather than parsing a trailing fragment as a request.
                while line and not line.endswith(b"\n"):
                    line = sys.stdin.buffer.readline(MAX_BODY + 1)
                error(None, -32600, "Request too large")
                continue
            try:
                request = json.loads(line)
            except (ValueError, RecursionError):
                error(None, -32700, "Parse error")
                continue
            if not isinstance(request, dict):
                error(None, -32600, "Invalid request")
            elif request.get("method") == "tools/call" and "id" in request:
                if capacity.acquire(blocking=False):
                    threading.Thread(target=forward, args=(request, True), daemon=True).start()
                else:
                    error(request["id"], -32000, "Too many concurrent tool calls")
            else:
                # Cancellation and lifecycle traffic have independent forwarding capacity.
                forward(request)
    finally:
        with output:
            closed.set()


if __name__ == "__main__":
    main()
