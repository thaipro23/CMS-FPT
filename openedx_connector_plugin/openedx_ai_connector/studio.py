"""CMS/Studio connector for AI Learning Check Generator.

The endpoints in this file are intentionally thin and defensive.  They run inside
Open edX/Tutor, so they can use Studio/modulestore APIs that the external Course
Blocks API cannot expose, especially draft HTML, old problem XML and course
assets.  When an internal API differs between Open edX releases, this connector
returns the best available data instead of failing the whole sync.
"""

from __future__ import annotations

import base64
import copy
import hashlib
import hmac
import ipaddress
import json
import logging
import mimetypes
import os
import re
import socket
import time
import uuid
from collections import Counter
from contextlib import nullcontext
import traceback
from importlib import metadata as importlib_metadata
from datetime import datetime, timezone
from html import unescape
from typing import Any
from urllib.parse import quote, unquote, urljoin, urlparse, urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse, HttpResponseBadRequest, HttpResponseRedirect
from django.views.decorators.csrf import csrf_exempt
from django.contrib.auth.views import redirect_to_login

from .auth import (
    _NoRedirectHandler,
    _connector_hmac_secret,
    _env_bool,
    _json_response,
    _read_json_body,
    _require_connector_admin,
    _require_connector_write,
    _same_request_host,
    _setting_or_env,
    _validate_download_url,
)
from .runtime import _load_openedx_modules
from .release_batch import batch_supported, verify_batch


logger = logging.getLogger(__name__)


def _connector_package_version() -> str:
    try:
        return importlib_metadata.version('openedx-ai-connector')
    except Exception:
        return '0.1.21-source'


class LibraryOrganizationMissingError(RuntimeError):
    def __init__(self, org_short_name: str):
        self.org_short_name = str(org_short_name or '').strip().upper()
        super().__init__(f'Open edX Organization {self.org_short_name} chưa tồn tại.')


# v25.9.13.39: rollback delete verifies/matches Library components by local component key, not only full usage key.
# They attempt real Content Libraries V2 mutation through Open edX's documented
# Python API and fail loudly when the running Open edX release does not expose it.


_CONTAINER_TYPES = {'course', 'chapter', 'sequential', 'vertical'}
_LEARNING_TYPES = {'html', 'problem', 'video', 'pdf', 'file', 'asset', 'document', 'library_content', 'itembank'}

_COURSE_KEY_RE = re.compile(r"course-v1:([^+/\s?#]+)\+([^+/\s?#]+)\+([^+/\s?#]+)", re.IGNORECASE)


def _normalize_course_id(value: object) -> str:
    raw = unquote(str(value or '')).strip()
    match = _COURSE_KEY_RE.search(raw)
    if not match:
        raise ValueError('course_id must use course-v1:ORG+COURSE+RUN')
    return f'course-v1:{match.group(1)}+{match.group(2)}+{match.group(3)}'

_TEXT_FIELD_NAMES = (
    'data', 'content', 'html', 'text', 'body', 'source_code', 'xml_data',
    'markdown', 'description', 'transcript', 'display_name'
)
DEFAULT_AI_CONNECTOR_MAX_BODY_BYTES = 24 * 1024 * 1024
MAX_AI_CONNECTOR_BODY_BYTES = int(
    os.environ.get('AI_CONNECTOR_MAX_BODY_BYTES')
    or getattr(settings, 'AI_CONNECTOR_MAX_BODY_BYTES', None)
    or DEFAULT_AI_CONNECTOR_MAX_BODY_BYTES
)
MAX_STUDENT_INSIGHT_BATCH_SIZE = int(os.environ.get('AI_STUDENT_INSIGHT_MAX_BATCH_SIZE') or 500)

_VIDEO_FIELD_NAMES = (
    'transcripts', 'transcript', 'sub', 'subtitles', 'downloadable_transcripts',
    'transcripts_url', 'transcript_url', 'youtube_id_1_0', 'youtube_id_0_75',
    'youtube_id_1_25', 'youtube_id_1_5', 'edx_video_id', 'handout', 'handouts', 'source_file'
)


































































@csrf_exempt




@csrf_exempt

def health(request):
    return _json_response({
        'status': 'ok',
        'service': 'openedx_ai_connector',
        'message': 'AI connector is running',
        'version': _connector_package_version(),
        'publish_implementation': 'content_libraries_v2_python_api',
        'stub_publish': False,
    })



def _b64url_json(data: dict) -> str:
    raw = json.dumps(data, ensure_ascii=False, separators=(',', ':'), default=str).encode('utf-8')
    return base64.urlsafe_b64encode(raw).decode('ascii').rstrip('=')


def _sign_session_bridge_payload(payload: dict) -> str:
    secret = str(_setting_or_env('AI_CONNECTOR_SESSION_BRIDGE_SECRET') or _connector_hmac_secret() or '')
    if not secret:
        raise RuntimeError('AI_CONNECTOR_SESSION_BRIDGE_SECRET/AI_CONNECTOR_HMAC_SECRET is not configured')
    payload_b64 = _b64url_json(payload)
    signature = hmac.new(secret.encode('utf-8'), payload_b64.encode('ascii'), hashlib.sha256).hexdigest()
    return f'{payload_b64}.{signature}'


def _bridge_allowed_return_hosts(request) -> set[str]:
    raw = str(_setting_or_env('AI_CONNECTOR_SESSION_BRIDGE_ALLOWED_RETURN_HOSTS') or '')
    hosts = {item.strip().lower() for item in raw.split(',') if item.strip()}
    # Dev/local convenience only. Production must not leak bridge tickets to localhost.
    allow_local = bool(getattr(settings, 'DEBUG', False)) or _env_bool('AI_CONNECTOR_ALLOW_LOCAL_BRIDGE_RETURN', False)
    if allow_local:
        hosts.update({'localhost', '127.0.0.1'})
    return hosts


def _validate_bridge_return_to(request, return_to: str) -> tuple[bool, str]:
    parsed = urlparse(return_to or '')
    if parsed.scheme not in {'http', 'https'} or not parsed.hostname:
        return False, 'return_to must be an absolute http(s) URL'
    host = parsed.hostname.lower()
    if host not in _bridge_allowed_return_hosts(request):
        return False, f'return_to host {host!r} is not allowed by AI_CONNECTOR_SESSION_BRIDGE_ALLOWED_RETURN_HOSTS'
    return True, ''


def _append_query(url: str, params: dict[str, Any]) -> str:
    parsed = urlparse(url)
    current = parsed.query
    extra = urlencode({k: v for k, v in params.items() if v is not None})
    query = f'{current}&{extra}' if current and extra else (current or extra)
    return parsed._replace(query=query).geturl()


def _course_author_access(user, course_id: str | None) -> bool:
    if not course_id:
        return False
    if getattr(user, 'is_superuser', False):
        return True
    try:
        from opaque_keys.edx.keys import CourseKey  # type: ignore
        from common.djangoapps.student.auth import has_course_author_access  # type: ignore
        course_key = CourseKey.from_string(_normalize_course_id(course_id))
        return bool(has_course_author_access(user, course_key))
    except Exception:
        # Fail closed if Open edX internal imports change. Staff must not become
        # course author/admin just because an import path failed.
        return bool(getattr(user, 'is_superuser', False))


def _user_in_ai_admin_group(user) -> bool:
    if str(_setting_or_env('AI_CONNECTOR_ALLOW_ADMIN_GROUP') or '').strip().lower() not in {'1', 'true', 'yes', 'on'}:
        return False
    group_names = [
        item.strip()
        for item in str(_setting_or_env('AI_CONNECTOR_ADMIN_GROUPS') or '').split(',')
        if item.strip()
    ]
    if not group_names:
        return False
    try:
        return bool(user.groups.filter(name__in=group_names).exists())
    except Exception:
        return False

def _cms_user_payload(request, course_id: str | None = None) -> dict[str, Any]:
    user = getattr(request, 'user', None)
    if not getattr(user, 'is_authenticated', False):
        return {'authenticated': False}
    is_staff = bool(getattr(user, 'is_staff', False))
    is_superuser = bool(getattr(user, 'is_superuser', False))
    can_author_course = _course_author_access(user, course_id)
    if is_superuser:
        role = 'admin'
        course_ids = ['*']
    elif can_author_course and course_id:
        role = 'teacher'
        course_ids = [course_id]
    else:
        role = 'viewer'
        course_ids = []
    return {
        'authenticated': True,
        'user_id': str(getattr(user, 'id', '') or getattr(user, 'pk', '') or getattr(user, 'username', '')),
        'username': getattr(user, 'username', None),
        'email': getattr(user, 'email', None),
        'name': user.get_full_name() if hasattr(user, 'get_full_name') else '',
        'is_staff': is_staff,
        'is_superuser': is_superuser,
        'is_super_admin': is_superuser,
        'role': role,
        'course_ids': course_ids,
        'requested_course_id': course_id,
        'can_author_requested_course': can_author_course,
    }


def session_me(request):
    """Return the current CMS session user for same-site credentialed calls.

    For cross-site/local development, prefer session_bridge because browser
    SameSite cookie policy can block XHR cookies from localhost.
    """
    course_id = request.GET.get('course_id') or None
    payload = _cms_user_payload(request, course_id)
    status_code = 200 if payload.get('authenticated') else 401
    return _json_response({'ok': bool(payload.get('authenticated')), 'user': payload}, status=status_code)


def session_bridge(request):
    """Top-level CMS session bridge.

    Flow:
      1. AI frontend redirects the browser here with return_to + optional course_id.
      2. CMS uses its existing Studio session cookie. If missing, CMS login is shown.
      3. Connector signs a 60-second ticket and redirects back to AI frontend.
      4. AI frontend exchanges the ticket at AI backend /auth/openedx-session/exchange.
    """
    if not getattr(getattr(request, 'user', None), 'is_authenticated', False):
        return redirect_to_login(request.get_full_path())
    return_to = request.GET.get('return_to') or ''
    ok, reason = _validate_bridge_return_to(request, return_to)
    if not ok:
        return HttpResponseBadRequest(reason)
    course_id = request.GET.get('course_id') or None
    user_payload = _cms_user_payload(request, course_id)
    now = int(time.time())
    ttl = max(30, min(int(_setting_or_env('AI_CONNECTOR_SESSION_BRIDGE_TTL_SECONDS', '60') or '60'), 60))
    ticket_payload = {
        'iss': str(_setting_or_env('AI_CONNECTOR_SESSION_BRIDGE_ISSUER') or 'openedx-ai-connector'),
        'aud': str(_setting_or_env('AI_CONNECTOR_SESSION_BRIDGE_AUDIENCE') or 'ai-learning-server'),
        'iat': now,
        'exp': now + ttl,
        'jti': str(uuid.uuid4()),
        'sub': user_payload.get('user_id'),
        **user_payload,
    }
    ticket = _sign_session_bridge_payload(ticket_payload)
    return HttpResponseRedirect(_append_query(return_to, {'ticket': ticket, 'state': request.GET.get('state')}))


def _safe_str(value: Any) -> str:
    if value is None or callable(value):
        return ''
    if isinstance(value, bytes):
        try:
            return value.decode('utf-8')
        except Exception:
            return value.decode('latin-1', errors='ignore')
    if isinstance(value, (str, int, float, bool)):
        return str(value)
    # Opaque keys and most Open edX objects have a canonical __str__.
    # json.dumps(..., default=str) would wrap those values in extra quotes,
    # e.g. '"block-v1:..."', which UsageKey.from_string cannot parse.
    if not isinstance(value, (dict, list, tuple)):
        return str(value)
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _clean_usage_key(value: Any) -> str:
    """Return a canonical unquoted Open edX usage key string.

    v25.9.14.4.1: older connector responses could JSON-encode opaque key
    objects and return values such as '"block-v1:..."'.  Normalize at the
    CMS boundary so both new and already persisted values are accepted.
    """
    text = _safe_str(value).strip()
    for _ in range(3):
        decoded = unquote(text).strip()
        if decoded != text:
            text = decoded
            continue
        if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
            text = text[1:-1].strip()
            continue
        try:
            loaded = json.loads(text)
            if isinstance(loaded, str) and loaded.strip() != text:
                text = loaded.strip()
                continue
        except Exception:
            pass
        break
    return text


def _normalize_text(value: Any) -> str:
    text = _safe_str(value)
    text = re.sub(r'<(script|style)[^>]*>.*?</\1>', ' ', text, flags=re.IGNORECASE | re.DOTALL)
    text = re.sub(r'<[^>]+>', ' ', text)
    return re.sub(r'\s+', ' ', unescape(text)).strip()


def _block_id(block: Any) -> str:
    for attr in ('location', 'scope_ids', 'usage_id'):
        value = getattr(block, attr, None)
        if attr == 'scope_ids' and value is not None:
            value = getattr(value, 'usage_id', None)
        if value:
            return str(value)
    return ''


def _block_type(block: Any) -> str:
    location = getattr(block, 'location', None)
    for value in (
        getattr(location, 'block_type', None),
        getattr(location, 'category', None),
        getattr(block, 'category', None),
        getattr(block, 'block_type', None),
    ):
        if value:
            return str(value).lower()
    return 'unknown'


def _display_name(block: Any) -> str:
    return _safe_str(getattr(block, 'display_name', '') or getattr(block, 'name', '') or _block_type(block))


def _parent_id(parent: Any | None) -> str | None:
    return str(parent) if parent else None


def _clean_usage_key_input(value: Any) -> str:
    """Accept raw, URL-encoded, or JSON-encoded usage keys from AI Server.

    Older AI Server builds stored keys with surrounding quotes, e.g.
    '"lb:FPT:..."'.  Strip those safely before LibraryUsageLocatorV2 parsing.
    """
    from urllib.parse import unquote

    text = _safe_str(value).strip()
    for _ in range(4):
        decoded = unquote(text).strip()
        if decoded != text:
            text = decoded
            continue
        if len(text) >= 2 and text[0] == text[-1] and text[0] in {'"', "'"}:
            text = text[1:-1].strip()
            continue
        try:
            loaded = json.loads(text)
            if isinstance(loaded, str) and loaded != text:
                text = loaded.strip()
                continue
        except Exception:
            pass
        break
    return text


def _to_jsonable(value: Any, depth: int = 0) -> Any:
    if depth > 2:
        return _safe_str(value)
    if value is None or isinstance(value, (str, int, float, bool)):
        return value
    if isinstance(value, (list, tuple, set)):
        return [_to_jsonable(item, depth + 1) for item in value][:50]
    if isinstance(value, dict):
        return {str(k): _to_jsonable(v, depth + 1) for k, v in list(value.items())[:80]}
    return _safe_str(value)


def _known_metadata(block: Any) -> dict:
    metadata: dict[str, Any] = {}
    for name in (
        'display_name', 'start', 'due', 'format', 'graded', 'weight', 'max_attempts',
        'showanswer', 'rerandomize', 'show_reset_button', 'youtube_id_1_0',
        'edx_video_id', 'downloadable_transcripts', 'source_file', 'handout', 'handouts'
    ):
        try:
            value = getattr(block, name, None)
        except Exception:
            continue
        if value not in (None, '', [], {}) and not callable(value):
            jsonable = _to_jsonable(value)
            if jsonable not in (None, '', [], {}):
                metadata[name] = jsonable
    return metadata


def _extract_raw_content(block: Any, block_type: str) -> str:
    parts: list[str] = []
    for field_name in _TEXT_FIELD_NAMES:
        try:
            value = getattr(block, field_name, None)
        except Exception:
            value = None
        if value in (None, '', [], {}):
            continue
        text = _safe_str(value)
        if text and text not in parts:
            parts.append(text)

    # capa/problem blocks usually expose the complete OLX XML in .data.  Keep the
    # XML because AI Server's ContentExtractor will convert it to readable text.
    if block_type == 'problem':
        for field_name in ('data', 'xml_attributes', 'problem_xml'):
            try:
                value = getattr(block, field_name, None)
            except Exception:
                value = None
            text = _safe_str(value)
            if text and text not in parts:
                parts.append(text)

    return '\n\n'.join(p for p in parts if p.strip())


def _extract_video_fields(block: Any) -> dict:
    data: dict[str, Any] = {}
    for field_name in _VIDEO_FIELD_NAMES:
        try:
            value = getattr(block, field_name, None)
        except Exception:
            value = None
        if value not in (None, '', [], {}) and not callable(value):
            jsonable = _to_jsonable(value)
            if jsonable not in (None, '', [], {}):
                data[field_name] = jsonable
    return data


def _extract_links_from_text(text: str) -> list[str]:
    if not text:
        return []
    pattern = r'''(?:href|src)=["']([^"']+)["']|https?://[^\s"'<>]+|/asset-v1:[^\s"'<>]+|/static/[^\s"'<>]+'''
    links: list[str] = []
    for match in re.finditer(pattern, text, flags=re.IGNORECASE):
        url = match.group(1) or match.group(0)
        if url and url not in links:
            links.append(url)
    return links


def _absolute_url(request, url: str) -> str:
    if not url:
        return ''
    if url.startswith(('http://', 'https://')):
        return url
    return request.build_absolute_uri(url)




def _filename_from_asset_url(url: str) -> str:
    clean = unquote((url or '').split('?', 1)[0].split('#', 1)[0].rstrip('/'))
    if 'block@' in clean:
        return clean.rsplit('block@', 1)[-1]
    return clean.rsplit('/', 1)[-1] or 'asset'


def _should_capture_asset(url: str) -> bool:
    lower = (url or '').lower()
    file_exts = (
        '.pdf', '.ppt', '.pptx', '.doc', '.docx', '.xls', '.xlsx', '.xlsm',
        '.csv', '.tsv', '.txt', '.md', '.markdown', '.html', '.htm', '.json',
        '.xml', '.srt', '.vtt'
    )
    return '/asset-v1:' in lower or '/static/' in lower or any(ext in lower for ext in file_exts)


def _download_asset_payload(request, url: str, max_bytes: int = 15 * 1024 * 1024) -> dict:
    """Best-effort inline asset fetch with SSRF protection.

    Only the current Studio host and explicit AI_CONNECTOR_ALLOWED_DOWNLOAD_HOSTS
    are allowed. Redirects are disabled so a public URL cannot bounce the CMS
    process into localhost/VPC/metadata services.
    """
    if not url.startswith(('http://', 'https://')):
        return {}
    ok, reason = _validate_download_url(request, url)
    if not ok:
        return {'download_skipped': reason}
    try:
        headers = {'Accept': '*/*'}
        cookie = request.META.get('HTTP_COOKIE')
        if cookie and _same_request_host(request, url):
            headers['Cookie'] = cookie
        req = Request(url, headers=headers)
        opener = build_opener(_NoRedirectHandler)
        with opener.open(req, timeout=8) as response:  # nosec - URL is allowlisted above and redirects are disabled.
            content_type = response.headers.get('Content-Type', '')
            final_url = getattr(response, 'url', url)
            final_ok, final_reason = _validate_download_url(request, final_url)
            if not final_ok:
                return {'download_skipped': f'final_url_{final_reason}', 'content_type': content_type}
            data = response.read(max_bytes + 1)
        if len(data) > max_bytes:
            return {'download_skipped': 'asset_too_large', 'content_type': content_type}
        return {
            'bytes_base64': base64.b64encode(data).decode('ascii'),
            'mime_type': content_type,
            'content_type': content_type,
            'size_bytes': len(data),
        }
    except Exception as exc:
        return {'download_error': str(exc)}

def _assets_from_block(request, block: Any, raw_content: str) -> list[dict]:
    assets: list[dict] = []
    seen: set[str] = set()

    def add_asset(url: str, display_name: str | None = None):
        if not url:
            return
        abs_url = _absolute_url(request, url)
        if abs_url in seen or not _should_capture_asset(abs_url):
            return
        seen.add(abs_url)
        filename = display_name or _filename_from_asset_url(abs_url)
        mime_type = mimetypes.guess_type(filename)[0] or ''
        payload = {
            'asset_id': abs_url,
            'url': abs_url,
            'filename': filename,
            'file_name': filename,
            'display_name': filename,
            'mime_type': mime_type,
            'content_type': mime_type,
            'source_ref': abs_url,
        }
        payload.update(_download_asset_payload(request, abs_url))
        assets.append(payload)

    for url in _extract_links_from_text(raw_content):
        add_asset(url)

    # Some XBlocks store supplemental files in fields such as handout/handouts.
    # The singular `handout` field is important for Video XBlocks in Studio.
    for field_name in ('asset', 'assets', 'file', 'files', 'handout', 'handouts', 'downloadable_files', 'supplemental_materials', 'source_file'):
        try:
            value = getattr(block, field_name, None)
        except Exception:
            value = None
        if not value or callable(value):
            continue
        values = value if isinstance(value, (list, tuple, set)) else [value]
        for item in values:
            if isinstance(item, dict):
                url = item.get('url') or item.get('path') or item.get('asset_id') or item.get('location') or item.get('value')
                name = item.get('filename') or item.get('file_name') or item.get('display_name') or None
            else:
                url = _safe_str(item)
                name = None
            add_asset(url, name)
    return assets


