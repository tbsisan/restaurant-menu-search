from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest


SCRIPTS = Path(__file__).resolve().parent
SPEC = importlib.util.spec_from_file_location("resolve_proxy_env", SCRIPTS / "resolve_proxy_env.py")
assert SPEC and SPEC.loader
resolver = importlib.util.module_from_spec(SPEC)
sys.modules["resolve_proxy_env"] = resolver
SPEC.loader.exec_module(resolver)


@pytest.fixture
def pool() -> dict:
    return {
        "providers": {
            "static": {
                "kind": "static",
                "auth": {"username_env": "STATIC_USER", "password_env": "STATIC_PASS"},
                "endpoints": [{"id": "static-1", "host": "192.0.2.10", "port": 8000, "label": "Test"}],
            },
            "residential": {
                "kind": "rotating_residential",
                "host": "p.example.test",
                "port": 80,
                "auth": {"username_template_env": "RES_TEMPLATE", "password_env": "RES_PASS"},
            },
        }
    }


def test_static_route_uses_shared_secret_references(pool: dict) -> None:
    values = resolver.resolve_route(pool, "static-1", {"STATIC_USER": "user", "STATIC_PASS": "pass"}, None)
    assert values["CAMOFOX_PROXY_HOST"] == "192.0.2.10"
    assert values["CAMOFOX_PROXY_PORT"] == "8000"
    assert values["CAMOFOX_PROXY_USERNAME"] == "user"
    assert values["CAMOFOX_PROXY_PASSWORD"] == "pass"
    assert "CAMOFOX_PROXY_SESSION_CODE" not in values


def test_residential_route_uses_one_supplied_code_without_rotation_claim(pool: dict) -> None:
    values = resolver.resolve_route(
        pool, "residential", {"RES_TEMPLATE": "account-city_detroit-{session_code}", "RES_PASS": "pass"}, "482917"
    )
    assert values["CAMOFOX_PROXY_USERNAME"] == "account-city_detroit-482917"
    assert values["CAMOFOX_PROXY_SESSION_CODE"] == "482917"
    assert values["CAMOFOX_PROXY_KIND"] == "rotating_residential"


def test_residential_code_must_be_six_digits() -> None:
    with pytest.raises(ValueError, match="exactly six digits"):
        resolver.six_digit_session_code("12")


def test_profile_map_links_a_camofox_profile_to_its_static_route(pool: dict) -> None:
    profile_map = {"profiles": [{"profile_id": "warm-dallas", "route_id": "static-1"}]}
    values = resolver.resolve_profile(
        pool, profile_map, "warm-dallas", {"STATIC_USER": "user", "STATIC_PASS": "pass"}
    )
    assert values["CAMOFOX_USER_ID"] == "warm-dallas"
    assert values["CAMOFOX_PROXY_HOST"] == "192.0.2.10"
    assert values["CAMOFOX_PROXY_ROUTE_ID"] == "static-1"


def test_profile_map_preserves_its_residential_session_code(pool: dict) -> None:
    profile_map = {"profiles": [{"profile_id": "warm-res", "route_id": "residential", "session_code": "482917"}]}
    values = resolver.resolve_profile(
        pool, profile_map, "warm-res", {"RES_TEMPLATE": "acct-{session_code}", "RES_PASS": "pass"}
    )
    assert values["CAMOFOX_USER_ID"] == "warm-res"
    assert values["CAMOFOX_PROXY_USERNAME"] == "acct-482917"


def test_persistent_residential_profile_cannot_silently_change_credentials(pool: dict) -> None:
    profile_map={'profiles':[{'profile_id':'persistent','route_id':'residential'}]}
    with pytest.raises(ValueError,match='requires a stored residential session_code'):
        resolver.resolve_profile(pool,profile_map,'persistent',{'RES_TEMPLATE':'acct-{session_code}','RES_PASS':'pass'})
