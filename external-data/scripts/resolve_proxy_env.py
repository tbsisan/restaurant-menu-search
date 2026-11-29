#!/usr/bin/env python3
"""Resolve one named local proxy route into shell exports for a scraper job.

The shared pool lives under ~/Projects. Project profile assignments and secrets
live under external-data/raw-untracked/ and are never committed. This helper
manages no leases and predicts no proxy
rotation.  For a rotating residential route it merely creates (or accepts) a
six-digit session code so one job and any in-process recovery use the same
proxy username.

Examples:
    eval "$(python external-data/scripts/resolve_proxy_env.py webshare-static-02)"
    eval "$(python external-data/scripts/resolve_proxy_env.py --profile doordash-warmup-paloalto-20260910)"
    eval "$(python external-data/scripts/resolve_proxy_env.py webshare-residential-detroit)"
    eval "$(python external-data/scripts/resolve_proxy_env.py webshare-residential-detroit --session-code 482917)"
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import shlex
import sys
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[2]
DEFAULT_POOL = Path.home() / "Projects" / "proxy-pool.local.json"
DEFAULT_SECRETS = ROOT / "external-data" / "raw-untracked" / "proxy-secrets.env"
DEFAULT_PROFILE_MAP = ROOT / "external-data" / "raw-untracked" / "proxy-profile-map.local.json"


def load_export_file(path: Path) -> dict[str, str]:
    """Read the deliberately tiny ``export KEY=value`` subset we use locally."""
    values: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        raise ValueError(f"could not read secrets file {path}: {exc}") from exc
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        key, marker, value = line.partition("=")
        if not marker or not key.isidentifier():
            raise ValueError(f"invalid secrets-file line {number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[key] = value
    return values


def secret_value(name: str, local_secrets: dict[str, str]) -> str:
    value = os.environ.get(name) or local_secrets.get(name, "")
    if not value:
        raise ValueError(f"missing credential {name}; set it in the environment or secrets file")
    return value


def six_digit_session_code(value: str | None) -> str:
    if value is None:
        return str(secrets.randbelow(900_000) + 100_000)
    if len(value) != 6 or not value.isdigit():
        raise ValueError("--session-code must be exactly six digits")
    return value


def resolve_route(pool: dict[str, Any], route_id: str, local_secrets: dict[str, str], session_code: str | None) -> dict[str, str]:
    providers = pool.get("providers")
    if not isinstance(providers, dict):
        raise ValueError("proxy pool has no providers object")

    for provider_name, provider in providers.items():
        if not isinstance(provider, dict):
            continue
        for endpoint in provider.get("endpoints", []):
            if isinstance(endpoint, dict) and endpoint.get("id") == route_id:
                auth = provider.get("auth") or {}
                return {
                    "CAMOFOX_PROXY_HOST": str(endpoint["host"]),
                    "CAMOFOX_PROXY_PORT": str(endpoint["port"]),
                    "CAMOFOX_PROXY_USERNAME": secret_value(str(auth["username_env"]), local_secrets),
                    "CAMOFOX_PROXY_PASSWORD": secret_value(str(auth["password_env"]), local_secrets),
                    "CAMOFOX_PROXY_GEO_MODE": "proxy-locked",
                    "CAMOFOX_PROXY_ROUTE_ID": route_id,
                    "CAMOFOX_PROXY_KIND": str(provider.get("kind", "static")),
                    "CAMOFOX_PROXY_LABEL": str(endpoint.get("label", provider_name)),
                }

        if provider_name == route_id:
            if provider.get("kind") != "rotating_residential":
                raise ValueError(f"route {route_id} is not a supported rotating residential provider")
            auth = provider.get("auth") or {}
            code = six_digit_session_code(session_code)
            template = secret_value(str(auth["username_template_env"]), local_secrets)
            try:
                username = template.format(session_code=code)
            except (KeyError, ValueError) as exc:
                raise ValueError("residential username template must use {session_code}") from exc
            return {
                "CAMOFOX_PROXY_HOST": str(provider["host"]),
                "CAMOFOX_PROXY_PORT": str(provider["port"]),
                "CAMOFOX_PROXY_USERNAME": username,
                "CAMOFOX_PROXY_PASSWORD": secret_value(str(auth["password_env"]), local_secrets),
                "CAMOFOX_PROXY_GEO_MODE": "proxy-locked",
                "CAMOFOX_PROXY_ROUTE_ID": route_id,
                "CAMOFOX_PROXY_KIND": "rotating_residential",
                "CAMOFOX_PROXY_SESSION_CODE": code,
            }
    raise ValueError(f"unknown proxy route {route_id}")


def resolve_profile(
    pool: dict[str, Any],
    profile_map: dict[str, Any],
    profile_id: str,
    local_secrets: dict[str, str],
) -> dict[str, str]:
    """Resolve a persistent Camofox profile through its one assigned route."""
    profiles = profile_map.get("profiles")
    if not isinstance(profiles, list):
        raise ValueError("proxy profile map has no profiles array")
    for entry in profiles:
        if not isinstance(entry, dict) or entry.get("profile_id") != profile_id:
            continue
        route_id = entry.get("route_id")
        if not isinstance(route_id, str) or not route_id:
            raise ValueError(f"profile {profile_id} has no route_id")
        code = entry.get("session_code")
        if code is not None and not isinstance(code, str):
            raise ValueError(f"profile {profile_id} has an invalid session_code")
        provider=(pool.get('providers') or {}).get(route_id) or {}
        if provider.get('kind')=='rotating_residential' and code is None:
            raise ValueError(f"persistent profile {profile_id} requires a stored residential session_code")
        values = resolve_route(pool, route_id, local_secrets, code)
        values["CAMOFOX_USER_ID"] = profile_id
        return values
    raise ValueError(f"unknown Camofox profile {profile_id}")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    selector = parser.add_mutually_exclusive_group(required=True)
    selector.add_argument("route_id", nargs="?", help="static endpoint id or rotating-residential provider id")
    selector.add_argument("--profile", help="resolve a named Camofox profile through its assigned route")
    parser.add_argument("--session-code", help="reuse a particular six-digit residential session code")
    parser.add_argument("--pool", type=Path, default=DEFAULT_POOL)
    parser.add_argument("--secrets", type=Path, default=DEFAULT_SECRETS)
    parser.add_argument("--profile-map", type=Path, default=DEFAULT_PROFILE_MAP)
    args = parser.parse_args()
    try:
        pool = json.loads(args.pool.read_text(encoding="utf-8"))
        local_secrets = load_export_file(args.secrets)
        if args.profile:
            if args.session_code:
                raise ValueError("--session-code cannot override a mapped profile's stored code")
            profile_map = json.loads(args.profile_map.read_text(encoding="utf-8"))
            values = resolve_profile(pool, profile_map, args.profile, local_secrets)
        else:
            values = resolve_route(pool, args.route_id, local_secrets, args.session_code)
    except (OSError, json.JSONDecodeError, ValueError, KeyError) as exc:
        parser.error(str(exc))
    for key, value in values.items():
        print(f"export {key}={shlex.quote(value)}")


if __name__ == "__main__":
    main()