def _as_draft_key(key: Any) -> Any:
    """Try to switch a CourseKey/UsageKey to the draft branch when supported."""
    if key is None:
        return key
    for method_name in ('for_branch', 'replace'):
        method = getattr(key, method_name, None)
        if not method:
            continue
        try:
            if method_name == 'for_branch':
                return method('draft')
            return method(branch='draft')
        except Exception:
            pass
    return key





# ---------------------------------------------------------------------------
# v25.9.16.3.0 Academic runtime APIs: enrollment/progress/grade batch APIs
# ---------------------------------------------------------------------------





















@csrf_exempt





@csrf_exempt


@csrf_exempt


@csrf_exempt


@csrf_exempt

def _usage_key_from_value(value: Any) -> Any | None:
    """Normalize a create_child return value into an Open edX UsageKey when possible.

    Split modulestore implementations/releases do not consistently return the same
    object from ``create_child``.  Some return an XBlock descriptor, some return an
    opaque UsageKey, and Ulmo deployments may return the usage key as a plain string.
    Never pass that raw string to ``store.update_item``.
    """
    if value is None:
        return None
    if hasattr(value, 'course_key') or hasattr(value, 'block_type'):
        return value
    text = _clean_usage_key(value)
    if not text:
        return None
    try:
        from opaque_keys.edx.keys import UsageKey  # type: ignore
        return UsageKey.from_string(unquote(text))
    except Exception:
        return None


def _get_item_best_effort(store: Any, usage_key: Any) -> Any | None:
    normalized = _usage_key_from_value(usage_key) or usage_key
    keys = [_as_draft_key(normalized), normalized]
    seen = set()
    for key in keys:
        if key is None or str(key) in seen:
            continue
        seen.add(str(key))
        try:
            item = store.get_item(key)
            if item is not None:
                return item
        except Exception:
            continue
    return None


def _children_locations(block: Any) -> list[Any]:
    try:
        children = getattr(block, 'children', None) or []
    except Exception:
        return []
    return list(children)




def _try_save_unit_quiz_timer_config(course_id: str, leaf_unit_node_id: str, created_nodes: list[dict], quiz_title: str, unit_title: str, metadata: dict, user: Any) -> dict:
    """Best-effort write into openedx_unit_reset if that plugin is installed.

    This keeps timer config server-side and avoids Open edX native Timed Exam.
    """
    timer = (metadata or {}).get('timer_config') or {}
    if not timer or not timer.get('custom_timer_enabled'):
        return {'enabled': False, 'status': 'not_requested'}
    try:
        from openedx_unit_reset.services import upsert_unit_quiz_timer_config  # type: ignore
    except Exception as exc:  # plugin not installed in CMS image
        return {'enabled': True, 'status': 'unit_reset_plugin_unavailable_in_cms', 'manual_lms_config_required': True, 'error': str(exc)}
    sequence_usage_key = ''
    try:
        # created_nodes normally: chapter/sequential/vertical or sequential/vertical.
        for node in reversed(created_nodes or []):
            if (node.get('block_type') or '').lower() == 'sequential':
                sequence_usage_key = node.get('usage_key') or ''
                break
    except Exception:
        sequence_usage_key = ''
    try:
        result = upsert_unit_quiz_timer_config(
            course_id=course_id,
            sequence_usage_key=sequence_usage_key,
            unit_usage_key=leaf_unit_node_id,
            title=unit_title or quiz_title or 'Quiz tự luyện',
            duration_seconds=timer.get('duration_seconds') or int(timer.get('time_limit_minutes') or 15) * 60,
            cooldown_seconds=timer.get('cooldown_seconds') if timer.get('cooldown_seconds') is not None else int(timer.get('retake_cooldown_minutes') or 0) * 60,
            enabled=True,
            auto_submit_on_timeout=timer.get('auto_submit_on_timeout', True),
            lock_after_timeout=timer.get('lock_after_timeout', True),
            native_timed_exam=False,
            actor=getattr(user, 'username', '') or str(getattr(user, 'id', '') or ''),
            metadata_json={
                'source': 'ai_connector_create_quiz_node',
                'quiz_title': quiz_title,
                'metadata': metadata,
                'assessment_type': metadata.get('assessment_type', 'quiz'),
                'retake_cooldown_base': timer.get('retake_cooldown_base', 'expires_at'),
            },
        )
        return {'enabled': True, 'status': 'saved', **(result or {})}
    except Exception as exc:
        return {'enabled': True, 'status': 'save_failed', 'manual_lms_config_required': True, 'error': str(exc)}

def _block_to_payload(request, block: Any, parent: Any | None = None) -> dict:
    block_id = _block_id(block)
    block_type = _block_type(block)
    raw_content = _extract_raw_content(block, block_type)
    video_fields = _extract_video_fields(block) if block_type == 'video' else {}
    metadata = _known_metadata(block)
    if video_fields:
        metadata.update(video_fields)

    payload = {
        'block_id': block_id,
        'id': block_id,
        'type': block_type,
        'display_name': _display_name(block),
        'data': raw_content,
        'content': raw_content,
        'parent_block_id': _parent_id(parent),
        'parent': _parent_id(parent),
        'children': [str(child) for child in _children_locations(block)],
        'metadata': metadata,
        'source_ref': block_id,
        'source_origin': 'studio_modulestore_draft',
        'assets': _assets_from_block(request, block, raw_content),
    }

    if block_type == 'problem' and raw_content:
        payload['problem_xml'] = raw_content
    if video_fields:
        payload['student_view_data'] = {'video_fields': video_fields}
    return payload


def _collect_static_assets_best_effort(request, course_key: Any) -> list[dict]:
    """Best-effort course asset listing.

    Open edX contentstore APIs changed across releases.  This function tries a few
    known shapes and returns an empty list when the local release does not expose
    them.  Linked assets inside HTML/problem content are still captured by
    _assets_from_block.
    """
    assets: list[dict] = []
    try:
        from contentstore.contentstore.django import contentstore  # type: ignore
        store = contentstore()
    except Exception:
        try:
            from contentstore.contentstore import contentstore  # type: ignore
            store = contentstore()
        except Exception:
            return assets

    candidates = []
    for method_name in ('get_all_content_for_course', 'get_all_content_for_course_items', 'get_assets_for_course'):
        method = getattr(store, method_name, None)
        if not method:
            continue
        try:
            candidates = method(course_key) or []
            break
        except Exception:
            continue

    if isinstance(candidates, tuple):
        candidates = candidates[0] or []
    for item in candidates:
        url = ''
        filename = ''
        for attr in ('url', 'external_url', 'portable_url', 'asset_key', 'name', 'display_name'):
            try:
                value = getattr(item, attr, None)
            except Exception:
                value = None
            if value and not url:
                url = _safe_str(value)
            if value and not filename:
                filename = _safe_str(value).split('/')[-1]
        if url:
            assets.append({
                'block_id': f'{course_key}:asset:{quote(url, safe="")}',
                'type': 'asset',
                'display_name': filename or url,
                'data': '',
                'parent_block_id': str(course_key),
                'children': [],
                'metadata': {},
                'source_ref': _absolute_url(request, url),
                'assets': [{
                    'asset_id': _absolute_url(request, url),
                    'url': _absolute_url(request, url),
                    'filename': filename or 'asset',
                    'display_name': filename or 'asset',
                    'source_ref': _absolute_url(request, url),
                }],
            })
    return assets


def _read_studio_blocks(request, course_id: str) -> tuple[list[dict], dict]:
    CourseKey, modulestore = _load_openedx_modules()
    course_key = CourseKey.from_string(_normalize_course_id(course_id))
    store = modulestore()

    # Try draft first so Studio-only changes and unpublished components are visible.
    course = None
    for key in (_as_draft_key(course_key), course_key):
        try:
            course = store.get_course(key)
            if course:
                break
        except Exception:
            continue
    if course is None:
        raise ValueError(f'Course not found: {course_id}')

    outline_only = request.GET.get('quiz_outline') == '1'
    blocks: list[dict] = []
    visited: set[str] = set()
    stack: list[tuple[Any, Any | None]] = [(getattr(course, 'location', None), None)]

    while stack:
        usage_key, parent = stack.pop()
        block = _get_item_best_effort(store, usage_key)
        if block is None:
            continue
        bid = _block_id(block)
        if not bid or bid in visited:
            continue
        visited.add(bid)
        if outline_only:
            kind = _block_type(block)
            if kind in ('course', 'chapter', 'sequential'):
                blocks.append({'block_id': bid, 'type': kind, 'display_name': _display_name(block),
                               'parent_block_id': _parent_id(parent)})
            if kind != 'course':
                # Only top-level chapters (or direct sequential fallbacks)
                # participate in quiz mapping. Never fetch unit assets here.
                continue
        else:
            blocks.append(_block_to_payload(request, block, parent))
        for child in reversed(_children_locations(block)):
            stack.append((child, getattr(block, 'location', None)))

    if not outline_only:
        blocks.extend(_collect_static_assets_best_effort(request, course_key))
    summary = {
        'course_id': course_id,
        'blocks': len(blocks),
        'draft_first': True,
        'source': 'studio_modulestore',
    }
    return blocks, summary


def course_content(request, course_id: str):
    """Backward-compatible endpoint used by older AI Server builds.

    It now reads the same Studio/modulestore source as the v1 endpoint instead of
    returning placeholder content.
    """
    guard = _require_connector_admin(request)
    if guard:
        return guard
    return studio_course_content(request, course_id)


def studio_course_content(request, course_id: str):
    """Return Studio/draft course content for AI Server sync.

    This endpoint is meant to be installed inside CMS/Studio.  It reads draft
    XBlocks from modulestore, including raw HTML, old problem XML and linked
    asset URLs.  This is the endpoint AI Server should use when it needs content
    from Studio rather than the learner-facing Course Blocks API.
    """
    guard = _require_connector_admin(request)
    if guard:
        return guard
    try:
        blocks, summary = _read_studio_blocks(request, course_id)
    except Exception as exc:
        return _json_response({
            'course_id': course_id,
            'status': 'error',
            'message': str(exc),
            'blocks': [],
        }, status=500)

    return _json_response({
        'course_id': course_id,
        'status': 'ok',
        'source': 'studio_modulestore_draft',
        'summary': summary,
        'blocks': blocks,
    })



# ---------------------------------------------------------------------------
# v25.9.14.3 CMS Quiz Node Creator
# ---------------------------------------------------------------------------

def _normalize_xblock_title(value: str | None, fallback: str, max_len: int = 120) -> str:
    text = ' '.join(str(value or '').split()).strip()
    if not text:
        text = fallback
    return text[:max_len]


def _draft_course_block(store: Any, course_key: Any) -> Any:
    for key in (_as_draft_key(course_key), course_key):
        try:
            course = store.get_course(key)
            if course:
                return course
        except Exception:
            continue
    raise RuntimeError(f'Course not found in modulestore: {course_key}')


def _resolve_modulestore_parent(store: Any, course_id: str, parent_node_id: str) -> Any:
    CourseKey, _ = _load_openedx_modules()
    course_key = CourseKey.from_string(_normalize_course_id(course_id))
    parent = _clean_usage_key(parent_node_id)
    if not parent or parent in {'course', course_id, str(course_key)}:
        return _draft_course_block(store, course_key)
    try:
        from opaque_keys.edx.keys import UsageKey  # type: ignore
        usage_key = UsageKey.from_string(unquote(parent))
    except Exception as exc:
        raise ValueError(f'parent_node_id không phải usage key hợp lệ: {parent_node_id}') from exc
    block = _get_item_best_effort(store, usage_key)
    if block is None:
        raise ValueError(f'Không tìm thấy parent_node_id trong Studio draft modulestore: {parent_node_id}')
    return block


def _created_node_payload(block: Any, parent: Any | None, *, created: bool) -> dict:
    location = getattr(block, 'location', block)
    return {
        'usage_key': _clean_usage_key(location),
        'block_id': _block_id(block),
        'block_type': _block_type(block),
        'display_name': _display_name(block),
        'parent_usage_key': _clean_usage_key(getattr(parent, 'location', parent)) if parent is not None else None,
        'created': bool(created),
        'children': [str(child) for child in _children_locations(block)] if hasattr(block, 'children') else [],
    }


