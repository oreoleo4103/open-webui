"""Models exposed by the selected Open Terminal environment."""

import asyncio
import os
import time
from urllib.parse import urlencode

from open_webui.utils.agents.session import model_id
from open_webui.utils.machines import MissingMachineContext, get_machine_json

# OpenSHA patch: Open Terminal's /agents catalog spawns a throwaway agent process per call,
# which added seconds of dead silence to every send and every picker open. Serve the catalog
# from a short-lived cache keyed by (machine, provider); the TTL is the invalidation, so
# a stale entry self-heals in OPENSHA_AGENT_DISCOVERY_TTL seconds. The installed agent CLIs'
# catalogs do not vary by folder, and probing per cwd re-probed the same machine once per
# project every TTL (LK, 2026-12-29: /agents hit every few seconds) — so the probe runs in the
# machine's home and every chat folder shares one cached catalog.
_DISCOVERY_TTL = float(os.getenv('OPENSHA_AGENT_DISCOVERY_TTL', '120'))
_catalog_cache: dict[tuple[str, str], tuple[float, list]] = {}
_catalog_locks: dict[tuple[str, str], asyncio.Lock] = {}


def clear_discovery_cache():
    """Drop cached catalogs; called on an explicit model refresh."""
    _catalog_cache.clear()


def model_controls(model):
    controls = {}
    for key, label, values, value_key, label_key, default_key in (
        (
            'reasoning_effort',
            'Reasoning effort',
            'supportedReasoningEfforts',
            'reasoningEffort',
            'label',
            'defaultReasoningEffort',
        ),
        ('service_tier', 'Service tier', 'serviceTiers', 'id', 'name', 'defaultServiceTier'),
    ):
        options = {
            option[value_key]: {
                'label': option.get(label_key) or option[value_key],
                'params': {key: option[value_key]},
            }
            for option in model.get(values, [])
        }
        if options:
            controls[key] = {'label': label, 'options': options}
            if model.get(default_key) in options:
                controls[key]['default'] = model[default_key]
    return controls


async def get_models(request, user, metadata, *, provider=None, cwd=None):
    machine_id = metadata.get('machine_id')
    if not machine_id:
        return []
    try:
        # cwd is deliberately ignored: the catalog is machine-wide, not folder-specific, and
        # per-folder probing spawned one throwaway agent process per project every TTL.
        key = (machine_id, provider or '')
        fresh = _catalog_cache.get(key)
        if fresh and time.monotonic() - fresh[0] < _DISCOVERY_TTL:
            return fresh[1]
        # One fetch per key at a time, so parallel sends share one catalog instead of
        # each spawning its own throwaway agent process.
        async with _catalog_locks.setdefault(key, asyncio.Lock()):
            fresh = _catalog_cache.get(key)
            if fresh and time.monotonic() - fresh[0] < _DISCOVERY_TTL:
                return fresh[1]
            params = {'provider': provider} if provider else {}
            path = '/agents' + ('?' + urlencode(params) if params else '')
            catalog = await get_machine_json(request, user, metadata, path)
            models = _catalog_models(machine_id, catalog)
    except MissingMachineContext:
        return []
    # Empty catalogs (Open Terminal's 30 s failed-entry window) are NOT cached, so a send
    # during that window falls through to main.py's last-known-good entry instead of being
    # pinned to an empty catalog for the whole TTL.
    if models:
        _catalog_cache[key] = (time.monotonic(), models)
    return models


def _catalog_models(machine_id: str, catalog) -> list:
    if not catalog or catalog.get('protocol_version') != 1:
        return []
    models = [
        {
            'id': model_id({'machine_id': machine_id, 'provider': agent['id'], 'model': model['id']}),
            'name': f'{agent["id"]}/{model["id"]}',
            'owned_by': 'machine',
            'object': 'model',
            'agent': {'machine_id': machine_id, 'provider': agent['id'], 'model': model['id']},
            'info': {
                'params': {'model_controls': model_controls(model)},
                'meta': {
                    'capabilities': {
                        'vision': True,
                        'file_upload': True,
                        'web_search': False,
                        'image_generation': False,
                        'video_generation': False,
                        'code_interpreter': False,
                        'builtin_tools': False,
                    }
                },
            },
        }
        for agent in catalog.get('agents', [])
        if agent.get('available')
        for model in agent.get('models', [])
    ]
    return list({model['id']: model for model in models}.values())
