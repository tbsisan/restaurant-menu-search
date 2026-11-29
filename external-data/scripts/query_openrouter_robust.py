#!/usr/bin/env python3
"""OpenRouter prompt runner that persists raw bodies before response validation."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def slug(value: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", value).strip("_") or "unknown"


def text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            str(part.get("text") or part.get("content") or "")
            for part in content
            if isinstance(part, dict)
        ).strip()
    return ""


def post(payload: dict[str, Any], timeout: int) -> dict[str, Any]:
    key = os.environ.get("OPENROUTER_API_KEY")
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY is not set")
    request = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload).encode(),
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return json.loads(response.read().decode())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode(errors="replace")
        raise RuntimeError(f"HTTP {exc.code}: {raw}") from exc


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prompt-file", type=Path, required=True)
    parser.add_argument("--model", action="append", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--temperature", type=float, default=0)
    parser.add_argument("--max-tokens", type=int, default=5000)
    parser.add_argument("--timeout", type=int, default=300)
    args = parser.parse_args()

    prompt = args.prompt_file.read_text(encoding="utf-8")
    args.output_dir.mkdir(parents=True, exist_ok=True)
    for model in args.model:
        stem = slug(model)
        payload = {
            "model": model,
            "messages": [{"role": "user", "content": prompt}],
            "temperature": args.temperature,
            "max_tokens": args.max_tokens,
        }
        (args.output_dir / f"{stem}--request.json").write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
        started = dt.datetime.now(dt.timezone.utc).isoformat()
        try:
            raw = post(payload, args.timeout)
            (args.output_dir / f"{stem}--raw-response.json").write_text(json.dumps(raw, indent=2) + "\n", encoding="utf-8")
            message = (raw.get("choices") or [{}])[0].get("message") or {}
            text = text_content(message.get("content"))
            # Some OpenRouter providers emit their final answer only in the
            # reasoning field. Retain it as an explicit fallback rather than
            # reporting a completed request as empty.
            text_source = "content"
            if not text:
                text = text_content(message.get("reasoning"))
                text_source = "reasoning" if text else "none"
            status = "complete" if text else "response_without_text"
            if text:
                (args.output_dir / f"{stem}--response.txt").write_text(text + "\n", encoding="utf-8")
            metadata = {
                "status": status, "model": model, "started_at": started,
                "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                "usage": raw.get("usage", {}),
                "message_keys": sorted(message),
                "content_type": type(message.get("content")).__name__,
                "reasoning_type": type(message.get("reasoning")).__name__,
                "text_source": text_source,
            }
        except Exception as exc:
            metadata = {"status": "request_error", "model": model, "started_at": started,
                        "finished_at": dt.datetime.now(dt.timezone.utc).isoformat(), "error": str(exc)}
        (args.output_dir / f"{stem}--metadata.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
        print(f"{metadata['status']}: {model}", flush=True)


if __name__ == "__main__":
    main()