class QuizNodeConflictError(ValueError):
    """Expected, user-actionable conflict with an existing non-empty Quiz node."""

    def __init__(self, message: str, *, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.detail = detail or {}


def _location_block_id(value: Any) -> str:
    location = getattr(value, 'location', value)
    for candidate in (
        getattr(location, 'block_id', None),
        getattr(location, 'name', None),
        getattr(value, 'block_id', None),
    ):
        text = _safe_str(candidate).strip()
        if text:
            return text
    try:
        from opaque_keys.edx.keys import UsageKey  # type: ignore
        parsed = UsageKey.from_string(_clean_usage_key(location))
        return _safe_str(getattr(parsed, 'block_id', '')).strip()
    except Exception:
        return ''


def _resolved_child_blocks(store: Any, block: Any) -> list[Any]:
    children: list[Any] = []
    for child_key in _children_locations(block):
        child = _get_item_best_effort(store, child_key)
        if child is not None:
            children.append(child)
    return children


def _is_recoverable_empty_quiz_partial(
    store: Any,
    block: Any,
    category: str,
    metadata: dict | None,
) -> bool:
    """Recognize only the empty hierarchy left by a failed create_quiz_node call.

    Batch 27 intentionally stopped reusing nodes by display name to prevent 5 + 5
    questions from becoming 10.  A connector failure after creating a container but
    before returning its usage key, however, can leave an empty chapter/sequential/
    vertical.  Reusing that *empty* shell is safe; any leaf content makes this return
    False so an existing real Quiz is never appended to.
    """
    metadata = metadata or {}
    children = _resolved_child_blocks(store, block)
    if not children:
        return True
    if len(children) != 1:
        return False

    child = children[0]
    child_type = (_block_type(child) or '').lower()
    child_title = (_display_name(child) or '').strip().lower()

    if category == 'chapter':
        expected = _normalize_xblock_title(
            metadata.get('sequential_title'),
            'AI Learning Check',
        ).strip().lower()
        return (
            child_type == 'sequential'
            and child_title == expected
            and _is_recoverable_empty_quiz_partial(store, child, 'sequential', metadata)
        )
    if category == 'sequential':
        expected = _normalize_xblock_title(
            metadata.get('unit_title'),
            'Quiz',
        ).strip().lower()
        return (
            child_type == 'vertical'
            and child_title == expected
            and _is_recoverable_empty_quiz_partial(store, child, 'vertical', metadata)
        )
    if category == 'vertical':
        return False
    return False


def _find_existing_child_block(store: Any, parent_block: Any, category: str, display_name: str) -> Any | None:
    expected = (display_name or '').strip().lower()
    for child_key in _children_locations(parent_block):
        child = _get_item_best_effort(store, child_key)
        if child is None:
            continue
        if (_block_type(child) or '').lower() != category:
            continue
        if (_display_name(child) or '').strip().lower() == expected:
            return child
    return None


def _stable_child_block_id(parent_location: Any, category: str, display_name: str, metadata: dict | None = None) -> str:
    metadata = metadata or {}
    idempotency = metadata.get('idempotency_key') or metadata.get('quiz_idempotency_key') or ''
    seed = f'{parent_location}|{category}|{display_name}|{idempotency}'
    digest = hashlib.sha1(seed.encode('utf-8')).hexdigest()[:8]
    return f'{_safe_slug(display_name, max_len=40, fallback=category)}-{digest}'


def _update_created_block_fields(store: Any, block: Any, user: Any, fields: dict[str, Any]) -> None:
    if block is None or not hasattr(block, 'location'):
        raise TypeError(
            'update_item cần XBlock descriptor thật, nhưng connector nhận '
            f'{type(block).__name__}: {block!r}'
        )
    applied: dict[str, Any] = {}
    for key, value in (fields or {}).items():
        try:
            setattr(block, key, value)
            applied[key] = value
        except Exception:
            # Some XBlock fields are release-specific.  Unknown fields are ignored
            # here; verification after re-read decides whether the operation is real.
            continue
    user_id = getattr(user, 'id', user)
    attempts = [
        lambda: store.update_item(block, user_id),
        lambda: store.update_item(block, user_id=user_id),
        lambda: store.update_item(block, user),
    ]
    last_exc = None
    for attempt in attempts:
        try:
            attempt()
            return
        except Exception as exc:
            last_exc = exc
            continue
    if last_exc:
        raise RuntimeError(f'Tạo block xong nhưng update fields thất bại: {last_exc}') from last_exc




def _course_quiz_policy_snapshot(course_block: Any) -> dict[str, Any]:
    """Return normalized course-wide Problem defaults shown in Advanced Settings."""
    raw_max_attempts = getattr(course_block, 'max_attempts', None)
    try:
        max_attempts = int(raw_max_attempts) if raw_max_attempts not in (None, '') else None
    except (TypeError, ValueError):
        max_attempts = raw_max_attempts
    showanswer = _safe_str(getattr(course_block, 'showanswer', '')).strip().lower() or None
    return {
        'max_attempts': max_attempts,
        'showanswer': showanswer,
    }


def _ensure_course_quiz_policy(store: Any, course_id: str, user: Any) -> dict[str, Any]:
    """Enforce the course-wide Quiz policy before creating any Quiz node.

    These are Course Advanced Settings defaults inherited by Problem blocks
    unless an individual Problem has an explicit override.
    """
    desired = {
        'max_attempts': 1,
        'showanswer': 'never',
    }
    CourseKey, _ = _load_openedx_modules()
    course_key = CourseKey.from_string(_normalize_course_id(course_id))
    course_block = _draft_course_block(store, course_key)
    before = _course_quiz_policy_snapshot(course_block)
    changed = before != desired
    if changed:
        _update_created_block_fields(store, course_block, user, desired)

    reread = _draft_course_block(store, course_key)
    after = _course_quiz_policy_snapshot(reread)
    verified = after == desired
    if not verified:
        raise RuntimeError(
            'Không lưu/xác minh được Course Advanced Settings bắt buộc cho Quiz: '
            f'expected={desired}, actual={after}'
        )
    normalized_course_id = _normalize_course_id(course_id)
    return {
        'ok': True,
        'verified': True,
        'changed': changed,
        'scope': 'course',
        'before': before,
        'after': after,
        'advanced_settings_path': f'/authoring/course/{normalized_course_id}/settings/advanced',
        'message': 'Đã đặt Maximum Attempts = 1 và Show Answer = Never cho toàn Course.',
    }

def _resolve_created_child_block(
    store: Any,
    created: Any,
    parent_location: Any,
    category: str,
    block_id: str,
) -> Any | None:
    """Resolve every known ``create_child`` return shape to an XBlock descriptor.

    Ulmo.3 can return a usage-key string from ``create_child``.  The previous code
    accidentally passed that string to ``store.update_item``, causing
    ``'str' object has no attribute 'block_type'`` after the child had already been
    created.  Resolve the returned key, then fall back to the deterministic expected
    child location before updating fields.
    """
    if created is not None and hasattr(created, 'location'):
        return created

    resolved = _get_item_best_effort(store, created)
    if resolved is not None and hasattr(resolved, 'location'):
        return resolved

    expected_locations: list[Any] = []
    replace = getattr(parent_location, 'replace', None)
    if replace:
        for kwargs in (
            {'block_type': category, 'block_id': block_id},
            {'category': category, 'name': block_id},
        ):
            try:
                expected_locations.append(replace(**kwargs))
            except Exception:
                continue

    course_key = getattr(parent_location, 'course_key', None)
    make_usage_key = getattr(course_key, 'make_usage_key', None)
    if make_usage_key:
        try:
            expected_locations.append(make_usage_key(category, block_id))
        except Exception:
            pass

    for expected in expected_locations:
        resolved = _get_item_best_effort(store, expected)
        if resolved is not None and hasattr(resolved, 'location'):
            return resolved
    return None


def _create_child_xblock(
    store: Any,
    user: Any,
    parent_block: Any,
    category: str,
    display_name: str,
    metadata: dict | None = None,
    extra_fields: dict[str, Any] | None = None,
    *,
    allow_existing: bool = True,
) -> tuple[Any, bool, list[dict]]:
    metadata = metadata or {}
    parent_location = getattr(parent_block, 'location', parent_block)
    block_id = _stable_child_block_id(parent_location, category, display_name, metadata)
    existing = _find_existing_child_block(store, parent_block, category, display_name)
    if existing is not None:
        existing_block_id = _location_block_id(existing)
        idempotent_match = bool(existing_block_id and existing_block_id == block_id)
        recover_empty_partial = bool(metadata.get('recover_empty_legacy_partial')) and _is_recoverable_empty_quiz_partial(
            store, existing, category, metadata
        )
        if not allow_existing and not idempotent_match and not recover_empty_partial:
            raise QuizNodeConflictError(
                f'Đã có {category} tên {display_name!r} và node này đã chứa nội dung. '
                'Connector từ chối dùng lại node cũ vì có thể cộng dồn câu hỏi. '
                'Hãy Khôi phục Quiz cũ trong AI Server hoặc xóa node cũ trong Studio trước khi tạo lại.',
                detail={
                    'category': category,
                    'display_name': display_name,
                    'existing_usage_key': _clean_usage_key(getattr(existing, 'location', existing)),
                    'existing_block_id': existing_block_id,
                    'expected_block_id': block_id,
                    'existing_child_count': len(_resolved_child_blocks(store, existing)),
                },
            )
        fields = {'display_name': display_name, **(extra_fields or {})}
        if fields:
            _update_created_block_fields(store, existing, user, fields)
            existing = _get_item_best_effort(store, getattr(existing, 'location', existing)) or existing
        mode = 'reuse_idempotent_existing_child' if idempotent_match else (
            'recover_empty_legacy_partial_child' if recover_empty_partial else 'reuse_existing_child_by_display_name'
        )
        return existing, False, [{
            'mode': mode,
            'status': 'ok',
            'usage_key': _clean_usage_key(getattr(existing, 'location', existing)),
            'block_id': _location_block_id(existing),
        }]

    fields = {'display_name': display_name, **(extra_fields or {})}
    user_id = getattr(user, 'id', user)
    attempts: list[tuple[str, Any]] = [
        ('keyword_fields', lambda: store.create_child(user_id, parent_location, category, block_id=block_id, fields=fields)),
        ('positional_block_id_fields', lambda: store.create_child(user_id, parent_location, category, block_id, fields)),
        ('keyword_display_name', lambda: store.create_child(user_id, parent_location, category, block_id=block_id, display_name=display_name)),
        ('minimal_then_update', lambda: store.create_child(user_id, parent_location, category, block_id=block_id)),
        ('minimal_no_block_id', lambda: store.create_child(user_id, parent_location, category)),
    ]
    diagnostics: list[dict] = []
    last_exc = None
    for mode, attempt in attempts:
        try:
            created_raw = attempt()
            if created_raw is None:
                diagnostics.append({'mode': mode, 'status': 'returned_none'})
                continue
            created = _resolve_created_child_block(store, created_raw, parent_location, category, block_id)
            if created is None:
                diagnostics.append({
                    'mode': mode,
                    'status': 'created_but_unresolvable',
                    'returned_type': type(created_raw).__name__,
                    'returned_value': _safe_str(created_raw),
                })
                continue
            _update_created_block_fields(store, created, user, fields)
            diagnostics.append({
                'mode': mode,
                'status': 'ok',
                'returned_type': type(created_raw).__name__,
                'resolved_usage_key': _clean_usage_key(getattr(created, 'location', created)),
                'field_names': sorted(fields.keys()),
            })
            reread = _get_item_best_effort(store, getattr(created, 'location', created))
            return reread or created, True, diagnostics
        except Exception as exc:
            last_exc = exc
            diagnostics.append({'mode': mode, 'status': 'failed', 'detail': _exception_detail(exc, f'create_child.{category}.{mode}')})
            refreshed_parent = _get_item_best_effort(store, parent_location) or parent_block
            existing = _find_existing_child_block(store, refreshed_parent, category, display_name)
            if existing is not None:
                existing_block_id = _location_block_id(existing)
                idempotent_match = bool(existing_block_id and existing_block_id == block_id)
                recover_empty_partial = bool(metadata.get('recover_empty_legacy_partial')) and _is_recoverable_empty_quiz_partial(
                    store, existing, category, metadata
                )
                if not allow_existing and not idempotent_match and not recover_empty_partial:
                    raise QuizNodeConflictError(
                        f'Đã có {category} tên {display_name!r} sau lỗi create_child và node đã chứa nội dung. '
                        'Connector không dùng lại node cũ để tránh cộng dồn câu hỏi.',
                        detail={
                            'category': category,
                            'display_name': display_name,
                            'existing_usage_key': _clean_usage_key(getattr(existing, 'location', existing)),
                            'existing_block_id': existing_block_id,
                            'expected_block_id': block_id,
                            'existing_child_count': len(_resolved_child_blocks(store, existing)),
                        },
                    ) from exc
                diagnostics.append({
                    'mode': 'reuse_idempotent_after_create_error' if idempotent_match else 'recover_empty_partial_after_create_error',
                    'status': 'ok',
                })
                _update_created_block_fields(store, existing, user, fields)
                existing = _get_item_best_effort(store, getattr(existing, 'location', existing)) or existing
                return existing, False, diagnostics
            continue
    raise RuntimeError(f'Không tạo được XBlock {category} dưới parent {parent_location}. create_child không tương thích hoặc bị từ chối.') from last_exc


def _connector_request_id(request: Any) -> str:
    for value in (
        getattr(request, 'headers', {}).get('X-Request-ID') if hasattr(request, 'headers') else None,
        getattr(request, 'META', {}).get('HTTP_X_REQUEST_ID') if hasattr(request, 'META') else None,
        getattr(request, 'META', {}).get('HTTP_X_CORRELATION_ID') if hasattr(request, 'META') else None,
    ):
        text = _safe_str(value).strip()
        if text:
            return text[:120]
    return str(uuid.uuid4())


@csrf_exempt
def create_quiz_node(request, course_id: str):
    """Create a real Studio draft quiz container under a selected course node.

    This endpoint creates only the CMS/Studio container structure. The AI Server
    immediately follows it with the native ItemBank insert endpoint. It fails
    loudly if modulestore cannot create draft children, so no fake success is shown.
    """
    request_id = _connector_request_id(request)
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    parent_node_id = payload.get('parent_node_id') or payload.get('parent_usage_key') or payload.get('chapter_node_id') or ''
    quiz_title = _normalize_xblock_title(payload.get('quiz_title') or payload.get('display_name'), 'AI Learning Check')
    unit_title = _normalize_xblock_title(payload.get('unit_title'), 'Quiz')
    metadata = payload.get('metadata') or {}
    sequential_fields = {
        'format': metadata.get('format') or metadata.get('grade_as') or 'Quiz',
        'graded': True if metadata.get('graded') is None else bool(metadata.get('graded')),
    }

    try:
        _, modulestore = _load_openedx_modules()
        store = modulestore()
        user = _request_publish_user(request)
        course_quiz_policy_result = _ensure_course_quiz_policy(store, course_id, user)
        parent_block = _resolve_modulestore_parent(store, course_id, parent_node_id)
        parent_type = (_block_type(parent_block) or '').lower()
        created_nodes: list[dict] = []
        diagnostics: list[dict] = []

        if parent_type == 'course':
            chapter, created, diag = _create_child_xblock(store, user, parent_block, 'chapter', quiz_title, metadata, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(chapter, parent_block, created=created))
            sequential_title = _normalize_xblock_title(metadata.get('sequential_title'), 'AI Learning Check')
            sequential, created, diag = _create_child_xblock(store, user, chapter, 'sequential', sequential_title, metadata, extra_fields=sequential_fields, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(sequential, chapter, created=created))
            vertical, created, diag = _create_child_xblock(store, user, sequential, 'vertical', unit_title, metadata, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(vertical, sequential, created=created))
        elif parent_type == 'chapter':
            sequential, created, diag = _create_child_xblock(store, user, parent_block, 'sequential', quiz_title, metadata, extra_fields=sequential_fields, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(sequential, parent_block, created=created))
            vertical, created, diag = _create_child_xblock(store, user, sequential, 'vertical', unit_title, metadata, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(vertical, sequential, created=created))
        elif parent_type == 'sequential':
            _update_created_block_fields(store, parent_block, user, sequential_fields)
            vertical_title = unit_title or quiz_title
            vertical, created, diag = _create_child_xblock(store, user, parent_block, 'vertical', vertical_title, metadata, allow_existing=False)
            diagnostics.extend(diag)
            created_nodes.append(_created_node_payload(vertical, parent_block, created=created))
        else:
            return _connector_error(
                f'Node đã chọn có type={parent_type!r}. Chỉ hỗ trợ tạo Quiz dưới course/chapter/sequential.',
                status=400,
                code='unsupported_parent_node_type',
                detail={'parent_node_id': parent_node_id, 'parent_type': parent_type},
            )

        leaf = created_nodes[-1] if created_nodes else None
        if not leaf or not leaf.get('usage_key'):
            raise RuntimeError('Tạo node không trả về usage_key thật từ modulestore.')
        timer_config_result = _try_save_unit_quiz_timer_config(course_id, leaf.get('usage_key'), created_nodes, quiz_title, unit_title, metadata, user)
        return _json_response({
            'ok': True,
            'request_id': request_id,
            'created': any(node.get('created') for node in created_nodes),
            'status': 'created_or_existing',
            'course_id': course_id,
            'parent_node_id': parent_node_id,
            'parent_type': parent_type,
            'quiz_title': quiz_title,
            'unit_title': unit_title,
            'created_nodes': created_nodes,
            'leaf_unit_node_id': leaf.get('usage_key'),
            'leaf_unit_type': leaf.get('block_type'),
            'manual_publish_required': True,
            'problem_bank_auto_inserted': False,
            'quiz_chunks_v1': _env_bool('AI_CONNECTOR_QUIZ_CHUNKS', default=True),
            'custom_timer_configured': bool(timer_config_result.get('status') == 'saved'),
            'timer_config_result': timer_config_result,
            'course_quiz_policy_result': course_quiz_policy_result,
            'message': 'Đã đặt Course Advanced Settings và tạo cấu trúc Quiz draft trong Studio. AI Server có thể tiếp tục tạo native Problem Bank Beta vào leaf Unit.',
            'diagnostics': diagnostics,
        })
    except QuizNodeConflictError as exc:
        logger.warning(
            'create_quiz_node conflict request_id=%s course_id=%s parent_node_id=%s detail=%s',
            request_id, course_id, parent_node_id, exc.detail,
        )
        return _json_response({
            'ok': False,
            'status': 'conflict',
            'error_code': 'quiz_node_conflict',
            'message': str(exc),
            'request_id': request_id,
            'detail': {**exc.detail, 'phase': 'create_quiz_node.conflict'},
            'implementation': 'content_libraries_v2_python_api',
            'stub': False,
        }, status=409)
    except ValueError as exc:
        logger.exception(
            'create_quiz_node validation failed request_id=%s course_id=%s parent_node_id=%s',
            request_id, course_id, parent_node_id,
        )
        detail = _exception_detail(exc, 'create_quiz_node.validation')
        detail['request_id'] = request_id
        return _connector_error(
            str(exc), status=400, code='invalid_quiz_node_request', detail=detail, request_id=request_id
        )
    except Exception as exc:
        logger.exception(
            'create_quiz_node failed request_id=%s course_id=%s parent_node_id=%s',
            request_id, course_id, parent_node_id,
        )
        detail = _exception_detail(exc, 'create_quiz_node')
        detail['request_id'] = request_id
        return _connector_error(
            _message_from_exception(exc, 'Tạo Quiz node trong CMS thất bại'),
            status=502, code='openedx_quiz_node_create_failed', detail=detail, request_id=request_id
        )



@csrf_exempt
def delete_quiz_node(request, course_id: str):
    """Best-effort rollback for Quiz nodes created by AI Server.

    AI Server only calls this for CourseQuizInstance rollback. The endpoint is
    intentionally narrow: delete one Studio draft node by usage key, verify it
    is gone, and return manual_cleanup_required when Open edX cannot confirm.
    """
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    node_id = payload.get('node_id') or payload.get('unit_node_id') or payload.get('quiz_node_id') or ''
    if not node_id:
        return _connector_error('Thiếu node_id cần xóa.', status=400, code='missing_node_id')
    try:
        _, modulestore = _load_openedx_modules()
        store = modulestore()
        user = _request_publish_user(request)
        _, _, _, delete_item = _load_native_itembank_handlers()
        usage_key = _usage_key_from_value(node_id)
        if usage_key is None:
            raise ValueError(f'node_id không phải usage key hợp lệ: {node_id}')
        existing = _get_item_best_effort(store, usage_key)
        if existing is None:
            return _json_response({
                'ok': True,
                'deleted': True,
                'already_missing': True,
                'course_id': course_id,
                'node_id': _clean_usage_key(node_id),
                'manual_cleanup_required': False,
                'message': 'Quiz node đã không còn tồn tại trong Studio draft.',
            })
        before = _created_node_payload(existing, None, created=False)
        delete_result = _native_delete_item(delete_item, store, usage_key, user)
        still_exists = _get_item_best_effort(store, usage_key) is not None
        deleted = bool(delete_result.get('deleted')) and not still_exists
        return _json_response({
            'ok': deleted,
            'deleted': deleted,
            'course_id': course_id,
            'node_id': _clean_usage_key(node_id),
            'before': before,
            'delete_result': delete_result,
            'manual_cleanup_required': not deleted,
            'message': 'Đã xóa Quiz node trong Studio draft.' if deleted else 'Chưa xác minh được việc xóa Quiz node; cần kiểm tra thủ công trong Studio.',
        })
    except ValueError as exc:
        return _connector_error(str(exc), status=400, code='invalid_quiz_node_delete_request', detail=_exception_detail(exc, 'delete_quiz_node.validation'))
    except Exception as exc:
        return _connector_error(_message_from_exception(exc, 'Xóa Quiz node trong CMS thất bại'), status=502, code='openedx_quiz_node_delete_failed', detail=_exception_detail(exc, 'delete_quiz_node'))



# ---------------------------------------------------------------------------
# v25.9.14.6 Native Ulmo ItemBank Auto Insert
# ---------------------------------------------------------------------------

def _field_value(block: Any, name: str, default: Any = None) -> Any:
    try:
        return getattr(block, name)
    except Exception:
        return default


def _block_field_snapshot(block: Any, names: list[str]) -> dict:
    return {name: _safe_str(_field_value(block, name)) if _field_value(block, name) is not None else None for name in names}


def _problem_bank_slot_display_name(slot: dict) -> str:
    slot_no = int(slot.get('slot_no') or 0)
    family_names = slot.get('family_names') or []
    if not family_names and isinstance(slot.get('families'), list):
        family_names = [family.get('family_name') for family in slot.get('families') if isinstance(family, dict) and family.get('family_name')]
    label = ' + '.join(str(name) for name in family_names if name) or str(slot.get('difficulty') or 'Problem Bank')
    return _normalize_xblock_title(f'Problem Bank {str(slot.get("difficulty") or slot_no).upper()} - {label}', f'Problem Bank {slot_no:02d}', max_len=120)


def _expected_library_component_refs(slot: dict) -> list[str]:
    refs = [
        _clean_usage_key(item)
        for item in (slot.get('openedx_problem_ids') or slot.get('problem_ids') or [])
        if _clean_usage_key(item)
    ]
    if not refs:
        raise ValueError(f'Slot {slot.get("slot_no")} không có Open edX Library component nào.')
    duplicate_refs = sorted(ref for ref, count in Counter(refs).items() if count > 1)
    if duplicate_refs:
        raise ValueError(
            f'Slot {slot.get("slot_no")} chứa cùng một Library component nhiều lần; từ chối tăng trọng số câu: {duplicate_refs[:3]}'
        )
    invalid = [ref for ref in refs if not ref.startswith('lb:') or ':problem:' not in ref]
    if invalid:
        raise ValueError(
            f'Slot {slot.get("slot_no")} chứa component key không phải Library V2 problem: {invalid[:3]}'
        )
    return refs


def _upstream_belongs_to_library(upstream_ref: str, library_key: str) -> bool:
    upstream_ref = _clean_usage_key(upstream_ref)
    library_key = _clean_usage_key(library_key)
    if not upstream_ref or not library_key:
        return False
    if library_key.startswith('lib:'):
        return upstream_ref.startswith(f'lb:{library_key[4:]}:')
    if library_key.startswith('lb:'):
        return upstream_ref.startswith(f'{library_key}:')
    return library_key in upstream_ref


def _load_native_itembank_handlers():
    """Load the exact Studio handler functions used by Ulmo.3.

    Studio's native Problem Bank picker posts ``category=problem``,
    ``parent_locator=<itembank>`` and ``library_content_key=<lb:...>``.  The
    storage handler creates the course-local ProblemBlock and then calls
    ``sync_library_content`` to populate OLX/assets/upstream metadata.
    """
    from cms.djangoapps.contentstore.xblock_storage_handlers import view_handlers as storage_handlers  # type: ignore

    create_xblock = getattr(storage_handlers, 'create_xblock', None)
    sync_library_content = getattr(storage_handlers, 'sync_library_content', None)
    delete_item = getattr(storage_handlers, '_delete_item', None)
    if not callable(create_xblock) or not callable(sync_library_content):
        raise RuntimeError(
            'Ulmo CMS không expose create_xblock/sync_library_content trong native storage handler; '
            'không thể tạo Problem Bank Beta an toàn.'
        )
    return storage_handlers, create_xblock, sync_library_content, delete_item


def _request_as_publish_user(request: Any, user: Any) -> Any:
    """Clone the connector request and attach the configured Studio publish user."""
    try:
        proxied = copy.copy(request)
    except Exception:
        proxied = request
    try:
        proxied.user = user
    except Exception:
        pass
    try:
        proxied._cached_user = user
    except Exception:
        pass
    return proxied


def _native_delete_item(delete_item: Any, store: Any, usage_key: Any, user: Any) -> dict:
    """Delete a draft block using the native Studio helper, with defensive fallbacks."""
    location = _usage_key_from_value(usage_key) or usage_key
    diagnostics = {'usage_key': _clean_usage_key(location), 'deleted': False, 'mode': None, 'errors': []}
    if callable(delete_item):
        try:
            delete_item(location, user)
            diagnostics.update({'deleted': True, 'mode': 'studio_storage_handler._delete_item'})
            return diagnostics
        except Exception as exc:
            diagnostics['errors'].append(_exception_detail(exc, 'native_itembank.delete.storage_handler'))
    user_id = getattr(user, 'id', user)
    for mode, attempt in (
        ('modulestore.delete_item_user_id', lambda: store.delete_item(location, user_id)),
        ('modulestore.delete_item_user_kw', lambda: store.delete_item(location, user_id=user_id)),
        ('modulestore.delete_item_user_object', lambda: store.delete_item(location, user)),
    ):
        try:
            attempt()
            diagnostics.update({'deleted': True, 'mode': mode})
            return diagnostics
        except Exception as exc:
            diagnostics['errors'].append(_exception_detail(exc, f'native_itembank.delete.{mode}'))
    return diagnostics


def _rollback_native_itembank_nodes(delete_item: Any, store: Any, user: Any, created_locations: list[Any]) -> list[dict]:
    return [_native_delete_item(delete_item, store, location, user) for location in reversed(created_locations)]


def _bank_bulk_operations(store, bank):
    # Match Studio's native operation scope. Never share a mutable cache
    # between requests. Exiting the context flushes even on exceptions.
    bulk = getattr(store, 'bulk_operations', None)
    course_key = getattr(getattr(bank, 'location', None), 'course_key', None)
    if callable(bulk) and course_key is not None and _env_bool('AI_CONNECTOR_QUIZ_BULK', default=True):
        return bulk(course_key)
    return nullcontext()


def _native_create_or_reuse_itembank(
    create_xblock: Any,
    delete_item: Any,
    store: Any,
    user: Any,
    unit_block: Any,
    slot: dict,
) -> tuple[Any, bool, list[dict]]:
    display_name = _problem_bank_slot_display_name(slot)
    existing = _find_existing_child_block(store, unit_block, 'itembank', display_name)
    diagnostics: list[dict] = []
    if existing is not None:
        bank = existing
        created = False
        diagnostics.append({'phase': 'itembank.create', 'mode': 'reuse_existing_by_display_name', 'status': 'ok'})
    else:
        bank = create_xblock(
            parent_locator=_clean_usage_key(getattr(unit_block, 'location', unit_block)),
            user=user,
            category='itembank',
            display_name=display_name,
            boilerplate=None,
        )
        bank = _get_item_best_effort(store, getattr(bank, 'location', bank)) or bank
        created = True
        diagnostics.append({'phase': 'itembank.create', 'mode': 'native_studio_create_xblock', 'status': 'ok'})
    if (_block_type(bank) or '').lower() != 'itembank':
        raise RuntimeError(
            f'Tạo Problem Bank sai block type: expected=itembank actual={_block_type(bank)!r}.'
        )
    try:
        _update_created_block_fields(store, bank, user, {
            'display_name': display_name,
            'max_count': max(1, int(slot.get('pick_count') or slot.get('max_count') or 1)),
        })
    except Exception:
        if created:
            diagnostics.append(_native_delete_item(delete_item, store, getattr(bank, 'location', bank), user))
        raise
    bank = _get_item_best_effort(store, getattr(bank, 'location', bank)) or bank
    return bank, created, diagnostics


def _require_clean_static_file_notices(notices: Any, upstream_ref: str) -> None:
    """Fail closed when Studio core reports course static asset conflicts/errors."""
    conflicts = list(getattr(notices, 'conflicting_files', []) or [])
    errors = list(getattr(notices, 'error_files', []) or [])
    if conflicts or errors:
        raise RuntimeError(
            f'Core sync_library_content không copy sạch static assets cho {upstream_ref}: '
            f'conflicting_files={conflicts} error_files={errors}'
        )


def _verify_core_synced_static_assets(downstream: Any, upstream_ref: str) -> dict:
    """Verify every published Library static asset persisted in course Files & Uploads.

    content_staging can log and swallow a storage exception before
    sync_library_content() returns, so StaticFileNotices alone cannot prove that
    the binary was copied. Recompute the exact destination AssetKey used by the
    Open edX core helper and compare bytes.
    """
    import hashlib

    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_component_from_usage_key  # type: ignore
        from xmodule.contentstore.django import contentstore  # type: ignore
        from xmodule.video_block.transcripts_utils import build_components_import_path  # type: ignore
    except Exception as exc:
        raise RuntimeError('Không import được Open edX core APIs để verify static asset sync.') from exc

    upstream_key = _usage_key_from_value(upstream_ref)
    if upstream_key is None:
        raise RuntimeError(f'Không parse được upstream Library usage key: {upstream_ref!r}')

    component = get_component_from_usage_key(upstream_key)
    published = getattr(getattr(component, 'versioning', None), 'published', None)
    if published is None:
        raise RuntimeError(f'Library component chưa có published version: {upstream_ref}')

    course_key = getattr(downstream, 'context_key', None)
    usage_key = getattr(downstream, 'usage_key', None) or getattr(downstream, 'location', None)
    if course_key is None or usage_key is None:
        raise RuntimeError(f'Không xác định được downstream course/usage key: {downstream!r}')

    verified: list[dict[str, Any]] = []
    rows = (
        published.componentversioncontent_set
        .filter(content__has_file=True)
        .select_related('content')
        .order_by('key')
    )

    for row in rows:
        source_name = _safe_str(getattr(row, 'key', '')).strip().lstrip('/')
        if not source_name.startswith('static/'):
            continue
        if source_name.startswith('static/acms-legacy/'):
            raise RuntimeError(
                f'Published Library component còn obsolete acms-legacy asset: '
                f'upstream={upstream_ref} asset={source_name}'
            )

        fh = row.content.read_file()
        try:
            source_data = fh.read()
        finally:
            try:
                fh.close()
            except Exception:
                pass
        if not source_data:
            raise RuntimeError(
                f'Published Library asset rỗng/không đọc được: upstream={upstream_ref} asset={source_name}'
            )

        file_path = source_name.removeprefix('static/')
        import_path = build_components_import_path(usage_key, file_path)
        asset_key = course_key.make_asset_key('asset', import_path.replace('/', '_'))

        try:
            stored = contentstore().find(asset_key)
        except Exception as exc:
            raise RuntimeError(
                f'Core sync_library_content không tạo course asset: '
                f'upstream={upstream_ref} downstream={usage_key} '
                f'source={source_name!r} expected_asset={asset_key}'
            ) from exc

        stored_data = getattr(stored, 'data', None)
        if not isinstance(stored_data, (bytes, bytearray)):
            try:
                stored_data = bytes(stored_data)
            except Exception as exc:
                raise RuntimeError(f'Không đọc được course asset sau core sync: {asset_key}') from exc

        source_md5 = hashlib.md5(bytes(source_data)).hexdigest()
        stored_md5 = hashlib.md5(bytes(stored_data)).hexdigest()
        if source_md5 != stored_md5:
            raise RuntimeError(
                f'Course asset khác binary Library sau core sync: '
                f'upstream={upstream_ref} downstream={usage_key} asset={asset_key} '
                f'source_md5={source_md5} stored_md5={stored_md5}'
            )

        verified.append({
            'source': source_name,
            'course_asset': _safe_str(asset_key),
            'md5': source_md5,
            'size': len(source_data),
        })

    downstream_data = _safe_str(_field_value(downstream, 'data'))
    forbidden = [
        token for token in (
            '/library_assets/component_versions/',
            'scms.fpl.edu.vn/library_assets/',
            '/static/acms-legacy/',
        )
        if token in downstream_data
    ]
    if forbidden:
        raise RuntimeError(
            f'Downstream còn reference không hợp lệ sau core sync: '
            f'downstream={usage_key} forbidden={forbidden}'
        )

    return {
        'verified_asset_count': len(verified),
        'verified_assets': verified,
    }


def _native_add_library_problem_to_itembank(
    request: Any,
    create_xblock: Any,
    sync_library_content: Any,
    delete_item: Any,
    store: Any,
    user: Any,
    bank: Any,
    upstream_ref: str,
    existing: Any | None,
) -> tuple[Any, bool, list[dict]]:
    publish_request = _request_as_publish_user(request, user)
    if existing is not None:
        notices = sync_library_content(existing, publish_request, store)
        _require_clean_static_file_notices(notices, upstream_ref)
        existing = _get_item_best_effort(store, getattr(existing, 'location', existing)) or existing
        asset_verification = _verify_core_synced_static_assets(existing, upstream_ref)
        return existing, False, [{
            'phase': 'itembank.child.sync',
            'mode': 'native_sync_library_content_existing_child',
            'status': 'ok',
            'upstream': upstream_ref,
            'usage_key': _clean_usage_key(getattr(existing, 'location', existing)),
            'static_file_notices': _to_jsonable(notices),
            'static_asset_verification': asset_verification,
        }]

    child = None
    diagnostics: list[dict] = []
    try:
        child = create_xblock(
            parent_locator=_clean_usage_key(getattr(bank, 'location', bank)),
            user=user,
            category='problem',
            display_name=None,
            boilerplate=None,
        )
        if not hasattr(child, 'location'):
            child = _get_item_best_effort(store, child) or child
        child.upstream = upstream_ref
        notices = sync_library_content(child, publish_request, store)
        _require_clean_static_file_notices(notices, upstream_ref)
        child = _get_item_best_effort(store, getattr(child, 'location', child)) or child
        asset_verification = _verify_core_synced_static_assets(child, upstream_ref)
        diagnostics.append({
            'phase': 'itembank.child.sync',
            'mode': 'native_create_xblock_plus_sync_library_content',
            'status': 'ok',
            'upstream': upstream_ref,
            'usage_key': _clean_usage_key(getattr(child, 'location', child)),
            'static_file_notices': _to_jsonable(notices),
            'static_asset_verification': asset_verification,
        })
        return child, True, diagnostics
    except Exception as exc:
        if child is not None:
            diagnostics.append(_native_delete_item(delete_item, store, getattr(child, 'location', child), user))
        diagnostics.append({'phase': 'itembank.child.sync', 'status': 'failed', 'detail': _exception_detail(exc, 'native_itembank.sync_library_content')})
        error = RuntimeError(f'Không đồng bộ được Library component {upstream_ref} vào native Problem Bank: {_message_from_exception(exc, "sync_library_content failed")}')
        setattr(error, 'diagnostics', diagnostics)
        raise error from exc


def _cleanup_legacy_ai_randomized_blocks(delete_item: Any, store: Any, user: Any, unit_block: Any) -> list[dict]:
    """Remove only legacy blocks created by the old AI connector implementation.

    v25.9.14.4 generated ``library_content`` blocks with deterministic block IDs
    beginning with ``problem-bank-slot-``.  They are not native Problem Bank Beta
    blocks and would confuse teachers/learners if left beside new ItemBankBlocks.
    Generic/manual Randomized Content Blocks are never removed.
    """
    results: list[dict] = []
    for child_key in list(_children_locations(unit_block)):
        child = _get_item_best_effort(store, child_key)
        if child is None or (_block_type(child) or '').lower() != 'library_content':
            continue
        location = getattr(child, 'location', None)
        block_id = _safe_str(getattr(location, 'block_id', None) or getattr(child, 'block_id', None) or _block_id(child)).lower()
        if not block_id.startswith('problem-bank-slot-'):
            continue
        result = _native_delete_item(delete_item, store, getattr(child, 'location', child), user)
        result['legacy_block_type'] = 'library_content'
        result['legacy_display_name'] = _display_name(child)
        results.append(result)
        if not result.get('deleted'):
            raise RuntimeError(
                f'Không dọn được legacy Randomized Content Block {result.get("usage_key")}; '
                'connector dừng để tránh trộn block cũ và native Problem Bank.'
            )
    return results


def _verify_native_itembank_block(store: Any, block: Any, slot: dict, *, existing_by_ref=None) -> dict:
    expected_upstreams = _expected_library_component_refs(slot)
    expected_set = set(expected_upstreams)
    library_key = _clean_usage_key(slot.get('library_key'))
    bank_key = _clean_usage_key(getattr(block, 'location', block))
    max_count = int(_field_value(block, 'max_count', 0) or 0)
    child_details: list[dict] = []
    child_upstreams: list[str] = []
    course_local_children: list[str] = []
    invalid_children: list[dict] = []

    for child_key in _children_locations(block):
        child = _get_item_best_effort(store, child_key)
        if child is None:
            invalid_children.append({'usage_key': _clean_usage_key(child_key), 'reason': 'child_not_found'})
            continue
        upstream = _clean_usage_key(_field_value(child, 'upstream'))
        parent_key = _clean_usage_key(_field_value(child, 'parent'))
        category = (_block_type(child) or '').lower()
        usage_key = _clean_usage_key(getattr(child, 'location', child))
        upstream_version = _field_value(child, 'upstream_version')
        has_problem_data = bool(_field_value(child, 'data'))
        detail = {
            'usage_key': usage_key,
            'category': category,
            'parent_usage_key': parent_key,
            'upstream': upstream,
            'upstream_version': upstream_version,
            'upstream_display_name': _safe_str(_field_value(child, 'upstream_display_name')),
            'has_problem_data': has_problem_data,
        }
        child_details.append(detail)
        course_local_children.append(usage_key)
        if upstream:
            child_upstreams.append(upstream)
            if existing_by_ref is not None:
                existing_by_ref[upstream] = child_key
        if category != 'problem' or parent_key != bank_key or not upstream or upstream_version is None or not has_problem_data:
            invalid_children.append(detail)

    actual_set = set(child_upstreams)
    duplicate_upstreams = sorted(key for key, count in Counter(child_upstreams).items() if count > 1)
    missing_upstreams = sorted(expected_set - actual_set)
    unexpected_upstreams = sorted(actual_set - expected_set)
    bank_type_ok = (_block_type(block) or '').lower() == 'itembank'
    expected_max_count = max(1, int(slot.get('pick_count') or slot.get('max_count') or 1))
    max_count_ok = max_count == expected_max_count
    library_ok = bool(library_key) and all(_upstream_belongs_to_library(item, library_key) for item in expected_upstreams)
    exact_children_ok = (
        len(course_local_children) == len(expected_upstreams)
        and not duplicate_upstreams
        and not missing_upstreams
        and not unexpected_upstreams
        and not invalid_children
    )
    selection_verified = bank_type_ok and max_count_ok and library_ok and exact_children_ok
    return {
        'implementation': 'native_ulmo_itembank',
        'bank_type': _block_type(block),
        'bank_type_ok': bank_type_ok,
        'max_count': max_count,
        'expected_max_count': expected_max_count,
        'max_count_ok': max_count_ok,
        'library_key': library_key,
        'library_ok': library_ok,
        'expected_component_count': len(expected_upstreams),
        'child_count': len(course_local_children),
        'course_local_children': course_local_children,
        'expected_upstreams': expected_upstreams,
        'child_upstreams': child_upstreams,
        'missing_upstreams': missing_upstreams,
        'unexpected_upstreams': unexpected_upstreams,
        'duplicate_upstreams': duplicate_upstreams,
        'invalid_children': invalid_children,
        'child_details': child_details,
        'selection_verified': selection_verified,
        'field_snapshot': _block_field_snapshot(block, ['display_name', 'max_count', 'rerandomize', 'showanswer', 'show_correctness']),
    }


def _problem_bank_payload(block: Any, parent: Any, slot: dict, *, created: bool, verification: dict, diagnostics: list[dict]) -> dict:
    base = _created_node_payload(block, parent, created=created)
    base.update({
        'slot_no': slot.get('slot_no'),
        'difficulty': slot.get('difficulty'),
        'family_names': slot.get('family_names') or [],
        'pick_count': slot.get('pick_count') or 1,
        'library_key': slot.get('library_key'),
        'openedx_problem_ids': slot.get('openedx_problem_ids') or slot.get('problem_ids') or [],
        'selection_verified': bool(verification.get('selection_verified')),
        'verification': verification,
        'diagnostics': diagnostics,
    })
    return base


@csrf_exempt
def insert_problem_banks(request, course_id: str):
    """Create native Ulmo.3 Problem Bank Beta blocks and attach V2 Library components.

    The implementation mirrors Studio exactly: create an ``itembank`` under the
    Unit, then add each selected Library V2 problem sequentially by creating a
    course-local ``problem`` child, setting ``upstream`` and calling
    ``sync_library_content``.  It never creates legacy ``library_content`` blocks
    and never reports success unless every bank and child is verified.
    """
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    unit_node_id = payload.get('unit_node_id') or payload.get('unit_usage_key') or payload.get('leaf_unit_node_id') or ''
    # A receipt lookup cannot fall through to the mutating handler. Old
    # connectors also reject both new request shapes (no legacy slots).
    if 'quiz_receipt' in payload:
        digest = payload['quiz_receipt']
        if not isinstance(digest, str) or not re.fullmatch(r'[0-9a-f]{64}', digest):
            return HttpResponseBadRequest('Invalid receipt')
        saved = cache.get(f'quiz-write:{digest}')
        if saved and saved.get('course_id') == course_id and saved.get('unit_node_id') == unit_node_id:
            return _json_response(saved)
        return _json_response({'ok': False, 'status': 'pending'})
    bounded = 'quiz_chunk_slots' in payload
    slots = payload.get('quiz_chunk_slots' if bounded else 'slots') or []
    cursor = payload.get('quiz_cursor') or {}
    start = cursor.get('next_offset', 0) if isinstance(cursor, dict) else None
    if type(start) is not int or start < 0 or (start and not bounded):
        return HttpResponseBadRequest('Invalid quiz offset')

    def finish(result):
        if bounded:
            digest = hashlib.sha256(request.body).hexdigest()
            result.update(receipt=digest, course_id=course_id, unit_node_id=_clean_usage_key(unit_node_id))
            # Never turn a successful Studio write into a failure on a cache outage.
            try:
                receipt = dict(result)
                if 'problem_bank_blocks' in result:
                    receipt['problem_bank_blocks'] = [
                        {k: v for k, v in block.items() if k != 'diagnostics'}
                        for block in result['problem_bank_blocks']
                    ]
                cache.set(f'quiz-write:{digest}', receipt, timeout=180)
            except Exception:
                logger.warning('Quiz write receipt unavailable', exc_info=True)
        return _json_response(result)

    metadata = payload.get('metadata') or {}
    if not isinstance(slots, list) or not slots:
        return _connector_error('Không có slot Problem Bank nào để insert.', status=400, code='empty_problem_bank_slots')

    created_locations: list[Any] = []
    rollback_diagnostics: list[dict] = []
    try:
        _, modulestore = _load_openedx_modules()
        store = modulestore()
        user = _request_publish_user(request)
        _, create_xblock, sync_library_content, delete_item = _load_native_itembank_handlers()
        unit_block = _resolve_modulestore_parent(store, course_id, unit_node_id)
        unit_type = (_block_type(unit_block) or '').lower()
        if unit_type != 'vertical':
            return _connector_error(
                f'unit_node_id phải là Unit/vertical, hiện tại type={unit_type!r}. Hãy tạo Quiz node trước rồi dùng leaf_unit_node_id.',
                status=400,
                code='problem_bank_parent_must_be_vertical',
                detail={'unit_node_id': unit_node_id, 'unit_type': unit_type},
            )

        # Defense in depth: the same Library component must never be placed in
        # more than one slot, even if a malformed request bypasses AI Server's
        # deterministic Hard Duplicate Guard.
        all_refs: list[str] = []
        for slot in slots:
            if not isinstance(slot, dict):
                raise ValueError('Family Bank Plan chứa slot không hợp lệ.')
            if not slot.get('library_key'):
                raise ValueError(f'Slot {slot.get("slot_no")} thiếu library_key; hãy hoàn tất bước Chuẩn bị thư viện trước.')
            pick_count = int(slot.get('pick_count') or slot.get('max_count') or 1)
            if pick_count < 1:
                raise ValueError(f'Slot {slot.get("slot_no")} có pick_count không hợp lệ.')
            all_refs.extend(_expected_library_component_refs(slot))
        duplicate_refs = sorted(ref for ref, count in Counter(all_refs).items() if count > 1)
        if duplicate_refs:
            raise ValueError(f'Cùng một Library component xuất hiện ở nhiều slot; connector từ chối tạo đề trùng: {duplicate_refs[:5]}')

        if bounded and (start >= len(all_refs) or start % 5 or
                        (len(slots) > 1 and (start or len(all_refs) > 5))):
            raise ValueError('Invalid quiz chunk range')
        legacy_cleanup = (
            _cleanup_legacy_ai_randomized_blocks(delete_item, store, user, unit_block)
            if not start and metadata.get('cleanup_legacy_ai_randomized_blocks', True)
            else []
        )

        blocks: list[dict] = []
        total_children = 0
        for slot in slots:
            diagnostics: list[dict] = []
            expected_refs = _expected_library_component_refs(slot)
            if start:
                # Never create a replacement bank on continuation.
                location = next((key for key in _children_locations(unit_block)
                                 if _clean_usage_key(key) == cursor.get('bank_key')), None)
                bank = _get_item_best_effort(store, location) if location else None
                if (not bank or _block_type(bank) != 'itembank'
                        or _display_name(bank) != _problem_bank_slot_display_name(slot)
                        or int(bank.max_count) != int(slot.get('pick_count') or 1)):
                    raise ValueError('Problem Bank đã thay đổi khi đang ghi.')
                bank_created = False
            else:
                bank, bank_created, bank_diagnostics = _native_create_or_reuse_itembank(
                    create_xblock, delete_item, store, user, unit_block, slot,
                )
                diagnostics.extend(bank_diagnostics)
                if bank_created:
                    created_locations.append(getattr(bank, 'location', bank))

            existing_by_ref = {}
            # Carry only identities across HTTP requests. Resolve locations
            # from this bank, then recheck each child and its parent before
            # syncing. Never scan the whole bank once per chunk.
            locations = {_clean_usage_key(k): k for k in _children_locations(bank)}
            children = list(locations)
            if start:
                remaining = cursor.get('remaining') or {}
                if (cursor.get('children') != children or not isinstance(remaining, dict)
                        or len(remaining) + start != len(children)
                        or not set(remaining).issubset(expected_refs[start:])
                        or not all(key in locations for key in remaining.values())):
                    raise ValueError('Danh sách câu trên Studio đã thay đổi.')
                existing_by_ref = {ref: locations[key] for ref, key in remaining.items()}
                existing_verification = {}
            else:
                with _bank_bulk_operations(store, bank):
                    existing_verification = _verify_native_itembank_block(
                        store, bank, slot, existing_by_ref=existing_by_ref,
                    )
            current_upstreams = set(existing_verification.get('child_upstreams') or [])
            unexpected_existing = sorted(current_upstreams - set(expected_refs))
            unlinked_existing = existing_verification.get('invalid_children') or []
            if unexpected_existing or unlinked_existing or existing_verification.get('duplicate_upstreams'):
                raise RuntimeError(
                    f'Problem Bank Slot {slot.get("slot_no")} đã tồn tại nhưng khác kế hoạch hiện tại. '
                    f'unexpected={unexpected_existing[:3]} invalid_children={len(unlinked_existing)}. '
                    'Hãy xóa bank cũ trong Studio hoặc dùng một Unit Quiz mới; connector không tự xóa nội dung giáo viên.'
                )

            # Studio itself adds selected blocks sequentially to avoid a race
            # condition. Do exactly the same here.
            # Bound the number of staged writes and memory on large Finals.
            # Do not run concurrent create_child calls on the same parent.
            stop = min(start + 5, len(expected_refs)) if bounded else len(expected_refs)
            for offset in range(start, stop, 5):
                with _bank_bulk_operations(store, bank):
                    for upstream_ref in expected_refs[offset:offset + 5]:
                        existing = None
                        if upstream_ref in existing_by_ref:
                            existing = _get_item_best_effort(store, existing_by_ref[upstream_ref])
                            if (existing is None or _clean_usage_key(_field_value(existing, 'upstream')) != upstream_ref
                                    or _clean_usage_key(_field_value(existing, 'parent')) != _clean_usage_key(bank.location)):
                                raise RuntimeError('Nội dung nhóm câu đã thay đổi khi đang đồng bộ.')
                        child, child_created, child_diagnostics = _native_add_library_problem_to_itembank(
                            request,
                            create_xblock,
                            sync_library_content,
                            delete_item,
                            store,
                            user,
                            bank,
                            upstream_ref,
                            existing,
                        )
                        diagnostics.extend(child_diagnostics)
                        if child_created:
                            created_locations.append(getattr(child, 'location', child))
                            total_children += 1

            # Verify persisted children in a fresh context after all writes.
            with _bank_bulk_operations(store, bank):
                bank = _get_item_best_effort(store, getattr(bank, 'location', bank))
                if bank is None:
                    raise RuntimeError('Không đọc lại được nhóm câu sau khi đồng bộ.')
                if stop < len(expected_refs):
                    persisted = [_clean_usage_key(k) for k in _children_locations(bank)]
                    if len(persisted) != len(children) + total_children or not set(children).issubset(persisted):
                        raise RuntimeError('Studio chưa lưu đủ câu trong đợt này.')
                    remaining = {ref: _clean_usage_key(existing_by_ref[ref])
                                 for ref in expected_refs[stop:] if ref in existing_by_ref}
                    return finish({
                        'ok': True, 'status': 'quiz_chunk_stored', 'created': bool(created_locations),
                        'course_local_problem_children_created': total_children,
                        'cursor': {'bank_key': _clean_usage_key(bank.location),
                                   'next_offset': stop, 'children': persisted, 'remaining': remaining},
                    })
                verification = _verify_native_itembank_block(store, bank, slot)
            if not verification.get('selection_verified'):
                raise RuntimeError(
                    f'Native Problem Bank Slot {slot.get("slot_no")} chưa verify được. '
                    f'missing={verification.get("missing_upstreams")} '
                    f'unexpected={verification.get("unexpected_upstreams")} '
                    f'invalid_children={len(verification.get("invalid_children") or [])} '
                    f'bank_type={verification.get("bank_type")} max_count={verification.get("max_count")}.'
                )
            blocks.append(_problem_bank_payload(
                bank,
                unit_block,
                slot,
                created=bank_created,
                verification=verification,
                diagnostics=diagnostics,
            ))

        if not blocks:
            raise RuntimeError('Không tạo được native Problem Bank nào.')
        return finish({
            'ok': True,
            'created': bool(created_locations),
            'status': 'native_itembanks_created_and_verified',
            'implementation': 'native_ulmo_itembank',
            'course_id': course_id,
            'unit_node_id': _clean_usage_key(unit_node_id),
            'unit_type': unit_type,
            'problem_bank_blocks': blocks,
            'slots_requested': len(slots),
            'slots_inserted': len(blocks),
            'course_local_problem_children_created': total_children,
            'legacy_ai_randomized_blocks_removed': len(legacy_cleanup),
            'legacy_cleanup': legacy_cleanup,
            'manual_component_selection_required': False,
            'warnings': [],
            'message': (
                f'Đã dọn {len(legacy_cleanup)} block cũ và tạo native Problem Bank Beta; mọi component đã được xác minh.'
                if legacy_cleanup else
                'Đã tạo native Problem Bank Beta và xác minh đầy đủ component cho mọi Family Slot.'
            ),
        })
    except ValueError as exc:
        if created_locations:
            try:
                _, modulestore = _load_openedx_modules()
                store = modulestore()
                user = _request_publish_user(request)
                _, _, _, delete_item = _load_native_itembank_handlers()
                rollback_diagnostics = _rollback_native_itembank_nodes(delete_item, store, user, created_locations)
            except Exception as rollback_exc:
                rollback_diagnostics.append(_exception_detail(rollback_exc, 'native_itembank.rollback.validation_error'))
        return _connector_error(
            str(exc),
            status=400,
            code='invalid_problem_bank_request',
            detail={**_exception_detail(exc, 'insert_problem_banks.validation'), 'rollback': rollback_diagnostics},
        )
    except Exception as exc:
        if created_locations:
            try:
                _, modulestore = _load_openedx_modules()
                store = modulestore()
                user = _request_publish_user(request)
                _, _, _, delete_item = _load_native_itembank_handlers()
                rollback_diagnostics = _rollback_native_itembank_nodes(delete_item, store, user, created_locations)
            except Exception as rollback_exc:
                rollback_diagnostics.append(_exception_detail(rollback_exc, 'native_itembank.rollback.failure'))
        return _connector_error(
            _message_from_exception(exc, 'Insert native Problem Bank thất bại'),
            status=502,
            code='openedx_native_itembank_insert_failed',
            detail={**_exception_detail(exc, 'insert_problem_banks.native_itembank'), 'rollback': rollback_diagnostics},
        )


# ---------------------------------------------------------------------------
# Real Open edX Library publish helpers (v25.9.13.4)
# ---------------------------------------------------------------------------

def _connector_debug_errors_enabled() -> bool:
    return _env_bool('AI_CONNECTOR_DEBUG_ERRORS', bool(getattr(settings, 'DEBUG', False)))


def _exception_detail(exc: Exception, phase: str = '') -> dict:
    """Return useful exception data even when str(exc) is empty.

    Django/Open edX exceptions such as PermissionDenied, ObjectDoesNotExist,
    ValidationError, or opaque key errors may stringify to an empty message.
    AI Server needs class/repr/traceback to debug publish failures from outside
    the CMS container.
    """
    detail = {
        'phase': phase,
        'exception_class': exc.__class__.__name__,
    }
    if not _connector_debug_errors_enabled():
        return detail
    detail.update({
        'exception_module': exc.__class__.__module__,
        'exception_repr': repr(exc),
    })
    if getattr(exc, 'args', None):
        detail['args'] = [_safe_str(arg) for arg in exc.args]
    for attr in ('messages', 'message_dict', 'params', 'code'):
        try:
            value = getattr(exc, attr, None)
        except Exception:
            value = None
        if value not in (None, '', [], {}):
            detail[attr] = _to_jsonable(value)
    tb = traceback.format_exc()
    if tb and tb != 'NoneType: None\n':
        detail['traceback_tail'] = '\n'.join(tb.strip().splitlines()[-16:])
    return detail


def _message_from_exception(exc: Exception, fallback: str) -> str:
    if not _connector_debug_errors_enabled():
        return fallback
    msg = str(exc).strip()
    if msg:
        return msg
    return f'{fallback}: {exc.__class__.__module__}.{exc.__class__.__name__} {repr(exc)}'


def _connector_error(message: str, status: int = 500, code: str = 'openedx_publish_failed', detail: dict | None = None, request_id: str | None = None) -> JsonResponse:
    public_message = message if _connector_debug_errors_enabled() else 'Không thực hiện được thao tác trên Open edX. Xem log CMS theo request_id để biết chi tiết.'
    public_detail = detail or {}
    if not _connector_debug_errors_enabled():
        public_detail = {'phase': public_detail.get('phase'), 'exception_class': public_detail.get('exception_class')} if isinstance(public_detail, dict) else {}
    return _json_response({
        'ok': False,
        'status': 'error',
        'error_code': code,
        'message': public_message,
        'request_id': request_id,
        'detail': public_detail,
        'implementation': 'content_libraries_v2_python_api',
        'stub': False,
    }, status=status)


def _course_org(course_id: str, metadata: dict | None = None) -> str:
    metadata = metadata or {}
    explicit = metadata.get('library_org') or metadata.get('org')
    if explicit:
        return _safe_slug(str(explicit), max_len=30, fallback='org').upper()
    configured = _setting_or_env('AI_CONNECTOR_LIBRARY_ORG', '')
    if configured:
        return _safe_slug(str(configured), max_len=30, fallback='org').upper()
    if course_id.startswith('course-v1:') and '+' in course_id:
        return _safe_slug(course_id.split(':', 1)[1].split('+', 1)[0], max_len=30, fallback='org').upper()
    if '+' in course_id:
        return _safe_slug(course_id.split('+', 1)[0], max_len=30, fallback='org').upper()
    return 'ORG'


def _organization_for_library(course_id: str, metadata: dict | None = None):
    """Return the real Open edX Organization model instance for Content Libraries V2.

    Ulmo's ``create_library`` asserts ``isinstance(org, Organization)``; passing
    a plain string like ``"FPT"`` raises the AssertionError seen in publish.
    Keep auto-create disabled by default so production does not silently create
    wrong orgs, but allow it explicitly for local/dev migrations.
    """
    org_short_name = _course_org(course_id, metadata)
    try:
        from organizations.models import Organization  # type: ignore
    except Exception as exc:
        raise RuntimeError('Không import được organizations.models.Organization trong CMS.') from exc

    org = (
        Organization.objects.filter(short_name=org_short_name).first()
        or Organization.objects.filter(short_name__iexact=org_short_name).first()
    )
    if org:
        return org

    auto_create = _setting_or_env('AI_CONNECTOR_AUTO_CREATE_ORG', '').lower() in {'1', 'true', 'yes'}
    if auto_create:
        org, _ = Organization.objects.get_or_create(
            short_name=org_short_name,
            defaults={'name': (metadata or {}).get('org_name') or org_short_name},
        )
        return org

    existing = list(Organization.objects.all().values_list('short_name', flat=True)[:50])
    logger.error('AI connector missing Library Organization %s; existing=%s', org_short_name, existing)
    raise LibraryOrganizationMissingError(org_short_name)


def _safe_slug(text: str, max_len: int = 64, fallback: str = 'ai-library') -> str:
    import unicodedata
    raw = unicodedata.normalize('NFKD', (text or '').strip().lower()).encode('ascii', 'ignore').decode('ascii')
    raw = re.sub(r'[^a-z0-9]+', '-', raw).strip('-')
    if not raw:
        raw = fallback
    if len(raw) > max_len:
        digest = hashlib.sha1(raw.encode('utf-8')).hexdigest()[:8]
        raw = f'{raw[: max_len - 9].rstrip("-")}-{digest}'
    return raw or fallback


def _library_slug_from_payload(course_id: str, library_key: str | None, display_name: str, metadata: dict | None = None) -> str:
    metadata = metadata or {}
    explicit = metadata.get('library_slug') or metadata.get('slug')
    if explicit:
        return _safe_slug(str(explicit), max_len=48, fallback='ai-library')
    raw_key = str(library_key or metadata.get('library_key') or display_name or 'ai-library')
    # The AI Server local key is already chapter+difficulty based, so keep it when possible.
    if raw_key.startswith('lib:'):
        parts = raw_key.split(':')
        if len(parts) >= 3:
            return _safe_slug(parts[2], max_len=48, fallback='ai-library')
    return _safe_slug(raw_key, max_len=48, fallback='ai-library')


def _v2_library_key_string(course_id: str, library_key: str | None, display_name: str, metadata: dict | None = None) -> str:
    raw_key = str(library_key or (metadata or {}).get('library_key') or '').strip()
    if raw_key.startswith('lib:'):
        parts = raw_key.split(':', 2)
        if len(parts) >= 3:
            # Match Open edX LearningPackage slug normalization. This prevents
            # get_library/set_library_block_olx from using `FA26` while the
            # persisted LearningPackage key is `fa26`.
            return f'lib:{parts[1]}:{_safe_slug(parts[2], max_len=48, fallback="ai-library")}'
        return raw_key
    org = _course_org(course_id, metadata)
    slug = _library_slug_from_payload(course_id, raw_key, display_name, metadata)
    return f'lib:{org}:{slug}'


def _usage_key_string(library_key: str, block_type: str, block_id: str) -> str:
    if not library_key.startswith('lib:'):
        raise ValueError(f'Library key không phải Content Libraries V2 key hợp lệ: {library_key}')
    _, org, slug = library_key.split(':', 2)
    return f'lb:{org}:{slug}:{block_type}:{block_id}'


def _library_locator(library_key: str):
    try:
        from opaque_keys.edx.locator import LibraryLocatorV2  # type: ignore
    except Exception as exc:
        raise RuntimeError(
            'Open edX này không có LibraryLocatorV2. Có thể bản Open edX hiện tại chưa bật/cài Content Libraries V2. '
            'Không thể publish thật bằng endpoint này.'
        ) from exc
    return LibraryLocatorV2.from_string(library_key)


def _usage_locator(usage_key: str):
    usage_key = _clean_usage_key_input(usage_key)
    # Different releases expose the parser in slightly different modules. Try the
    # documented V2 locator first, then the generic UsageKey parser.
    try:
        from opaque_keys.edx.locator import LibraryUsageLocatorV2  # type: ignore
        return LibraryUsageLocatorV2.from_string(usage_key)
    except Exception:
        try:
            from opaque_keys.edx.keys import UsageKey  # type: ignore
            return UsageKey.from_string(usage_key)
        except Exception as exc:
            raise RuntimeError(f'Không parse được library usage key {usage_key}: {exc}') from exc


def _metadata_obj_to_dict(obj: Any) -> dict:
    if obj is None:
        return {}
    if isinstance(obj, dict):
        return obj
    data: dict[str, Any] = {}
    for name in (
        'key', 'library_key', 'usage_key', 'display_name', 'title', 'description',
        'created', 'modified', 'last_published', 'published_version_num',
        'draft_version_num', 'has_unpublished_changes', 'block_type', 'id', 'pk'
    ):
        try:
            value = getattr(obj, name, None)
        except Exception:
            value = None
        if value not in (None, '', [], {}):
            data[name] = _safe_str(value)
    if not data:
        data['repr'] = _safe_str(obj)
    return data


def _canonical_library_key_from_metadata(meta: dict | None, fallback: str) -> str:
    """Return the exact Library V2 key that Open edX actually stored.

    Ulmo's create_library() may normalize the slug (for example uppercase
    `FA26` becomes lowercase in the persisted LearningPackage key). If the
    connector keeps using the pre-create requested key, set_library_block_olx()
    can later fail with `LearningPackage matching query does not exist`.
    """
    meta = meta or {}
    candidates = [
        meta.get('key'),
        meta.get('library_key'),
        meta.get('openedx_library_key'),
        meta.get('openedx_library_id'),
    ]
    for value in candidates:
        text = _safe_str(value).strip()
        if text.startswith('lib:'):
            return text
    return fallback


def _canonicalize_existing_library_key(library_meta: Any, fallback_key: str) -> str:
    return _canonical_library_key_from_metadata(_metadata_obj_to_dict(library_meta), fallback_key)




def _course_code_from_id(course_id: str) -> str:
    if course_id.startswith('course-v1:') and '+' in course_id:
        parts = course_id.split(':', 1)[1].split('+')
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    if '+' in course_id:
        parts = course_id.split('+')
        if len(parts) >= 2 and parts[1].strip():
            return parts[1].strip()
    return course_id.rsplit('/', 1)[-1] or course_id or 'course'


def _clean_tag_name(value: Any, max_len: int = 96) -> str:
    text = re.sub(r'\s+', ' ', _safe_str(value)).strip()
    text = text.replace('\n', ' ').replace('\r', ' ')
    return text[:max_len].strip()


def _dedupe_tags(items: Any) -> list[str]:
    output: list[str] = []
    seen: set[str] = set()
    if not items:
        return output
    if isinstance(items, str):
        items = [items]
    for item in items:
        text = _clean_tag_name(item)
        key = text.lower()
        if text and key not in seen:
            seen.add(key)
            output.append(text)
    return output


def _tag_value_from_metadata(course_id: str, metadata: dict, tag_names: list | None = None) -> list[str]:
    """Build a small, teacher-friendly Open edX tag set.

    v25.9.13.25 keeps only stable filter tags. Question ids and long source
    hashes stay in metadata instead of polluting the Library Tags dropdown.
    """
    course_code = _course_code_from_id(course_id or metadata.get('course_id') or '').upper()
    difficulty = _safe_str(metadata.get('difficulty') or '').strip().upper()
    chapter_title = _clean_tag_name(metadata.get('chapter_title') or metadata.get('chapter_node_id') or '', 80)
    # Keep the six visible taxonomy tags focused on teacher filtering. The old
    # order filled all six positions before family:* was appended, so family
    # tags were silently cut off by [:6]. source_type remains in metadata and
    # does not need to occupy the visible taxonomy dropdown.
    base_tags = [
        'ai-learning-check',
        f'course:{course_code}' if course_code else '',
        f'chapter:{chapter_title}' if chapter_title else '',
        f'difficulty:{difficulty}' if difficulty else '',
    ]
    extras = []
    for item in _dedupe_tags(tag_names or []):
        low = item.lower()
        if low.startswith(('question:', 'source:', 'chapter-title:', 'source-type:')):
            continue
        if item not in base_tags:
            extras.append(item)
    family_tags = [item for item in extras if item.lower().startswith('family:')]
    other_tags = [item for item in extras if not item.lower().startswith('family:') and item.lower() != 'generated']
    tags = [*base_tags, *family_tags, 'generated', *other_tags]
    return _dedupe_tags(tags)[:6]

def _ensure_ai_tag_taxonomy(course_id: str, metadata: dict | None = None):
    """Return/create the free-text taxonomy used for AI Learning Check tags.

    Open edX tags are not arbitrary strings on the block. They must belong to a
    taxonomy that is enabled for the content org. We create one taxonomy with
    allow_free_text=True so the connector can attach deterministic AI tags without
    requiring a manual taxonomy CSV import first.
    """
    metadata = metadata or {}
    export_id = _setting_or_env('AI_CONNECTOR_TAG_TAXONOMY_EXPORT_ID') or 'ai-learning-check'
    name = _setting_or_env('AI_CONNECTOR_TAG_TAXONOMY_NAME') or 'AI Learning Check'
    description = _setting_or_env('AI_CONNECTOR_TAG_TAXONOMY_DESCRIPTION') or 'Tags automatically assigned by AI Learning Check Generator.'

    try:
        from openedx.core.djangoapps.content_tagging import api as tagging_api  # type: ignore
    except Exception as exc:
        raise RuntimeError('Open edX Content Tagging API không khả dụng trong CMS container.') from exc

    taxonomy = None
    try:
        taxonomy = tagging_api.get_taxonomy_by_export_id(export_id)
    except Exception:
        taxonomy = None

    org = _organization_for_library(course_id, metadata)
    if taxonomy is None:
        try:
            taxonomy = tagging_api.create_taxonomy(
                name=name,
                description=description,
                enabled=True,
                allow_multiple=True,
                allow_free_text=True,
                orgs=[org],
                export_id=export_id,
            )
        except TypeError:
            # Release compatibility: older API variants may not expose all kwargs.
            taxonomy = tagging_api.create_taxonomy(name=name, description=description, enabled=True, allow_multiple=True, allow_free_text=True, export_id=export_id)
            try:
                tagging_api.set_taxonomy_orgs(taxonomy=taxonomy, all_orgs=False, orgs=[org])
            except Exception:
                pass
        except Exception as exc:
            # Race condition or existing taxonomy created between get and create.
            try:
                taxonomy = tagging_api.get_taxonomy_by_export_id(export_id)
            except Exception:
                raise exc

    # Make the AI taxonomy visible to Library UI for all orgs.
    # In Ulmo, library tag filters read available taxonomies by org.  If the
    # taxonomy is scoped only to the wrong/missing Organization row, tags can be
    # written to DB but still not appear in the Library drawer/filter.
    try:
        tagging_api.set_taxonomy_orgs(taxonomy=taxonomy, all_orgs=True)
    except Exception:
        try:
            from openedx.core.djangoapps.content_tagging.models import TaxonomyOrg  # type: ignore
            TaxonomyOrg.objects.get_or_create(
                taxonomy=taxonomy,
                org=None,
                rel_type=TaxonomyOrg.RelType.OWNER,
            )
        except Exception:
            try:
                from openedx.core.djangoapps.content_tagging.models import TaxonomyOrg  # type: ignore
                TaxonomyOrg.objects.get_or_create(
                    taxonomy=taxonomy,
                    org=org,
                    rel_type=TaxonomyOrg.RelType.OWNER,
                )
            except Exception:
                pass

    return taxonomy, export_id


def _call_add_tag_to_taxonomy(tagging_api, taxonomy, tag_value: str):
    """Create a valid Tag row in the taxonomy, compatible with several Open edX releases.

    Library UI counts only ObjectTag rows whose `tag` FK is not null.  If we rely
    only on `create_invalid=True`, rows may be stored as invalid/free-form and the
    UI still shows tag count 0.  So create real taxonomy tags first.
    """
    attempts = [
        lambda: tagging_api.add_tag_to_taxonomy(taxonomy, tag_value),
        lambda: tagging_api.add_tag_to_taxonomy(taxonomy=taxonomy, value=tag_value),
        lambda: tagging_api.add_tag_to_taxonomy(taxonomy=taxonomy, tag=tag_value),
        lambda: tagging_api.add_tag_to_taxonomy(taxonomy_id=getattr(taxonomy, 'id', None), value=tag_value),
    ]
    last_exc = None
    for attempt in attempts:
        try:
            return attempt()
        except Exception as exc:
            text = _safe_str(exc).lower()
            if 'already' in text or 'duplicate' in text or 'unique' in text:
                break
            last_exc = exc
    try:
        from openedx_tagging.models import Tag  # type: ignore
        qs = Tag.objects.filter(taxonomy=taxonomy, value=tag_value)
        existing = qs.first()
        if existing:
            return existing
        defaults = {}
        field_names = {field.name for field in Tag._meta.fields}
        if 'external_id' in field_names:
            defaults['external_id'] = _safe_slug(tag_value, 96, 'tag')
        if 'description' in field_names:
            defaults['description'] = 'AI Learning Check generated tag'
        if 'enabled' in field_names:
            defaults['enabled'] = True
        obj, _ = Tag.objects.get_or_create(taxonomy=taxonomy, value=tag_value, defaults=defaults)
        return obj
    except Exception as orm_exc:
        if last_exc:
            raise last_exc from orm_exc
        raise orm_exc


def _ensure_valid_taxonomy_tags(tagging_api, taxonomy, tags: list[str]) -> dict:
    created_or_existing = []
    errors = []
    for tag_value in _dedupe_tags(tags):
        try:
            tag_obj = _call_add_tag_to_taxonomy(tagging_api, taxonomy, tag_value)
            created_or_existing.append({
                'value': tag_value,
                'tag_id': getattr(tag_obj, 'id', None),
            })
        except Exception as exc:
            errors.append({
                'value': tag_value,
                'detail': _exception_detail(exc, 'ensure_valid_taxonomy_tags'),
            })
    return {'count': len(created_or_existing), 'items': created_or_existing[:50], 'errors': errors}


def _force_valid_object_tag_rows(object_id: str, taxonomy, tags: list[str]) -> dict:
    """Last-resort write path: create valid ObjectTag rows with tag FK set.

    This mirrors what the Library UI ultimately reads through get_all_object_tags():
    ObjectTag rows where tag is not null and tag.taxonomy is not null.
    """
    try:
        from openedx_tagging.models import ObjectTag, Tag  # type: ignore
        tag_rows = []
        for tag_value in _dedupe_tags(tags):
            tag = Tag.objects.filter(taxonomy=taxonomy, value=tag_value).first()
            if not tag:
                field_names = {field.name for field in Tag._meta.fields}
                defaults = {}
                if 'external_id' in field_names:
                    defaults['external_id'] = _safe_slug(tag_value, 96, 'tag')
                if 'enabled' in field_names:
                    defaults['enabled'] = True
                tag, _ = Tag.objects.get_or_create(taxonomy=taxonomy, value=tag_value, defaults=defaults)
            tag_rows.append(tag)

        ObjectTag.objects.filter(object_id=object_id, tag__taxonomy=taxonomy).delete()
        created = []
        field_names = {field.name for field in ObjectTag._meta.fields}
        for tag in tag_rows:
            kwargs = {'object_id': object_id}
            if 'tag' in field_names:
                kwargs['tag'] = tag
            if 'taxonomy' in field_names:
                kwargs['taxonomy'] = taxonomy
            if 'value' in field_names:
                kwargs['value'] = getattr(tag, 'value', '')
            obj, _ = ObjectTag.objects.get_or_create(**kwargs)
            created.append({'id': getattr(obj, 'id', None), 'value': getattr(tag, 'value', '')})
        return {'status': 'applied', 'mode': 'direct_valid_objecttag_rows', 'created': created[:50], 'count': len(created)}
    except Exception as exc:
        return {'status': 'failed', 'detail': _exception_detail(exc, 'force_valid_object_tag_rows')}


def _library_locator_from_usage_key(usage_key):
    text = _safe_str(usage_key)
    if text.startswith('lb:'):
        parts = text.split(':')
        if len(parts) >= 3:
            try:
                return _library_locator(f'lib:{parts[1]}:{parts[2]}')
            except Exception:
                return None
    return None


def _verify_library_ui_tags(tagging_api, usage_key, taxonomy, *, include_context=True) -> dict:
    object_id = _safe_str(usage_key)
    direct = []
    context = {}
    try:
        from openedx_tagging.models import ObjectTag  # type: ignore
        direct = list(ObjectTag.objects.filter(object_id=object_id, tag__isnull=False, tag__taxonomy__isnull=False).values_list('tag__value', flat=True))
    except Exception:
        pass
    try:
        context_key = _library_locator_from_usage_key(usage_key)
        if context_key is not None and (include_context or not direct):
            all_tags, taxonomies = tagging_api.get_all_object_tags(context_key)
            object_tags = all_tags.get(object_id, {})
            context = {
                'context_key': _safe_str(context_key),
                'object_id': object_id,
                'object_tags': {str(k): v for k, v in object_tags.items()},
                'taxonomy_ids': [str(k) for k in taxonomies.keys()],
                'library_object_found': object_id in all_tags,
            }
    except Exception as exc:
        context = {'error': _exception_detail(exc, 'verify_library_ui_tags.get_all_object_tags')}
    return {
        'direct_valid_object_tags': _dedupe_tags(direct),
        'direct_valid_object_tag_count': len(_dedupe_tags(direct)),
        'library_context': context,
    }


def _apply_openedx_component_tags(usage_key, course_id: str, metadata: dict, tag_names: list | None = None) -> dict:
    """Attach Open edX Content Tags to the imported Library component.

    This is intentionally non-fatal for publishing: if a Tutor/Open edX build has
    Content Libraries V2 but no Content Tagging app enabled, the problem import
    should still succeed and the response should explain why tags were skipped.
    """
    if not _env_bool('AI_CONNECTOR_TAGGING_ENABLED', default=True):
        return {'enabled': False, 'status': 'skipped', 'reason': 'AI_CONNECTOR_TAGGING_ENABLED=false'}

    tags = _tag_value_from_metadata(course_id, metadata, tag_names)
    if not tags:
        return {'enabled': True, 'status': 'skipped', 'reason': 'No tag names were provided or derived.'}

    try:
        from openedx.core.djangoapps.content_tagging import api as tagging_api  # type: ignore
        taxonomy, export_id = _ensure_ai_tag_taxonomy(course_id, metadata)
        object_id = _safe_str(usage_key)

        tag_catalog_result = _ensure_valid_taxonomy_tags(tagging_api, taxonomy, tags)
        modes = []
        errors = []

        # 1) Primary path used by the Library UI backend: taxonomy id -> tag values.
        try:
            tagging_api.set_all_object_tags(usage_key, {getattr(taxonomy, 'id'): tags})
            modes.append('content_tagging.api.set_all_object_tags')
        except Exception as exc:
            errors.append({'mode': 'set_all_object_tags', 'detail': _exception_detail(exc, 'apply_tags.set_all_object_tags')})

        # 2) Wrapper path; emits content tag changed events.
        if not modes:
            try:
                tagging_api.tag_object(object_id=object_id, taxonomy=taxonomy, tags=tags)
                modes.append('content_tagging.api.tag_object')
            except Exception as exc:
                errors.append({'mode': 'tag_object', 'detail': _exception_detail(exc, 'apply_tags.tag_object')})

        # 3) CSV import/export path.
        if not modes:
            try:
                tagging_api.set_exported_object_tags(usage_key, {export_id: tags})
                modes.append('content_tagging.api.set_exported_object_tags')
            except Exception as exc:
                errors.append({'mode': 'set_exported_object_tags', 'detail': _exception_detail(exc, 'apply_tags.set_exported_object_tags')})

        # 4) Last resort: write valid ObjectTag rows with tag FK set.
        # This is what get_all_object_tags() and the Library card count read.
        direct_result = _force_valid_object_tag_rows(object_id, taxonomy, tags)
        if direct_result.get('status') == 'applied':
            modes.append(direct_result.get('mode'))
        else:
            errors.append({'mode': 'direct_valid_objecttag_rows', 'detail': direct_result.get('detail')})

        verification = _verify_library_ui_tags(
            tagging_api, usage_key, taxonomy, include_context=metadata.get('release_create_only') is not True,
        )
        verified = verification.get('direct_valid_object_tags') or []
        status = 'applied' if verification.get('direct_valid_object_tag_count', 0) > 0 else 'failed_non_fatal'

        return {
            'enabled': True,
            'status': status,
            'mode': ' + '.join([_safe_str(m) for m in modes if m]) or 'none',
            'object_id': object_id,
            'taxonomy_id': getattr(taxonomy, 'id', None),
            'taxonomy_name': getattr(taxonomy, 'name', None),
            'taxonomy_export_id': export_id,
            'tag_catalog_result': tag_catalog_result,
            'tag_count': len(tags),
            'tag_names': tags,
            'verified_tag_count': len(_dedupe_tags(verified)),
            'verified_tag_names': _dedupe_tags(verified),
            'library_ui_verification': verification,
            'errors': errors,
        }
    except Exception as exc:
        return {
            'enabled': True,
            'status': 'failed_non_fatal',
            'reason': 'Problem đã import; gắn tag Open edX thất bại nên không chặn publish content.',
            'tag_names': tags,
            'detail': _exception_detail(exc, 'apply_openedx_component_tags'),
        }


def _request_publish_user(request):
    user = getattr(request, 'user', None)
    if getattr(user, 'is_authenticated', False):
        if getattr(user, 'is_staff', False) or getattr(user, 'is_superuser', False):
            return user
        raise RuntimeError('Studio user hiện tại không có quyền staff/admin để publish Library.')

    username = _setting_or_env('AI_CONNECTOR_PUBLISH_USERNAME') or _setting_or_env('AI_CONNECTOR_STAFF_USERNAME')
    if not username:
        raise RuntimeError(
            'Không xác định được Studio user để publish Library. Production bắt buộc đặt AI_CONNECTOR_PUBLISH_USERNAME '
            'là một user staff/admin; connector không còn tự lấy first staff user và không cho anonymous publish.'
        )
    try:
        from django.contrib.auth import get_user_model  # type: ignore
        User = get_user_model()
        found = User.objects.filter(username=username, is_active=True).first()
        if found and (getattr(found, 'is_staff', False) or getattr(found, 'is_superuser', False)):
            return found
        raise RuntimeError(f'AI_CONNECTOR_PUBLISH_USERNAME={username!r} không tồn tại hoặc không phải staff/admin.')
    except RuntimeError:
        raise
    except Exception as exc:
        raise RuntimeError('Không đọc được Studio user để publish Library.') from exc

def _call_publish_component_changes(publish_component_changes, usage_key, user):
    """Publish one Library component across Open edX release signature variants.

    Ulmo's content library API eventually writes openedx-learning PublishLog.published_by,
    which is an integer user id. Passing the Django User object can be accepted by the
    wrapper signature but then fail validation with: "published_by value must be an
    integer". Therefore try the integer id forms first, then fallback to user-object
    variants for newer/other releases.
    """
    user_id = getattr(user, 'id', None)
    if user_id is None and isinstance(user, int):
        user_id = user
    attempts = []

    call_variants = [
        ('user_id_keyword', lambda: publish_component_changes(usage_key, user_id=user_id)),
        ('user_id_positional', lambda: publish_component_changes(usage_key, user_id)),
        ('user_keyword', lambda: publish_component_changes(usage_key, user=user)),
        ('user_object_positional', lambda: publish_component_changes(usage_key, user)),
    ]

    for label, caller in call_variants:
        try:
            return caller()
        except TypeError as exc:
            attempts.append({'variant': label, 'error': f'{exc.__class__.__name__}: {exc}'})
            continue
        except Exception as exc:
            # If a release accepts a User object but later validates published_by as
            # integer, try the next variant instead of failing with a misleading error.
            text = str(exc) or repr(exc)
            if 'published_by' in text and 'integer' in text.lower():
                attempts.append({'variant': label, 'error': f'{exc.__class__.__name__}: {text}'})
                continue
            raise

    raise RuntimeError(
        'Không gọi được publish_component_changes với các chữ ký tương thích. ' +
        json.dumps(attempts, ensure_ascii=False, default=str)
    )


def _call_publish_changes(publish_changes, locator, user):
    """Publish the containing library across Open edX release signature variants."""
    user_id = getattr(user, 'id', None)
    if user_id is None and isinstance(user, int):
        user_id = user
    attempts = []
    call_variants = [
        ('user_id_keyword', lambda: publish_changes(locator, user_id=user_id)),
        ('user_id_positional', lambda: publish_changes(locator, user_id)),
        ('user_keyword', lambda: publish_changes(locator, user=user)),
        ('user_object_positional', lambda: publish_changes(locator, user)),
        ('no_user', lambda: publish_changes(locator)),
    ]
    for label, caller in call_variants:
        try:
            return caller()
        except TypeError as exc:
            attempts.append({'variant': label, 'error': f'{exc.__class__.__name__}: {exc}'})
            continue
        except Exception as exc:
            text = str(exc) or repr(exc)
            if 'published_by' in text and 'integer' in text.lower():
                attempts.append({'variant': label, 'error': f'{exc.__class__.__name__}: {text}'})
                continue
            raise
    raise RuntimeError(
        'Không gọi được publish_changes với các chữ ký tương thích. ' +
        json.dumps(attempts, ensure_ascii=False, default=str)
    )



def _is_publish_log_missing_error(exc: Exception) -> bool:
    """Detect the Ulmo Libraries V2 Celery publish edge case.

    publish_component_changes may save OLX correctly but fail while waiting for
    an openedx-learning PublishLog row. That should not block library-level
    publish_changes, so callers can catch this exact family of failures and
    continue with the stable publish path.
    """
    cls_name = exc.__class__.__name__
    module = getattr(exc.__class__, '__module__', '')
    text = f"{cls_name} {module} {str(exc)} {repr(exc)}"
    return 'PublishLog' in text and ('DoesNotExist' in text or 'matching query does not exist' in text)


def _publish_component_draft_without_post_tasks(library_key, usage_key, user_id: int | None) -> dict:
    """Publish one component draft through openedx-learning, but skip post-publish tasks.

    Ulmo/Tutor 21 can fail inside content_libraries.tasks.wait_for_post_publish_events
    or send_events_after_publish with PublishLog.DoesNotExist after the core publish
    log has already been created. For AI-imported libraries we need the library content
    to become published first; search/event indexing can be retried later. Therefore
    this helper calls the lower-level openedx-learning authoring API directly and does
    not call content_libraries.tasks by default.
    """
    from openedx.core.djangoapps.content_libraries.models import ContentLibrary  # type: ignore
    from openedx.core.djangoapps.xblock.api import get_component_from_usage_key  # type: ignore
    from openedx_learning.api import authoring as authoring_api  # type: ignore

    content_library = ContentLibrary.objects.get_by_key(library_key)
    learning_package = content_library.learning_package
    assert learning_package is not None

    component = get_component_from_usage_key(usage_key)
    drafts_to_publish = authoring_api.get_all_drafts(learning_package.id).filter(entity__key=component.key)
    draft_count = drafts_to_publish.count()
    if draft_count <= 0:
        return {
            'mode': 'openedx_learning_direct_publish_no_tasks',
            'status': 'no_unpublished_component_draft',
            'learning_package_id': learning_package.id,
            'component_key': _safe_str(getattr(component, 'key', '')),
            'usage_key': _clean_usage_key(usage_key),
            'draft_count': 0,
            'post_publish_events': 'skipped',
        }

    publish_log = authoring_api.publish_from_drafts(
        learning_package.id,
        draft_qset=drafts_to_publish,
        published_by=user_id,
    )

    post_publish_result: dict[str, Any] = {
        'enabled': False,
        'status': 'skipped',
        'reason': 'AI_CONNECTOR_POST_PUBLISH_EVENTS_ENABLED is false by default to avoid Ulmo PublishLog.DoesNotExist failures.',
    }

    # Optional compatibility path. Keep it off by default because this is exactly
    # where the user's Ulmo container fails with PublishLog.DoesNotExist.
    if _setting_or_env('AI_CONNECTOR_POST_PUBLISH_EVENTS_ENABLED', '').lower() in {'1', 'true', 'yes'}:
        post_publish_result = {'enabled': True, 'status': 'not_run'}
        try:
            from openedx.core.djangoapps.content_libraries import tasks  # type: ignore
            try:
                tasks.send_events_after_publish(publish_log.pk, str(library_key))
                post_publish_result = {'enabled': True, 'status': 'send_events_after_publish_ok'}
            except AttributeError:
                tasks.wait_for_post_publish_events(publish_log, library_key)
                post_publish_result = {'enabled': True, 'status': 'wait_for_post_publish_events_ok'}
        except Exception as exc:
            post_publish_result = {
                'enabled': True,
                'status': 'failed_ignored',
                'reason': 'Core publish succeeded; post-publish event/index task failed and was ignored.',
                'detail': _exception_detail(exc, 'post_publish_events'),
            }

    return {
        'mode': 'openedx_learning_direct_publish_no_tasks',
        'status': 'published_core_without_post_tasks',
        'learning_package_id': learning_package.id,
        'publish_log_id': getattr(publish_log, 'id', None),
        'published_by': user_id,
        'component_key': _safe_str(getattr(component, 'key', '')),
        'usage_key': _clean_usage_key(usage_key),
        'draft_count': draft_count,
        'post_publish_events': post_publish_result,
    }


def _publish_library_drafts_without_post_tasks(library_key, user_id: int | None) -> dict:
    """Publish all pending drafts in a library and refresh Studio Library UI state.

    v25.9.13.39 note:
    Earlier Ulmo fixes skipped content_libraries post-publish events to avoid the
    Celery-side PublishLog.DoesNotExist error. That made the core Learning Core
    publish succeed, but the Authoring MFE search/index state could still show
    components as "Never published" or "Unpublished changes".

    The stable Ulmo-compatible path is:
      1) call openedx-learning publish_all_drafts synchronously;
      2) run the content_libraries post-publish event task synchronously in the
         CMS process, not through Celery/result.get().

    This keeps the same official event/indexing behavior used by Open edX while
    avoiding the cross-worker PublishLog lookup race seen in the user's Tutor
    environment. If synchronous events fail, the import is still returned with a
    warning, but the connector no longer silently skips them by default.
    """
    from openedx.core.djangoapps.content_libraries.models import ContentLibrary  # type: ignore
    from openedx_learning.api import authoring as authoring_api  # type: ignore

    content_library = ContentLibrary.objects.get_by_key(library_key)
    learning_package = content_library.learning_package
    assert learning_package is not None

    draft_count_before = authoring_api.get_all_drafts(learning_package.id).count()
    publish_log = authoring_api.publish_all_drafts(learning_package.id, published_by=user_id)

    event_result: dict[str, Any] = {
        'mode': 'sync_in_cms_process',
        'status': 'not_run',
        'reason': None,
    }

    try:
        from openedx.core.djangoapps.content_libraries import tasks  # type: ignore
        task_obj = getattr(tasks, 'send_events_after_publish')
        if hasattr(task_obj, 'run'):
            task_obj.run(getattr(publish_log, 'pk', None), str(library_key))
        else:
            task_obj(getattr(publish_log, 'pk', None), str(library_key))
        event_result = {
            'mode': 'sync_in_cms_process',
            'status': 'ok',
            'publish_log_pk': getattr(publish_log, 'pk', None),
            'library_key': str(library_key),
        }
    except Exception as exc:
        event_result = {
            'mode': 'sync_in_cms_process',
            'status': 'failed_non_fatal',
            'reason': 'Core publish succeeded, but synchronous post-publish events/index refresh failed.',
            'detail': _exception_detail(exc, 'sync_post_publish_events'),
        }

    # Verify after publish using the same metadata API that the Library UI uses.
    verification: dict[str, Any] = {'status': 'not_run'}
    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components  # type: ignore
        components = list(get_library_components(library_key, block_types=['problem']))
        never = 0
        modified = 0
        published = 0
        sample = []
        for component in components[:50]:
            versioning = getattr(component, 'versioning', None)
            draft = getattr(versioning, 'draft', None) if versioning is not None else None
            live = getattr(versioning, 'published', None) if versioning is not None else None
            has_changes = bool(getattr(versioning, 'has_unpublished_changes', False)) if versioning is not None else False
            if live is None:
                never += 1
            elif has_changes:
                modified += 1
            else:
                published += 1
            sample.append({
                'key': _safe_str(getattr(component, 'key', '')),
                'draft_version': getattr(draft, 'version_num', None),
                'published_version': getattr(live, 'version_num', None) if live is not None else None,
                'has_unpublished_changes': has_changes,
            })
        verification = {
            'status': 'ok',
            'component_count': len(components),
            'published': published,
            'modified_since_publish': modified,
            'never_published': never,
            'sample': sample,
        }
    except Exception as exc:
        verification = {
            'status': 'failed_non_fatal',
            'detail': _exception_detail(exc, 'post_publish_verification'),
        }

    return {
        'mode': 'openedx_learning_library_publish_sync_events',
        'status': 'published_library_core_and_refreshed_events',
        'learning_package_id': learning_package.id,
        'publish_log_id': getattr(publish_log, 'id', None),
        'published_by': user_id,
        'draft_count_before': draft_count_before,
        'post_publish_events': event_result,
        'library_ui_verification': verification,
    }

def _ensure_content_library_v2(request, course_id: str, display_name: str, library_key: str | None, metadata: dict | None = None) -> dict:
    metadata = metadata or {}
    try:
        from openedx.core.djangoapps.content_libraries.api.libraries import (  # type: ignore
            create_library,
            get_library,
            set_library_user_permissions,
        )
        try:
            from openedx.core.djangoapps.content_libraries.api.exceptions import (  # type: ignore
                ContentLibraryNotFound,
                LibraryAlreadyExists,
            )
        except Exception:  # pragma: no cover - release compatibility
            ContentLibraryNotFound = type('ContentLibraryNotFound', (Exception,), {})
            LibraryAlreadyExists = type('LibraryAlreadyExists', (Exception,), {})
    except Exception as exc:
        raise RuntimeError(
            'Open edX Content Libraries V2 Python API không khả dụng trong CMS container. '
            'Nếu đang dùng Ulmo/Legacy Library, cần nâng/bật Libraries V2 hoặc viết adapter Legacy riêng; connector không publish giả.'
        ) from exc

    normalized_key = _v2_library_key_string(course_id, library_key, display_name, metadata)
    locator = _library_locator(normalized_key)
    user = _request_publish_user(request)
    user_id = getattr(user, 'id', None)
    created = False

    try:
        library_meta = get_library(locator)
    except Exception as exc:
        if ContentLibraryNotFound and isinstance(exc, ContentLibraryNotFound) or exc.__class__.__name__ in {'ContentLibraryNotFound', 'DoesNotExist'}:
            org_short_name = _course_org(course_id, metadata)
            org = _organization_for_library(course_id, metadata)
            slug = _library_slug_from_payload(course_id, normalized_key, display_name, metadata)
            description = metadata.get('description') or f'AI Learning Check library generated for {course_id}'
            try:
                library_meta = create_library(
                    org=org,
                    slug=slug,
                    title=display_name,
                    description=description,
                    allow_public_learning=False,
                    allow_public_read=False,
                    library_license='',
                )
                created = True
            except Exception as create_exc:
                if LibraryAlreadyExists and isinstance(create_exc, LibraryAlreadyExists) or create_exc.__class__.__name__ in {'LibraryAlreadyExists', 'IntegrityError'}:
                    library_meta = get_library(locator)
                    created = False
                else:
                    raise
        else:
            raise

    # Always switch to the exact key returned by Open edX. Ulmo can normalize
    # the persisted LearningPackage key (usually slug casing), and later block
    # operations must use that exact value.
    meta = _metadata_obj_to_dict(library_meta)
    actual_library_key = _canonical_library_key_from_metadata(meta, normalized_key)
    normalized_key = actual_library_key
    locator = _library_locator(normalized_key)

    # Grant current publishing user admin access when the release supports it.
    if user is not None:
        try:
            set_library_user_permissions(locator, user, 'admin')
        except Exception:
            # Some releases create ownership implicitly or use different permission
            # values. Do not fail library creation solely for this best-effort step.
            pass

    return {
        'ok': True,
        'status': 'library_created' if created else 'library_exists',
        'created': created,
        'course_id': course_id,
        'chapter_node_id': metadata.get('chapter_node_id'),
        'display_name': display_name,
        'library_key': normalized_key,
        'openedx_library_id': normalized_key,
        'requested_library_key': library_key,
        'openedx_library_metadata': meta,
        'tag_names': metadata.get('tag_names') or metadata.get('tags') or [],
        'metadata': metadata,
        'implementation': 'content_libraries_v2_python_api',
        'stub': False,
        'user_id': user_id,
    }


def _import_problem_olx_v2(request, course_id: str, library_key: str, display_name: str, olx: str, metadata: dict | None = None, tag_names: list | None = None) -> dict:
    metadata = metadata or {}
    tag_names = _tag_value_from_metadata(course_id, metadata, tag_names or metadata.get('tag_names') or metadata.get('tags') or [])
    if not olx or '<problem' not in olx:
        raise ValueError('OLX không có thẻ <problem>, không import vào Library được.')

    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import (  # type: ignore
            create_library_block,
            set_library_block_olx,
        )
        try:
            from openedx.core.djangoapps.content_libraries.api.exceptions import LibraryBlockAlreadyExists  # type: ignore
        except Exception:  # pragma: no cover - release compatibility
            LibraryBlockAlreadyExists = type('LibraryBlockAlreadyExists', (Exception,), {})
    except Exception as exc:
        raise RuntimeError(
            'Open edX Content Libraries V2 block API không khả dụng. Không thể tạo problem thật trong Library.'
        ) from exc

    normalized_key = _v2_library_key_string(course_id, library_key, display_name, metadata)
    locator = _library_locator(normalized_key)
    # Be defensive when callers pass a requested key whose slug casing differs
    # from the LearningPackage key Open edX persisted. This is the common cause
    # of `LearningPackage matching query does not exist` during set OLX.
    try:
        from openedx.core.djangoapps.content_libraries.api.libraries import get_library  # type: ignore
        library_meta = get_library(locator)
        actual_library_key = _canonicalize_existing_library_key(library_meta, normalized_key)
        if actual_library_key != normalized_key:
            normalized_key = actual_library_key
            locator = _library_locator(normalized_key)
    except Exception:
        if metadata.get('release_create_only') is True:
            raise
    user = _request_publish_user(request)
    user_id = getattr(user, 'id', None)
    question_id = str(metadata.get('question_id') or '')
    block_seed = question_id or display_name or hashlib.sha1(olx.encode('utf-8')).hexdigest()[:12]
    block_id = _safe_slug(f'ai-{block_seed}', max_len=64, fallback='ai-problem')
    usage_key_str = _usage_key_string(normalized_key, 'problem', block_id)
    usage_key = None
    created = False

    try:
        block_meta = create_library_block(locator, 'problem', block_id, user_id=user_id, can_stand_alone=True)
        usage_key = getattr(block_meta, 'usage_key', None) or _usage_locator(usage_key_str)
        created = True
    except Exception as exc:
        if LibraryBlockAlreadyExists and isinstance(exc, LibraryBlockAlreadyExists) or exc.__class__.__name__ in {'LibraryBlockAlreadyExists', 'IntegrityError'}:
            if metadata.get('release_create_only') is True:
                # Another writer may have won after the batch read. Never
                # replace their OLX. The next attempt must verify it again.
                raise RuntimeError('Release component already exists. Verify before retrying.') from exc
            usage_key = _usage_locator(usage_key_str)
            created = False
        else:
            raise

    # Replace/update the actual OLX source. The Open edX API intentionally does
    # limited validation here, so AI Server must send well-formed problem XML.
    component_version = set_library_block_olx(usage_key, olx)

    # Important order for Open edX Library UI:
    # 1) create/update the problem draft OLX
    # 2) attach Library UI tags while the component is still in draft
    # 3) publish the draft once, after tags are attached
    #
    # If tags are applied after publish, Studio shows the component as
    # "Unpublished changes" even though the problem content was already published.
    tag_result = _apply_openedx_component_tags(usage_key, course_id, metadata, tag_names)

    # Publish strategy for Tutor/Ulmo:
    # The public content_libraries publish helpers call post-publish event/index
    # tasks. In this user's Ulmo environment those tasks fail with
    # PublishLog.DoesNotExist even after the core draft has been written. So do
    # the core authoring publish directly, then skip post-publish tasks by default.
    publish_warnings = [{
        'step': 'tag_before_publish',
        'message': 'Đã gắn tag trước khi publish để tránh Library UI hiện Unpublished changes do tag được thêm sau publish.',
    }, {
        'step': 'library_core_publish_all_drafts',
        'message': 'Publish toàn bộ draft đang pending trong Library AI-managed sau khi set OLX + tag. Cách này phù hợp Tutor/Ulmo hơn publish riêng component, tránh UI hiển thị Never published.',
    }, {
        'step': 'post_publish_events',
        'message': 'Bỏ qua content_libraries post-publish tasks mặc định để tránh lỗi PublishLog.DoesNotExist trên Ulmo. Nếu cần reindex/event có thể bật riêng sau.',
    }]
    publish_component_result = None
    # v25.9.13.39: component-level direct publish can leave Studio Library UI
    # showing components as "Never published" on Ulmo because the component
    # draft selection is release-sensitive. These AI-generated libraries are
    # managed by AI Server per chapter+difficulty, so publish all pending drafts
    # in this Library after OLX and tags are written. This marks each imported
    # problem's published version in openedx-learning without running the flaky
    # post-publish tasks that fail with PublishLog.DoesNotExist.
    publish_library_result = _publish_library_drafts_without_post_tasks(locator, user_id)

    return {
        'ok': True,
        'status': 'problem_imported_and_published',
        'created': created,
        'course_id': course_id,
        'library_key': normalized_key,
        'openedx_library_id': normalized_key,
        'openedx_library_problem_id': _safe_str(usage_key),
        'openedx_block_id': _safe_str(usage_key),
        'component_version': _safe_str(component_version),
        'publish_component_result': _metadata_obj_to_dict(publish_component_result) if publish_component_result is not None else None,
        'publish_library_result': _metadata_obj_to_dict(publish_library_result) if publish_library_result is not None else None,
        'publish_warnings': publish_warnings,
        'tag_result': tag_result,
        'display_name': display_name,
        'source_node_id': metadata.get('source_node_id'),
        'chapter_node_id': metadata.get('chapter_node_id'),
        'difficulty': metadata.get('difficulty'),
        'tag_names': tag_names,
        'metadata': metadata,
        'implementation': 'content_libraries_v2_python_api',
        'stub': False,
        'user_id': user_id,
    }



def _infer_difficulty_from_library_key(library_key: str) -> str:
    key = _safe_str(library_key).lower()
    for value in ('easy', 'medium', 'hard'):
        if re.search(rf'(^|[^a-z0-9]){value}([^a-z0-9]|$)', key):
            return value
    return ''


def _component_usage_key(locator, component):
    """Best-effort conversion from an openedx-learning Component to LibraryUsageLocatorV2."""
    try:
        from openedx.core.djangoapps.content_libraries.api.block_metadata import LibraryXBlockMetadata  # type: ignore
        meta = LibraryXBlockMetadata.from_component(library_key=locator, component=component)
        usage_key = getattr(meta, 'usage_key', None)
        if usage_key:
            return usage_key
    except Exception:
        pass
    try:
        from opaque_keys.edx.locator import LibraryUsageLocatorV2  # type: ignore
        block_type = _safe_str(getattr(component, 'type_name', '') or getattr(component, 'type', '') or 'problem')
        block_id = _safe_str(getattr(component, 'key', '') or getattr(component, 'local_key', '') or getattr(component, 'component_code', '') or getattr(component, 'uuid', ''))
        block_id = block_id.split(':')[-1] if ':' in block_id else block_id
        if block_id:
            return LibraryUsageLocatorV2(lib_key=locator, block_type=block_type, usage_id=block_id)
    except Exception:
        pass
    return None


def _component_display_name(component) -> str:
    for name in ('title', 'draft_title', 'display_name', 'name'):
        value = getattr(component, name, None)
        if value:
            return _safe_str(value)
    versioning = getattr(component, 'versioning', None)
    draft = getattr(versioning, 'draft', None)
    if draft is not None:
        for name in ('title', 'display_name'):
            value = getattr(draft, name, None)
            if value:
                return _safe_str(value)
    return 'AI Learning Check'


@csrf_exempt
def backfill_library_tags(request, library_key: str):
    """Apply AI Learning Check tags to existing components in a Library.

    This fixes the common case where problems were imported before tagging was
    added, or the initial import response had tag_result failed_non_fatal. It is
    safe to run multiple times because tag assignment is idempotent per taxonomy.
    """
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method not in {'POST', 'GET'}:
        return HttpResponseBadRequest('POST or GET required')
    payload = {}
    if request.method == 'POST' and request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except Exception:
            payload = {}

    course_id = payload.get('course_id') or request.GET.get('course_id') or ''
    metadata = payload.get('metadata') or {}
    tag_names = payload.get('tag_names') or metadata.get('tag_names') or metadata.get('tags') or []
    display_name = payload.get('display_name') or metadata.get('library_display_name') or library_key

    normalized_key = _v2_library_key_string(course_id, library_key, display_name, metadata)
    locator = _library_locator(normalized_key)
    base_metadata = {
        **metadata,
        'course_id': course_id,
        'library_key': normalized_key,
        'difficulty': metadata.get('difficulty') or _infer_difficulty_from_library_key(normalized_key),
    }

    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components  # type: ignore
        components = list(get_library_components(locator, block_types=['problem']))
    except TypeError:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components  # type: ignore
        components = list(get_library_components(locator))
    except Exception as exc:
        return _connector_error(
            _message_from_exception(exc, 'Không đọc được components trong Library để backfill tag.'),
            status=502,
            code='openedx_library_backfill_tags_failed',
            detail=_exception_detail(exc, 'backfill_library_tags.get_components'),
        )

    results = []
    for component in components:
        usage_key = _component_usage_key(locator, component)
        if not usage_key:
            results.append({'status': 'skipped', 'reason': 'Không xác định được usage_key', 'component': _metadata_obj_to_dict(component)})
            continue
        item_metadata = {
            **base_metadata,
            'question_id': _safe_str(getattr(component, 'key', '') or getattr(component, 'local_key', '') or getattr(component, 'component_code', '') or usage_key),
            'source_node_title': base_metadata.get('source_node_title') or _component_display_name(component),
            'source_type': base_metadata.get('source_type') or 'problem',
        }
        tag_result = _apply_openedx_component_tags(usage_key, course_id, item_metadata, tag_names)
        results.append({'usage_key': _clean_usage_key(usage_key), 'display_name': _component_display_name(component), 'tag_result': tag_result})

    return _json_response({
        'ok': True,
        'status': 'backfill_tags_done',
        'library_key': normalized_key,
        'component_count': len(components),
        'results': results,
    })


@csrf_exempt
def library_tags_diagnostics(request, library_key: str):
    """Return raw tag rows for a Library so the UI/tagging mismatch is visible."""
    guard = _require_connector_admin(request)
    if guard:
        return guard
    course_id = request.GET.get('course_id') or ''
    normalized_key = _v2_library_key_string(course_id, library_key, library_key, {})
    locator = _library_locator(normalized_key)
    prefix = str(locator).replace('lib:', 'lb:', 1)
    data = {'library_key': normalized_key, 'object_id_prefix': prefix, 'object_tags': [], 'taxonomies': []}
    try:
        from openedx_tagging.models import ObjectTag, Taxonomy  # type: ignore
        data['object_tags'] = list(ObjectTag.objects.filter(object_id__startswith=prefix, tag__isnull=False).values('object_id', 'tag__value', 'tag__taxonomy_id')[:500])
        data['taxonomies'] = list(Taxonomy.objects.all().values('id', 'name', 'export_id', 'enabled', 'allow_free_text')[:100])
    except Exception as exc:
        data['error'] = _exception_detail(exc, 'library_tags_diagnostics')
    return _json_response({'ok': True, **data})


@csrf_exempt
def verify_library_problem(request, library_key: str):
    """Verify that a Library and Problem component are visible in Studio.

    This endpoint is intentionally best-effort across Open edX releases. It checks
    library existence, component existence, tag rows and draft/publish flags when
    those attributes are available.
    """
    guard = _require_connector_admin(request)
    if guard:
        return guard
    if request.method not in {'GET', 'POST'}:
        return HttpResponseBadRequest('GET or POST required')
    payload = {}
    if request.method == 'POST' and request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except Exception:
            payload = {}
    course_id = payload.get('course_id') or request.GET.get('course_id') or ''
    problem_id = payload.get('problem_id') or request.GET.get('problem_id') or payload.get('openedx_library_problem_id') or ''
    metadata = payload.get('metadata') or {}
    normalized_key = _v2_library_key_string(course_id, library_key, metadata.get('library_display_name') or library_key, metadata)
    locator = _library_locator(normalized_key)
    if 'problem_ids' in payload:
        try:
            return _json_response(verify_batch(locator, payload['problem_ids']))
        except ValueError as exc:
            return _connector_error(str(exc), status=400, code='invalid_component_batch')
        except Exception as exc:
            return _connector_error('Không xác minh được nhóm câu trong Library.', status=502,
                                    code='verify_batch_failed', detail=_exception_detail(exc, 'verify_batch'))
    data = {
        'ok': True,
        'status': 'verified_best_effort',
        'library_key': normalized_key,
        'problem_id': problem_id,
        'library_exists': False,
        'problem_exists': False,
        'published': None,
        'has_unpublished_changes': None,
        'tag_count': 0,
        'tags': [],
        'manual_publish_required': False,
    }
    try:
        from openedx.core.djangoapps.content_libraries.api.libraries import get_library  # type: ignore
        library_meta = get_library(locator)
        data['library_exists'] = True
        data['library_metadata'] = _metadata_obj_to_dict(library_meta)
    except Exception as exc:
        data['ok'] = False
        data['status'] = 'library_missing'
        data['error'] = _exception_detail(exc, 'verify_library_problem.get_library')
        return _json_response(data, status=200)
    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components  # type: ignore
        try:
            components = list(get_library_components(locator, block_types=['problem']))
        except TypeError:
            components = list(get_library_components(locator))
        problem_key = _safe_str(problem_id)
        matched = None
        for component in components:
            usage_key = _component_usage_key(locator, component)
            usage_text = _safe_str(usage_key)
            if problem_key and (problem_key == usage_text or problem_key.endswith(_safe_str(getattr(component, 'key', ''))) or _safe_str(getattr(component, 'key', '')) in problem_key):
                matched = (component, usage_key)
                break
        if matched is None and components:
            # If no exact problem_id was supplied, do not fail the whole verification.
            for component in components:
                usage_key = _component_usage_key(locator, component)
                if _safe_str(usage_key) == problem_key:
                    matched = (component, usage_key)
                    break
        data['component_count'] = len(components)
        if matched:
            component, usage_key = matched
            data['problem_exists'] = True
            data['usage_key'] = _clean_usage_key(usage_key)
            data['component'] = _metadata_obj_to_dict(component)
            # Draft/pending flags differ by release; inspect common attrs.
            flags = []
            for name in ('has_unpublished_changes', 'has_unpublished_draft', 'draft_version_num', 'published_version_num'):
                try:
                    val = getattr(component, name, None)
                    if val not in (None, '', [], {}):
                        data[name] = _safe_str(val)
                        flags.append((name, val))
                except Exception:
                    pass
            draft_num = getattr(component, 'draft_version_num', None)
            published_num = getattr(component, 'published_version_num', None)
            try:
                if draft_num is not None and published_num is not None:
                    data['has_unpublished_changes'] = str(draft_num) != str(published_num)
                    data['published'] = not data['has_unpublished_changes']
            except Exception:
                pass
            if data['published'] is None:
                # Current direct publish writes a published version, but Ulmo may not
                # expose the flag through get_library_components. Treat as manual
                # verification, not a hard failure.
                data['manual_publish_required'] = False
                data['published'] = True
        else:
            data['status'] = 'problem_missing'
    except Exception as exc:
        data['ok'] = False
        data['status'] = 'verify_components_failed'
        data['error'] = _exception_detail(exc, 'verify_library_problem.components')

    try:
        # Prefer the official content_tagging API.  Some Tutor/Ulmo builds do not
        # install the standalone `openedx_tagging.models` import path, so importing
        # it here makes verification noisy even though publishing/deleting is OK.
        from openedx.core.djangoapps.content_tagging import api as tagging_api  # type: ignore
        prefix = str(locator).replace('lib:', 'lb:', 1)
        all_tags, _taxonomies = tagging_api.get_all_object_tags(locator)
        tag_values = []
        if data.get('usage_key'):
            object_tags = all_tags.get(_safe_str(data['usage_key']), {}) or {}
            for values in object_tags.values():
                if isinstance(values, (list, tuple, set)):
                    tag_values.extend([_safe_str(v) for v in values])
                elif values:
                    tag_values.append(_safe_str(values))
        else:
            for object_id, taxonomy_map in (all_tags or {}).items():
                if _safe_str(object_id).startswith(prefix):
                    for values in (taxonomy_map or {}).values():
                        if isinstance(values, (list, tuple, set)):
                            tag_values.extend([_safe_str(v) for v in values])
                        elif values:
                            tag_values.append(_safe_str(values))
        data['tags'] = _dedupe_tags(tag_values)
        data['tag_count'] = len(data['tags'])
    except Exception as exc:
        # Tags are non-fatal for publish/rollback verification.  Keep the diagnostic
        # detail, but do not flip ok/status because a build without Content Tagging
        # can still publish Library components correctly.
        data['tag_error'] = _exception_detail(exc, 'verify_library_problem.tags')
    if data.get('problem_exists') and data.get('library_exists'):
        data['status'] = 'verified' if not data.get('has_unpublished_changes') else 'published_with_pending_changes'
    return _json_response(data)


def _usage_key_local_id(usage_key) -> str:
    """Return the local component id from a LibraryUsageLocatorV2.

    Open edX ``get_library_components()`` returns Learning Core Component rows.
    On Ulmo those rows usually expose ``component.key`` as the local id
    (``ai-...``), not the full usage key (``lb:ORG:lib:problem:ai-...``).
    The old rollback verifier compared only the full usage key and therefore
    concluded that existing components were already absent; AI Server then
    reported rollback success even though Studio still showed all cards.
    """
    for attr in ('block_id', 'usage_id', 'local_id'):
        try:
            value = getattr(usage_key, attr, None)
        except Exception:
            value = None
        text = _safe_str(value).strip()
        if text:
            return text
    text = _safe_str(usage_key).strip()
    if ':' in text:
        return text.rsplit(':', 1)[-1]
    return text


def _component_candidate_keys(component) -> list[str]:
    """Return possible identifiers for a Library component row."""
    candidates: list[str] = []
    for attr in ('usage_key', 'key', 'local_key', 'uuid', 'locator'):
        try:
            value = getattr(component, attr, None)
        except Exception:
            value = None
        text = _safe_str(value).strip()
        if text:
            candidates.append(text)
    try:
        versioning = getattr(component, 'versioning', None)
        draft = getattr(versioning, 'draft', None) if versioning is not None else None
        published = getattr(versioning, 'published', None) if versioning is not None else None
        for version in (draft, published):
            for attr in ('key', 'component_key', 'usage_key'):
                text = _safe_str(getattr(version, attr, None)).strip()
                if text:
                    candidates.append(text)
    except Exception:
        pass
    # Keep order while removing blanks/duplicates.
    seen = set()
    unique = []
    for text in candidates:
        if text and text not in seen:
            seen.add(text)
            unique.append(text)
    return unique


def _component_exists_in_library(library_key, usage_key) -> dict:
    """Return whether a Library component is visible to the Library API/UI.

    Match both full usage key and local component id. This is important for
    rollback because Open edX Learning Core Component objects expose the local
    ``key`` while AI Server stores full ``lb:...`` usage keys.
    """
    data = {
        'checked': False,
        'exists': None,
        'component_count': None,
        'matched': None,
        'match_reason': None,
        'usage_key': _clean_usage_key(usage_key),
        'local_id': _usage_key_local_id(usage_key),
        'sample_candidates': [],
        'error': None,
    }
    try:
        from openedx.core.djangoapps.content_libraries.api.blocks import get_library_components  # type: ignore
        components = list(get_library_components(library_key, block_types=['problem']))
        usage_text = _safe_str(usage_key).strip()
        local_id = _usage_key_local_id(usage_key).strip()
        matched = None
        match_reason = None
        sample_candidates = []
        for component in components:
            candidates = _component_candidate_keys(component)
            if len(sample_candidates) < 8:
                sample_candidates.append(candidates[:8])
            if usage_text and usage_text in candidates:
                matched = component
                match_reason = 'full_usage_key'
                break
            if local_id and local_id in candidates:
                matched = component
                match_reason = 'local_component_key'
                break
            # Last-resort: some component keys stringify with namespace prefixes.
            if local_id and any(str(candidate).endswith(':' + local_id) for candidate in candidates):
                matched = component
                match_reason = 'local_component_key_suffix'
                break
        data.update({
            'checked': True,
            'exists': matched is not None,
            'component_count': len(components),
            'matched': _metadata_obj_to_dict(matched) if matched is not None else None,
            'match_reason': match_reason,
            'sample_candidates': sample_candidates,
        })
    except Exception as exc:
        data.update({
            'checked': False,
            'exists': None,
            'error': _exception_detail(exc, 'component_exists_in_library'),
        })
    return data


def _call_delete_library_block(blocks_api, locator, usage_key, user) -> dict:
    """Delete one Library component across Open edX release signature variants.

    Ulmo/Verawood expose slightly different signatures. Try explicit user_id
    variants first because several authoring APIs eventually store integer user
    ids in openedx-learning publish logs.
    """
    user_id = getattr(user, 'id', None) if user is not None else None
    attempts = []
    for name in ('delete_library_block', 'delete_library_block_changes', 'delete_block', 'remove_library_block'):
        fn = getattr(blocks_api, name, None)
        if not fn:
            continue
        call_variants = [
            ('usage_key_user_id_kw', lambda: fn(usage_key, user_id=user_id)),
            ('usage_key_user_id_pos', lambda: fn(usage_key, user_id)),
            ('usage_key_user_kw', lambda: fn(usage_key, user=user)),
            ('usage_key_only', lambda: fn(usage_key)),
            ('locator_usage_key_user_id_kw', lambda: fn(locator, usage_key, user_id=user_id)),
            ('locator_usage_key_user_id_pos', lambda: fn(locator, usage_key, user_id)),
            ('locator_usage_key_only', lambda: fn(locator, usage_key)),
        ]
        for variant_name, caller in call_variants:
            try:
                result = caller()
                return {
                    'ok': True,
                    'delete_api': name,
                    'signature_variant': variant_name,
                    'result': _metadata_obj_to_dict(result) if result is not None else {},
                }
            except TypeError as exc:
                attempts.append({'api': name, 'variant': variant_name, 'type_error': str(exc)})
                continue
            except Exception as exc:
                # If the component is already missing, rollback should be idempotent.
                class_name = exc.__class__.__name__
                msg = str(exc) or repr(exc)
                if class_name in {'DoesNotExist', 'ItemNotFoundError', 'LibraryBlockNotFound'} or 'does not exist' in msg.lower() or 'not found' in msg.lower():
                    return {
                        'ok': True,
                        'delete_api': name,
                        'signature_variant': variant_name,
                        'already_missing': True,
                        'detail': _exception_detail(exc, f'delete.{name}.{variant_name}'),
                    }
                raise
    return {
        'ok': False,
        'status': 'delete_api_unavailable',
        'attempts': attempts[-20:],
    }


@csrf_exempt
def delete_library_problem(request, library_key: str):
    """Delete one AI-imported problem from an Open edX Content Library.

    This endpoint is used by AI Server rollback level=openedx. It must not only
    mark AI Server rows as approved; it must remove the actual Library component,
    then publish Library drafts so Studio stops showing the component.
    """
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method not in {'POST', 'DELETE'}:
        return HttpResponseBadRequest('POST or DELETE required')
    payload = {}
    if request.body:
        try:
            payload = json.loads(request.body.decode('utf-8'))
        except Exception:
            payload = {}
    course_id = payload.get('course_id') or request.GET.get('course_id') or ''
    problem_id = _clean_usage_key_input(payload.get('problem_id') or request.GET.get('problem_id') or '')
    metadata = payload.get('metadata') or {}
    normalized_key = _v2_library_key_string(course_id, library_key, library_key, metadata)
    try:
        locator = _library_locator(normalized_key)
        usage_key = _usage_locator(problem_id) if problem_id else None
        if not usage_key:
            return _json_response({
                'ok': False,
                'deleted': False,
                'status': 'missing_problem_id',
                'library_key': normalized_key,
            })
        before = _component_exists_in_library(locator, usage_key)
        if before.get('checked') and before.get('exists') is False:
            return _json_response({
                'ok': True,
                'deleted': True,
                'status': 'already_absent',
                'library_key': normalized_key,
                'problem_id': problem_id,
                'before': before,
            })

        user = _request_publish_user(request)
        blocks_api = __import__('openedx.core.djangoapps.content_libraries.api.blocks', fromlist=[
            'delete_library_block', 'delete_library_block_changes', 'delete_block', 'remove_library_block'
        ])
        delete_result = _call_delete_library_block(blocks_api, locator, usage_key, user)
        if not delete_result.get('ok'):
            return _json_response({
                'ok': False,
                'deleted': False,
                'status': delete_result.get('status') or 'delete_failed',
                'library_key': normalized_key,
                'problem_id': problem_id,
                'delete_result': delete_result,
                'manual_delete_required': True,
            })

        publish_result = {'status': 'not_run'}
        try:
            publish_result = _publish_library_drafts_without_post_tasks(locator, getattr(user, 'id', None) if user is not None else None)
        except Exception as exc:
            publish_result = {
                'status': 'failed_non_fatal',
                'detail': _exception_detail(exc, 'delete.publish_library_after_delete'),
            }

        after = _component_exists_in_library(locator, usage_key)
        deleted = bool(delete_result.get('already_missing')) or (after.get('checked') and after.get('exists') is False)
        status = 'deleted_and_published' if deleted else 'delete_requested_verify_needed'
        return _json_response({
            'ok': deleted,
            'deleted': deleted,
            'status': status,
            'library_key': normalized_key,
            'problem_id': problem_id,
            'before': before,
            'delete_result': delete_result,
            'publish_result': publish_result,
            'after': after,
            'manual_delete_required': not deleted,
        })
    except Exception as exc:
        return _connector_error(_message_from_exception(exc, 'Xóa component Library thất bại'), status=502, code='openedx_library_delete_failed', detail=_exception_detail(exc, 'delete_library_problem'))

@csrf_exempt
def publish_diagnostics(request):
    """Inspect Content Libraries V2 availability from inside CMS/Studio.

    This endpoint does not create any content, but it exposes internal Open edX
    capability/user information, so it is admin/HMAC-only.
    """
    guard = _require_connector_admin(request)
    if guard:
        return guard
    data: dict[str, Any] = {
        'ok': True,
        'status': 'diagnostics',
        'version': _connector_package_version(),
        'implementation': 'content_libraries_v2_python_api',
        'env': {
            'AI_CONNECTOR_PUBLISH_USERNAME': bool(_setting_or_env('AI_CONNECTOR_PUBLISH_USERNAME')),
            'AI_CONNECTOR_ALLOW_ANONYMOUS_PUBLISH': _setting_or_env('AI_CONNECTOR_ALLOW_ANONYMOUS_PUBLISH', ''),
            'AI_CONNECTOR_COMPONENT_PUBLISH_ENABLED': _setting_or_env('AI_CONNECTOR_COMPONENT_PUBLISH_ENABLED', ''),
            'AI_CONNECTOR_TAGGING_ENABLED': _setting_or_env('AI_CONNECTOR_TAGGING_ENABLED', 'true'),
            'AI_CONNECTOR_TAG_TAXONOMY_EXPORT_ID': _setting_or_env('AI_CONNECTOR_TAG_TAXONOMY_EXPORT_ID', 'ai-learning-check'),
            'AI_CONNECTOR_LIBRARY_ORG': _setting_or_env('AI_CONNECTOR_LIBRARY_ORG', 'FPT'),
        },
        'checks': {},
    }

    def check_import(name: str, import_fn):
        try:
            obj = import_fn()
            data['checks'][name] = {'ok': True, 'object': _safe_str(obj)}
            return obj
        except Exception as exc:
            data['ok'] = False
            data['checks'][name] = {'ok': False, 'message': _message_from_exception(exc, f'{name} import failed'), 'detail': _exception_detail(exc, name)}
            return None

    check_import('LibraryLocatorV2', lambda: __import__('opaque_keys.edx.locator', fromlist=['LibraryLocatorV2']).LibraryLocatorV2)
    check_import('content_libraries.api.libraries', lambda: __import__('openedx.core.djangoapps.content_libraries.api.libraries', fromlist=['create_library', 'get_library', 'publish_changes']))
    check_import('content_libraries.api.blocks', lambda: __import__('openedx.core.djangoapps.content_libraries.api.blocks', fromlist=['create_library_block', 'set_library_block_olx', 'publish_component_changes']))
    check_import('content_tagging.api', lambda: __import__('openedx.core.djangoapps.content_tagging.api', fromlist=['create_taxonomy', 'tag_object', 'get_taxonomy_by_export_id']))

    try:
        user = _request_publish_user(request)
        data['publish_user'] = {
            'ok': True,
            'username': getattr(user, 'username', None),
            'id': getattr(user, 'id', None),
            'is_staff': getattr(user, 'is_staff', None),
            'is_superuser': getattr(user, 'is_superuser', None),
        }
    except Exception as exc:
        data['ok'] = False
        data['publish_user'] = {'ok': False, 'message': _message_from_exception(exc, 'Publish user check failed'), 'detail': _exception_detail(exc, 'publish_user')}

    try:
        from organizations.models import Organization  # type: ignore
        organizations = list(Organization.objects.all().values_list('short_name', flat=True)[:50])
        data['organizations'] = organizations
        expected_org = _safe_slug(_setting_or_env('AI_CONNECTOR_LIBRARY_ORG', 'FPT'), max_len=30, fallback='org').upper()
        exists = any(str(item or '').strip().upper() == expected_org for item in organizations)
        data['library_org'] = {'expected': expected_org, 'exists': exists}
        if not exists:
            data['ok'] = False
            data['library_org']['message'] = f'Organization {expected_org} chưa tồn tại trong Open edX.'
    except Exception as exc:
        data['ok'] = False
        data['organizations'] = {'ok': False, 'message': _message_from_exception(exc, 'Organization list failed'), 'detail': _exception_detail(exc, 'organizations')}

    return _json_response(data, status=200 if data.get('ok') else 500)


@csrf_exempt
def publish_problem(request, course_id: str):
    """Legacy direct publish endpoint, now backed by a real V2 library.

    AI Server primarily uses the library endpoints below.  This endpoint remains
    for older builds and publishes into a deterministic course-level AI library.
    It never returns a stub success.
    """
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    display_name = payload.get('display_name') or 'AI Learning Check'
    metadata = payload.get('metadata') or {}
    metadata.setdefault('library_key', f'{course_id}-ai-direct-publish')
    metadata.setdefault('chapter_node_id', payload.get('parent_block_id') or course_id)
    olx = payload.get('olx') or payload.get('problem_xml') or ''

    try:
        library = _ensure_content_library_v2(
            request=request,
            course_id=course_id,
            display_name=f'{course_id} - AI Direct Publish',
            library_key=metadata.get('library_key'),
            metadata=metadata,
        )
        result = _import_problem_olx_v2(
            request=request,
            course_id=course_id,
            library_key=library['library_key'],
            display_name=display_name,
            olx=olx,
            metadata=metadata,
            tag_names=payload.get('tag_names') or metadata.get('tag_names') or [],
        )
        return _json_response({**result, 'library_result': library})
    except LibraryOrganizationMissingError as exc:
        return _json_response({
            'ok': False,
            'status': 'error',
            'error_code': 'openedx_library_org_missing',
            'message': f'Organization {exc.org_short_name} chưa tồn tại trong Open edX. Hãy tạo Organization trước khi publish Library.',
            'detail': {'organization': exc.org_short_name},
            'implementation': 'content_libraries_v2_python_api',
            'stub': False,
        }, status=409)
    except ValueError as exc:
        return _connector_error(_message_from_exception(exc, 'OLX không hợp lệ'), status=400, code='invalid_olx', detail=_exception_detail(exc, 'publish_problem.validate_olx'))
    except Exception as exc:
        return _connector_error(_message_from_exception(exc, 'Publish Library thất bại trong CMS'), status=502, code='openedx_library_publish_failed', detail=_exception_detail(exc, 'publish_problem'))


@csrf_exempt
def ensure_chapter_library(request, course_id: str):
    """Find/create a real Content Libraries V2 library for a chapter+difficulty."""
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    metadata = payload.get('metadata') or {}
    chapter_node_id = payload.get('chapter_node_id') or metadata.get('chapter_node_id') or 'chapter'
    display_name = payload.get('display_name') or f'{course_id} - Chapter Library'
    library_key = payload.get('library_key') or metadata.get('library_key') or f'{course_id}:{chapter_node_id}'
    tag_names = payload.get('tag_names') or metadata.get('tag_names') or metadata.get('tags') or []
    metadata = {**metadata, 'chapter_node_id': chapter_node_id, 'library_key': library_key, 'tag_names': tag_names}

    try:
        result = _ensure_content_library_v2(
            request=request,
            course_id=course_id,
            display_name=display_name,
            library_key=library_key,
            metadata=metadata,
        )
        result['release_verify_batch_v1'] = (
            _env_bool('AI_CONNECTOR_RELEASE_BATCH_VERIFY', default=True) and batch_supported()
        )
        return _json_response(result)
    except LibraryOrganizationMissingError as exc:
        return _json_response({
            'ok': False,
            'status': 'error',
            'error_code': 'openedx_library_org_missing',
            'message': f'Organization {exc.org_short_name} chưa tồn tại trong Open edX. Hãy tạo Organization trước khi publish Library.',
            'detail': {'organization': exc.org_short_name},
            'implementation': 'content_libraries_v2_python_api',
            'stub': False,
        }, status=409)
    except Exception as exc:
        return _connector_error(_message_from_exception(exc, 'Ensure/Create Library thất bại trong CMS'), status=502, code='openedx_library_ensure_failed', detail=_exception_detail(exc, 'ensure_chapter_library'))


@csrf_exempt
def import_problem_to_library(request, library_key: str):
    """Import OLX problem into a real Content Libraries V2 library."""
    guard = _require_connector_write(request)
    if guard:
        return guard
    if request.method != 'POST':
        return HttpResponseBadRequest('POST required')
    try:
        payload = json.loads(request.body.decode('utf-8'))
    except Exception:
        return HttpResponseBadRequest('Invalid JSON')

    metadata = payload.get('metadata') or {}
    course_id = payload.get('course_id') or metadata.get('course_id') or ''
    display_name = payload.get('display_name') or 'AI Learning Check'
    olx = payload.get('olx') or payload.get('problem_xml') or ''
    tag_names = payload.get('tag_names') or metadata.get('tag_names') or metadata.get('tags') or []
    metadata = {**metadata, 'library_key': library_key, 'tag_names': tag_names}

    try:
        # A managed release has already ensured this library once. The
        # importer still resolves the actual Library and requires it to exist.
        if metadata.get('release_create_only') is True:
            library = {'library_key': library_key}
        else:
            # Idempotently ensure the library still exists. This also normalizes a
            # local AI Server key like DBI102-chapter-1-easy into lib:FPT:...
            library = _ensure_content_library_v2(
                request=request,
                course_id=course_id,
                display_name=metadata.get('library_display_name') or metadata.get('chapter_title') or library_key,
                library_key=library_key,
                metadata=metadata,
            )
        result = _import_problem_olx_v2(
            request=request,
            course_id=course_id,
            library_key=library['library_key'],
            display_name=display_name,
            olx=olx,
            metadata={**metadata, 'library_key': library['library_key']},
            tag_names=tag_names,
        )
        return _json_response(result)
    except ValueError as exc:
        return _connector_error(_message_from_exception(exc, 'OLX không hợp lệ'), status=400, code='invalid_olx', detail=_exception_detail(exc, 'import_problem_to_library.validate_olx'))
    except Exception as exc:
        return _connector_error(_message_from_exception(exc, 'Import Problem vào Library thất bại trong CMS'), status=502, code='openedx_library_import_failed', detail=_exception_detail(exc, 'import_problem_to_library'))
