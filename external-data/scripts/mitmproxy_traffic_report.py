"""mitmproxy add-on that writes a compact browser-traffic benchmark report.

Run with, for example:
  .venv/bin/mitmdump -q -p 8081 -s external-data/scripts/mitmproxy_traffic_report.py \
    --set traffic_report=external-data/raw-untracked/traffic-benchmarks/example.json

The byte figures are application-layer estimates: HTTP request/response headers
plus raw (usually compressed) bodies.  TLS and TCP framing are not included.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
import json
from pathlib import Path
from urllib.parse import urlsplit

from mitmproxy import ctx, http


def header_bytes(headers: http.Headers, first_line: str) -> int:
    """Return the on-the-wire HTTP/1-style size estimate for a header block."""
    return len(first_line.encode("utf-8")) + sum(
        len(key.encode("utf-8")) + len(value.encode("utf-8")) + 4
        for key, value in headers.items(multi=True)
    ) + 2


def category(content_type: str, path: str) -> str:
    media_type = content_type.split(";", 1)[0].strip().lower()
    lowered_path = path.lower()
    if "graphql" in lowered_path or "json" in media_type:
        return "api_json"
    if media_type.startswith("image/"):
        return "images"
    if media_type.startswith(("audio/", "video/")):
        return "media"
    if "font" in media_type or lowered_path.endswith((".woff", ".woff2", ".ttf", ".otf")):
        return "fonts"
    if "javascript" in media_type or lowered_path.endswith((".js", ".mjs")):
        return "javascript"
    if media_type == "text/css" or lowered_path.endswith(".css"):
        return "css"
    if media_type in {"text/html", "application/xhtml+xml"}:
        return "documents"
    return "other"


class TrafficReport:
    def __init__(self) -> None:
        self.records: list[dict[str, object]] = []

    def load(self, loader) -> None:
        loader.add_option(
            "traffic_report",
            str,
            "",
            "Path to the traffic benchmark JSON report written when mitmproxy exits.",
        )

    def response(self, flow: http.HTTPFlow) -> None:
        request = flow.request
        response = flow.response
        parsed = urlsplit(request.pretty_url)
        request_body = len(request.raw_content or b"")
        response_body = len(response.raw_content or b"")
        request_headers = header_bytes(request.headers, f"{request.method} {request.path} HTTP/1.1\r\n")
        response_headers = header_bytes(
            response.headers,
            f"HTTP/{response.http_version} {response.status_code} {response.reason}\r\n",
        )
        content_type = response.headers.get("content-type", "")
        self.records.append(
            {
                "host": parsed.hostname or "",
                "path": parsed.path,
                "method": request.method,
                "status_code": response.status_code,
                "content_type": content_type,
                "category": category(content_type, parsed.path),
                "request_bytes": request_headers + request_body,
                "response_bytes": response_headers + response_body,
                "total_bytes": request_headers + request_body + response_headers + response_body,
            }
        )

    def done(self) -> None:
        destination = ctx.options.traffic_report
        if not destination:
            return
        totals: dict[str, dict[str, int]] = defaultdict(lambda: {"requests": 0, "request_bytes": 0, "response_bytes": 0, "total_bytes": 0})
        hosts: dict[str, dict[str, int]] = defaultdict(lambda: {"requests": 0, "request_bytes": 0, "response_bytes": 0, "total_bytes": 0})
        for record in self.records:
            for group, key in ((totals, str(record["category"])), (hosts, str(record["host"]))):
                group[key]["requests"] += 1
                for field in ("request_bytes", "response_bytes", "total_bytes"):
                    group[key][field] += int(record[field])
        report = {
            "generated_at": datetime.now(timezone.utc).isoformat(),
            "measurement": "HTTP bodies and headers; excludes TLS/TCP framing",
            "totals": {
                "requests": len(self.records),
                "request_bytes": sum(int(record["request_bytes"]) for record in self.records),
                "response_bytes": sum(int(record["response_bytes"]) for record in self.records),
                "total_bytes": sum(int(record["total_bytes"]) for record in self.records),
            },
            "by_category": dict(sorted(totals.items())),
            "by_host": dict(sorted(hosts.items())),
            "requests_detail": self.records,
        }
        path = Path(destination)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
        ctx.log.info(f"Wrote {len(self.records)} traffic records to {path}")


addons = [TrafficReport()]
