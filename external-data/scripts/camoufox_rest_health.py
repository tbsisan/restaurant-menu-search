"""Identify the official Camoufox REST backend before browser work begins."""
import requests
import os


def read_proxy_environment() -> dict | None:
    """Accept the current names and existing profile-resolver aliases."""
    values = {key:os.environ.get('CAMOUFOX_PROXY_'+key.upper(),
                                os.environ.get('CAMOFOX_PROXY_'+key.upper(),''))
              for key in ('host','port','username','password')}
    if not any(values.values()):
        return None
    return validate_proxy_settings(values)


def validate_proxy_settings(values: dict) -> dict:
    """Normalize either environment or explicitly supplied REST proxy settings."""
    values = dict(values)
    if not all(values.get(key) for key in ('host', 'port', 'username', 'password')):
        raise ValueError('Incomplete CAMOUFOX_PROXY_* configuration')
    try:
        if isinstance(values['port'], bool) or not isinstance(values['port'], (str, int)):
            raise ValueError('non-integer port')
        values['port'] = int(values['port'])
    except (ValueError, TypeError):
        raise ValueError('CAMOUFOX_PROXY_PORT must be an integer') from None
    if not 1 <= values['port'] <= 65535:
        raise ValueError('CAMOUFOX_PROXY_PORT is out of range')
    return values


def official_health(server: str) -> dict | None:
    try:
        response = requests.get(f'{server.rstrip("/")}/health', timeout=5)
        response.raise_for_status()
        data = response.json()
        if isinstance(data, dict) and data.get('backend') == 'official-camoufox':
            return data
    except (requests.RequestException, ValueError):
        pass
    return None


def is_official_backend(server: str) -> bool:
    return official_health(server) is not None
