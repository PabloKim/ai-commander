"""Independent API agent identity and policy; no network or filesystem side effects.

An API model has a stable, path-safe ID derived from its provider and exact model ID.
Kilo remains a separate CLI gateway. Registration is not proof of successful login.
"""
from __future__ import annotations

import hashlib
import re

PREFIX = 'api_'
ID_RE = re.compile(r'^api_[a-f0-9]{24}$')
BUILTIN = ('claude', 'gpt', 'gemini', 'kilo')
DEFAULT_PARALLEL = 4
MAX_PARALLEL = 8


def parallel_limit(settings: dict) -> int:
    value = settings.get('_parallel_limit', DEFAULT_PARALLEL)
    return value if type(value) is int and 1 <= value <= MAX_PARALLEL else DEFAULT_PARALLEL


def api_id(provider: str, model: str) -> str:
    return PREFIX + hashlib.sha256((provider + '\0' + model).encode('utf-8')).hexdigest()[:24]


def is_api(member: str) -> bool:
    return isinstance(member, str) and ID_RE.fullmatch(member) is not None


def build(services: list[dict], allow_paid: bool = False) -> dict[str, dict]:
    """Build a registry from public provider metadata, without exposing keys or URLs."""
    result = {}
    for p in services:
        if not isinstance(p, dict):
            continue
        name = p.get('name')
        if not isinstance(name, str) or not name:
            continue
        provider = str(p.get('display_name') or name)
        models = p.get('models') if isinstance(p.get('models'), list) else []
        labels = p.get('model_names') if isinstance(p.get('model_names'), dict) else {}
        free = p.get('free_confirmed') is True
        ready = p.get('has_key') is True and (free or allow_paid)
        for model in models:
            if not isinstance(model, str) or not model:
                continue
            label = str(labels.get(model) or model)
            kind = p.get('route_kind')
            if kind == 'gateway':
                title = provider if len(models) == 1 else f'{provider} · {label}'
            elif kind == 'direct':
                title = label
            else:
                title = f'{provider} · {label}'
            member = api_id(name, model)
            result[member] = {'id': member, 'name': title, 'provider': name,
                              'provider_name': provider, 'model': model,
                              'model_id': f'custom/{name}/{model}', 'kind': 'api',
                              'ready': ready, 'free_confirmed': free,
                              'upper': ready and allow_paid, 'private': ready and allow_paid,
                              'hourly_limit': p.get('free_limit_per_hour')}
    return result


def catalog() -> dict[str, dict]:
    """Read the existing settings; fail closed if an optional provider is unavailable."""
    import candidates
    import providers
    try:
        return build(providers.listing(), candidates.paid_allowed())
    except (OSError, ValueError, TypeError):
        return {}


def allowed(registry: dict[str, dict], public: bool, upper: bool = False) -> tuple[str, ...]:
    return tuple(m for m, a in registry.items() if a['ready'] and
                 (a['upper'] if upper else (public or a['private'])))


def enabled(registry: dict[str, dict], settings: dict, blocked: dict | None = None) -> dict[str, bool]:
    """Existing registrations inherit the old shared toggle until individually configured."""
    legacy = bool((settings.get('kilo') or {}).get('enabled', True))
    blocked = blocked or {}
    return {m: bool(a['ready'] and (settings.get(m) or {}).get('enabled', legacy)
                    and m not in blocked) for m, a in registry.items()}


def seed_settings(settings: dict, registry: dict[str, dict], *, new: bool = False) -> dict:
    """Freeze inherited settings before a shared toggle changes; preserve explicit choices."""
    legacy = bool((settings.get('kilo') or {}).get('enabled', True))
    for member in registry:
        settings.setdefault(member, {}).setdefault('enabled', True if new else legacy)
    return settings


def model_for(member: str, registry: dict[str, dict], public: bool, upper: bool = False) -> str | None:
    """Never substitute another model for an explicitly assigned independent agent."""
    if member not in allowed(registry, public, upper):
        return None
    return registry[member]['model_id']
