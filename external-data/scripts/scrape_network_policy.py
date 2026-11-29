"""Shared fail-closed policy for full/bulk scraping on the home connection.

This module permits configured proxy routes only. Other non-home routes need
explicit user approval and a real verified adapter, not a bypass boolean.
Bounded discovery/spot inspection uses separate entry points; a full-menu
traversal remains a full capture even if its detail count is limited.
"""
from __future__ import annotations

import json
from pathlib import Path


def require_capture_proxy(proxy, operation='Full capture'):
    if hasattr(proxy, 'request_body'):
        proxy = proxy.request_body()
    valid = isinstance(proxy, dict) and all(proxy.get(k) for k in ('host', 'port', 'username', 'password'))
    try:
        valid = valid and not isinstance(proxy['port'], bool) and 1 <= int(proxy['port']) <= 65535
    except (ValueError, TypeError, KeyError):
        valid = False
    if not valid:
        raise RuntimeError(operation + ' requires a configured proxy; home/direct captures are disabled '
                           '(including inventory-only and limited-detail full-menu traversals)')
    return proxy


def require_resolved_route(values, operation='Harvest worker'):
    proxy = {name: values.get('CAMOUFOX_PROXY_' + name.upper(),
                              values.get('CAMOFOX_PROXY_' + name.upper(), ''))
             for name in ('host', 'port', 'username', 'password')}
    require_capture_proxy(proxy, operation)


def validate_dispatch_routes(args, profiles):
    """Validate mappings, endpoint definitions and credentials before dispatch.

    Read locally only. Never return/log credential values or infer approval
    from a profile name, route label, or the parent process's proxy variables.
    """
    from resolve_proxy_env import resolve_profile, load_export_file
    try:
        pool = json.loads(Path(args.pool).read_text())
        profile_map = json.loads(Path(args.profile_map).read_text())
        secrets = load_export_file(Path(args.secrets))
        if not profiles:
            raise ValueError('no profiles selected')
        for profile in profiles:
            values = resolve_profile(pool, profile_map, profile, secrets)
            require_resolved_route(values, 'Dispatch profile ' + profile)
    except (AttributeError, OSError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        # Resolver errors identify missing fields/configuration, never values.
        raise RuntimeError('Live dispatch refused: every selected profile needs a valid proxy route: ' + str(exc)) from exc


def verify_existing_capture_profile(client, args, operation):
    """Prove a resumed REST context's route before touching its existing menu.

    Opening a harmless probe with the same user/settings validates the REST
    context binding. The maintained client's open_tab verifies browser egress
    before navigation. Close only the probe, preserving the target tab.
    """
    require_capture_proxy(getattr(client, 'proxy', None), operation)
    probe = client.open_tab('https://icanhazip.com/', getattr(args, 'latitude', 42.197513),
                            getattr(args, 'longitude', -83.269677), getattr(args, 'timezone', 'America/Detroit'))
    client.close_tab(probe)


def block_unverified_capture(operation):
    raise RuntimeError(operation + ' has no verified proxy-capable adapter; full captures are disabled '
                       'until routing/egress verification is implemented. Do not use the home/direct connection.')
