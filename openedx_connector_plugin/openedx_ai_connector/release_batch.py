"""Bounded, read-only verification of published Library V2 components."""
from __future__ import annotations

import re


def batch_supported() -> bool:
    try:
        from openedx.core.djangoapps.content_libraries.api.libraries import library_component_usage_key
        return callable(library_component_usage_key)
    except ImportError:
        return False


def verify_batch(locator, problem_ids: list[str]) -> dict:
    from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components
    from openedx.core.djangoapps.content_libraries.api.libraries import library_component_usage_key

    library = str(locator)
    prefix = f'lb:{library[4:]}:problem:'
    if (not library.startswith('lib:') or not isinstance(problem_ids, list) or not 1 <= len(problem_ids) <= 25
            or not all(isinstance(key, str) and key.startswith(prefix)
                       and re.fullmatch(r'ai-[0-9a-f-]{36}', key[len(prefix):]) for key in problem_ids)
            or len(set(problem_ids)) != len(problem_ids)):
        raise ValueError('Invalid or duplicate release component keys')

    # The scoped Open edX API resolves the Library before returning the
    # queryset. Filtering by component_code avoids serializing unrelated
    # metadata and querying tag counts for every card in the Library.
    components = get_library_components(locator, block_types=['problem'])
    codes = [key[len(prefix):] for key in problem_ids]
    components = components.filter(component_code__in=codes)
    found = {}
    for component in components:
        key = str(library_component_usage_key(locator, component))
        if key not in problem_ids or key in found:
            raise ValueError('Ambiguous component identity')
        versions = component.versioning
        draft, live = versions.draft, versions.published
        draft_num = getattr(draft, 'version_num', None)
        live_num = getattr(live, 'version_num', None)
        clean = (live_num is not None and draft_num == live_num
                 and versions.has_unpublished_changes is False)
        found[key] = {
            'usage_key': key, 'problem_exists': True, 'published': live is not None,
            'has_unpublished_changes': not clean,
            'status': 'verified' if clean else 'published_with_pending_changes',
        }
    return {
        'ok': True, 'library_key': library,
        'results': [
            {'ok': True, 'library_key': library, 'library_exists': True, 'problem_id': key,
             **found.get(key, {'problem_exists': False, 'status': 'problem_missing'})}
            for key in problem_ids
        ],
    }
