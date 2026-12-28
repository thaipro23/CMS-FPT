"""Academic runtime endpoints for AI Server <-> openedx_connector_plugin.

This module is intentionally separate from `views.py` so course content/publish
logic does not share a 5k-line view file with class progress, enrollment and
user-resolution APIs.
"""

from __future__ import annotations

from contextvars import ContextVar
from datetime import datetime
from zoneinfo import ZoneInfo
import importlib
import json
import re
import secrets
from typing import Any
from urllib.parse import unquote

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt

CONNECTOR_VERSION = '25.9.16.5.109'
CONNECTOR_CONTRACT_VERSION = 'learning-sync/v25.9.16.5.109'
PROGRESS_CONTRACT = {
    'completion_source': 'CourseHomeOfficialWithStudentModuleFallback',
    'primary_source': 'lms.djangoapps.courseware.courses.get_course_blocks_completion_summary',
    'primary_numerator': 'complete_count',
    'primary_denominator': 'complete_count_plus_incomplete_count_plus_locked_count',
    'fallback_source': 'StudentModuleSequentialFallback',
    'denominator': 'reachable_sequential_subsections',
    'numerator': 'studentmodule_sequential_position_rows',
    'ignored_studentmodule_types': ['itembank', 'problem', 'video', 'vertical', 'chapter', 'course'],
    'zero_progress_rule': 'students_with_only_itembank_rows_return_0_over_total_sequential',
    'itembank_selection_policy': 'reporting_is_read_only_and_never_initializes_selection',
}

from .auth import (
    _batch_too_large_response,
    _json_response,
    _read_json_body,
    _require_student_insight_hmac,
    _setting_or_env,
)
from .runtime import _load_openedx_modules
from .database import ConnectorReplicaError, optional_reporting_dependency, primary_reads, replica_reads
from .read_consistency import normalize_analytics_read_consistency
from .staff_provisioning import cms_staff_requested, ensure_required_cms_staff

try:
    # Reuse the robust OLX helpers from the Studio connector module.  Earlier
    # student-insight builds referenced these names without importing them; the
    # broad exception guards then silently disabled Course completion / Detailed
    # grades fallback on UAT.
    from .studio import _safe_str, _block_type, _display_name, _get_item_best_effort as _studio_get_item_best_effort, _children_locations  # type: ignore
except Exception:  # pragma: no cover - defensive fallback for stripped plugin installs
    def _safe_str(value: Any) -> str:
        if value is None or callable(value):
            return ''
        if isinstance(value, bytes):
            try:
                return value.decode('utf-8')
            except Exception:
                return value.decode('latin-1', errors='ignore')
        return str(value)

    def _block_type(block: Any) -> str:
        location = getattr(block, 'location', None)
        return _safe_str(getattr(location, 'block_type', None) or getattr(location, 'category', None) or getattr(block, 'category', None) or getattr(block, 'block_type', None) or 'unknown').lower()

    def _display_name(block: Any) -> str:
        return _safe_str(getattr(block, 'display_name', '') or getattr(block, 'name', '') or _block_type(block))

    def _studio_get_item_best_effort(store: Any, usage_key: Any) -> Any | None:
        try:
            return store.get_item(usage_key)
        except Exception:
            try:
                from opaque_keys.edx.keys import UsageKey  # type: ignore
                return store.get_item(UsageKey.from_string(_safe_str(usage_key)))
            except Exception:
                return None

    def _children_locations(block: Any) -> list[Any]:
        try:
            return list(getattr(block, 'children', None) or [])
        except Exception:
            return []


# A class-analytics request walks the same course tree from several helpers:
# planned quiz components, problem->subsection grouping, and completion
# denominator discovery.  On production COM1091 that meant 1,724 modulestore
# get_item calls for ~575 unique XBlocks and ~28s spent almost entirely in
# get_item.  Keep one request-local XBlock object cache so all read-only helpers
# reuse the first lookup without making course edits stale across requests.
_XBLOCK_REQUEST_CACHE: ContextVar[dict[str, Any] | None] = ContextVar(
    'openedx_ai_connector_xblock_request_cache',
    default=None,
)

# Unified per-request course structure.  The legacy implementation independently
# walked the same course tree for planned quiz columns, problem->subsection
# grouping, and completion denominator calculation.  This cache stores the
# products of one traversal and is reset after every analytics request.
_COURSE_LEARNING_INDEX_REQUEST_CACHE: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar(
    'openedx_ai_connector_course_learning_index_request_cache',
    default=None,
)


def _get_item_best_effort(store: Any, usage_key: Any) -> Any | None:
    cache = _XBLOCK_REQUEST_CACHE.get()
    if cache is None:
        return _studio_get_item_best_effort(store, usage_key)

    cache_key = _safe_str(usage_key)
    if cache_key in cache:
        return cache[cache_key]

    block = _studio_get_item_best_effort(store, usage_key)
    cache[cache_key] = block
    return block


_COURSE_KEY_RE = re.compile(r"course-v1:([^+/\s?#]+)\+([^+/\s?#]+)\+([^+/\s?#]+)", re.IGNORECASE)


def _normalize_course_id(value: Any) -> str:
    raw = unquote(str(value or '')).strip()
    match = _COURSE_KEY_RE.search(raw)
    if not match:
        return ''
    return f'course-v1:{match.group(1)}+{match.group(2)}+{match.group(3)}'


def _normalize_username_input(value: Any) -> str:
    """Case-insensitive lookup key; never use as the created student username."""
    return str(value or '').strip().lower()


def _preserve_username_input(value: Any) -> str:
    return str(value or '').strip()


def _student_payload_username(item: Any) -> str:
    """Return the canonical username carried by a connector payload.

    Rich student payloads must contain RollNumber/student_code and preserve its
    original case.  AP username is not a student fallback.  Teacher and legacy
    compact-string payloads keep the existing lowercase convention.
    """
    if isinstance(item, dict):
        person_type = _payload_person_type(item)
        if person_type == 'student':
            return _preserve_username_input(_student_payload_code(item))
        return _normalize_username_input(
            item.get('username')
            or item.get('openedx_username')
            or item.get('teacher')
            or item.get('teacher_username')
            or item.get('ap_username')
            or item.get('apUsername')
        )
    return _normalize_username_input(item)


def _student_payload_ap_username(item: Any) -> str:
    if isinstance(item, dict):
        return _normalize_username_input(
            item.get('ap_username')
            or item.get('apUsername')
            or item.get('student_username')
            or item.get('source_username')
        )
    return ''


def _student_payload_code(item: Any) -> str:
    if not isinstance(item, dict):
        return ''
    return str(item.get('student_code') or item.get('studentCode') or item.get('roll_number') or item.get('rollNumber') or item.get('ap_student_code') or '').strip()


def _clean_user_token(value: Any, *, preserve_case: bool = False) -> str:
    return _preserve_username_input(value) if preserve_case else _normalize_username_input(value)


def _payload_person_type(item: Any) -> str:
    if not isinstance(item, dict):
        return 'student'
    raw = str(item.get('person_type') or item.get('entity_type') or item.get('role') or item.get('kind') or '').strip().lower()
    if raw in {'teacher', 'staff', 'instructor', 'giang_vien', 'lecturer'}:
        return 'teacher'
    return 'student'


def _payload_email(item: Any, username: str, person_type: str) -> str:
    if isinstance(item, dict):
        raw = str(item.get('email') or item.get('mail') or item.get('openedx_email') or '').strip().lower()
        if raw and '@' in raw:
            return raw[:254]
    # AP often gives only `teacher: ngocnb61`; use FPT mail by convention.
    if username:
        return f'{username}@fpt.edu.vn'[:254]
    return ''


def _split_display_name(item: Any, username: str, person_type: str) -> tuple[str, str, str]:
    if isinstance(item, dict):
        first = str(item.get('first_name') or item.get('given_name') or '').strip()
        last = str(item.get('last_name') or item.get('family_name') or '').strip()
        full = str(item.get('full_name') or item.get('name') or item.get('display_name') or '').strip()
    else:
        first = last = full = ''
    if person_type == 'teacher':
        # Requirement: teacher only syncs as `teacher: ngocnb61`, so use it for first/last/name.
        token = username or full
        return token[:150], token[:150], token[:255]
    if first or last:
        return (first or username)[:150], (last or username)[:150], (full or f'{last} {first}'.strip() or username)[:255]
    if full:
        parts = full.split()
        if len(parts) == 1:
            return parts[0][:150], parts[0][:150], full[:255]
        # Vietnamese display: keep family/middle name in last_name, given name in first_name.
        return parts[-1][:150], ' '.join(parts[:-1])[:150], full[:255]
    token = username or ''
    return token[:150], token[:150], token[:255]


def _import_attr_first(candidates: list[tuple[str, str]]) -> tuple[Any | None, str, str | None]:
    """Import the first available Open edX symbol across release-specific paths.

    Ulmo.3 uses the canonical common.djangoapps path for student models. Older
    integrations sometimes imported through student.models, which may not exist
    in newer Tutor/Open edX images. Connector endpoints must not silently assume
    one path.
    """
    errors: list[str] = []
    for module_path, attr_name in candidates:
        dotted = f'{module_path}.{attr_name}'
        try:
            module = importlib.import_module(module_path)
            return getattr(module, attr_name), dotted, None
        except Exception as exc:
            errors.append(f'{dotted}: {exc.__class__.__name__}: {exc}')
    return None, '', ' | '.join(errors[:6])


def _course_enrollment_model() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('common.djangoapps.student.models', 'CourseEnrollment'),
        ('student.models', 'CourseEnrollment'),
    ])


def _course_staff_role_class() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('common.djangoapps.student.roles', 'CourseStaffRole'),
        ('student.roles', 'CourseStaffRole'),
    ])


def _course_limited_staff_role_class() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('common.djangoapps.student.roles', 'CourseLimitedStaffRole'),
        ('student.roles', 'CourseLimitedStaffRole'),
    ])


def _course_role_has_exact_user(role: Any, user: Any) -> bool:
    """Check an exact course role without role-inheritance side effects.

    CourseLimitedStaffRole inherits Staff permissions in the LMS. Calling
    CourseStaffRole.has_user() therefore also returns True for Limited Staff.
    users_with_role() queries the concrete role assignment and lets this sync
    safely downgrade legacy AP teachers from full Staff to Limited Staff.
    """
    user_pk = getattr(user, 'pk', None) or getattr(user, 'id', None)
    if user_pk is None:
        return False
    return bool(role.users_with_role().filter(pk=user_pk).exists())


def _user_profile_model() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('common.djangoapps.student.models', 'UserProfile'),
        ('student.models', 'UserProfile'),
    ])


def _ensure_user_profile(user: Any, *, full_name: str = '', username: str = '') -> dict[str, Any]:
    """Ensure Open edX has the mandatory student UserProfile row.

    Ulmo.3 enrollment code can fail with "User has no profile" even when
    auth_user exists. That happens when accounts are created programmatically
    without a matching UserProfile. The connector must create/repair this row
    before enrollment, and it must use the release-correct import path.
    """
    UserProfile, source, import_error = _user_profile_model()
    if UserProfile is None:
        return {
            'ok': False,
            'source': None,
            'created': False,
            'message': 'Không import được UserProfile trên Open edX LMS.',
            'import_error': import_error,
        }
    try:
        clean_name = (full_name or '').strip() or (username or getattr(user, 'username', '') or '').strip() or str(getattr(user, 'id', '') or '')
        profile, created = UserProfile.objects.get_or_create(user=user, defaults={'name': clean_name[:255]})
        changed = False
        if clean_name and not getattr(profile, 'name', ''):
            profile.name = clean_name[:255]
            changed = True
        if changed:
            profile.save()
        return {
            'ok': True,
            'source': source,
            'created': bool(created),
            'message': 'UserProfile đã tồn tại hoặc đã được tạo.',
        }
    except Exception as exc:
        return {
            'ok': False,
            'source': source,
            'created': False,
            'message': 'Không tạo/kiểm tra được UserProfile cho user CMS/Open edX.',
            'error': f'{exc.__class__.__name__}: {exc}',
        }


def _persistent_course_grade_model() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('lms.djangoapps.grades.models', 'PersistentCourseGrade'),
        ('lms.djangoapps.grades.models.persistent_course_grade', 'PersistentCourseGrade'),
    ])


def _persistent_subsection_grade_model() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        ('lms.djangoapps.grades.models', 'PersistentSubsectionGrade'),
        ('lms.djangoapps.grades.models.persistent_subsection_grade', 'PersistentSubsectionGrade'),
    ])


def _student_module_model() -> tuple[Any | None, str, str | None]:
    return _import_attr_first([
        # Ulmo/Tutor production path observed on UAT. Try it first to avoid
        # useless import probes on every connector request.
        ('lms.djangoapps.courseware.models', 'StudentModule'),
        ('courseware.models', 'StudentModule'),
    ])


def _connector_debug_errors_enabled() -> bool:
    return str(_setting_or_env('AI_CONNECTOR_DEBUG_ERRORS', 'false') or '').strip().lower() in {'1', 'true', 'yes', 'on'}


def _created_user_password_config() -> tuple[str, str, str]:
    """Return configured password policy for auto-created Open edX users.

    Auto-created staff accounts are SSO-only. No password is generated or stored.
    """
    return 'unusable', '', 'enforced_no_local_password'


def _apply_created_user_password(user: Any) -> dict[str, Any]:
    _mode, _default_password, config_status = _created_user_password_config()
    if hasattr(user, 'set_unusable_password'):
        user.set_unusable_password()
    return {
        'password_policy': 'unusable_password',
        'password_login_enabled': False,
        'password_config_status': config_status,
        'password_note': 'User không có mật khẩu đăng nhập local; dùng SSO hoặc reset password để đặt mật khẩu.',
    }


def _existing_user_password_state(user: Any) -> dict[str, Any]:
    has_usable = None
    try:
        has_usable = bool(user.has_usable_password()) if hasattr(user, 'has_usable_password') else None
    except Exception:
        has_usable = None
    if has_usable is True:
        return {
            'password_policy': 'existing_user_password',
            'password_login_enabled': True,
            'password_note': 'User đã tồn tại và có mật khẩu khả dụng hoặc phương thức xác thực hiện có.',
        }
    if has_usable is False:
        return {
            'password_policy': 'existing_unusable_password',
            'password_login_enabled': False,
            'password_note': 'User đã tồn tại nhưng không có mật khẩu local khả dụng; dùng SSO hoặc reset password.',
        }
    return {
        'password_policy': 'existing_unknown',
        'password_login_enabled': None,
        'password_note': 'Không xác định được trạng thái mật khẩu của user đã tồn tại.',
    }


def _ensure_cms_user(item: Any, username: str, person_type: str):
    """Create or safely migrate a CMS/Open edX auth user.

    Student identity is canonical by RollNumber. If an older account already
    owns the exact AP email under an AP-style username, reuse that same user ID
    and migrate only its username instead of creating a duplicate email account.
    """
    from django.contrib.auth import get_user_model  # type: ignore
    from django.db import IntegrityError, transaction  # type: ignore

    User = get_user_model()
    is_student = person_type == 'student'
    username = _clean_user_token(username, preserve_case=is_student)
    if not username:
        return None, False, 'missing_username', {'password_policy': 'not_created', 'password_login_enabled': None, 'password_note': 'Thiếu username nên không tạo user.'}
    if is_student and not _student_payload_code(item):
        return None, False, 'missing_student_code', {'password_policy': 'not_created', 'password_login_enabled': None, 'password_note': 'Thiếu RollNumber/student_code nên không tạo user sinh viên.'}

    first_name, last_name, full_name = _split_display_name(item, username, person_type)
    email = _payload_email(item, username, person_type)
    status = 'exists'
    legacy_username = None

    try:
        with transaction.atomic():
            existing = User.objects.select_for_update().filter(username__iexact=username).first()
            if existing is not None:
                user = existing
                password_state = _existing_user_password_state(user)
                created = False
            else:
                legacy_candidates = []
                if is_student and email:
                    legacy_candidates = list(
                        User.objects.select_for_update()
                        .filter(email__iexact=email)
                        .order_by('id')[:2]
                    )

                if len(legacy_candidates) > 1:
                    raise RuntimeError(f'Có nhiều user CMS/Open edX cùng email {email}; không thể tự động chuẩn hóa RollNumber')

                if len(legacy_candidates) == 1:
                    user = legacy_candidates[0]
                    collision = (
                        User.objects.filter(username__iexact=username)
                        .exclude(pk=user.pk)
                        .exists()
                    )
                    if collision:
                        raise RuntimeError(f'RollNumber {username} đã thuộc một user CMS/Open edX khác')
                    legacy_username = str(getattr(user, 'username', '') or '')
                    user.username = username
                    # Keep AP-sourced email and existing identity/history. Refresh
                    # names only when the old record is blank.
                    update_fields = ['username']
                    if not getattr(user, 'first_name', '') and first_name:
                        user.first_name = first_name
                        update_fields.append('first_name')
                    if not getattr(user, 'last_name', '') and last_name:
                        user.last_name = last_name
                        update_fields.append('last_name')
                    user.save(update_fields=update_fields)
                    password_state = {
                        **_existing_user_password_state(user),
                        'legacy_username_before': legacy_username,
                    }
                    created = False
                    status = 'migrated_legacy_email_to_rollnumber'
                else:
                    user = User(username=username, email=email, first_name=first_name, last_name=last_name, is_active=True)
                    password_state = _apply_created_user_password(user)
                    user.save()
                    created = True
                    status = 'created'
    except IntegrityError:
        # A concurrent request may have created/migrated the same identity.
        user = User.objects.filter(username__iexact=username).first()
        if user is None:
            raise
        password_state = _existing_user_password_state(user)
        created = False
        status = 'exists'

    profile_state = _ensure_user_profile(user, full_name=full_name, username=username)
    if not profile_state.get('ok'):
        message = profile_state.get('message') or 'Không tạo/kiểm tra được UserProfile'
        if _connector_debug_errors_enabled():
            extra = profile_state.get('import_error') or profile_state.get('error')
            if extra:
                message = f'{message}: {extra}'
        raise RuntimeError(message)
    password_state = {
        **password_state,
        'user_profile_ok': True,
        'user_profile_created': bool(profile_state.get('created')),
        'user_profile_model_source': profile_state.get('source'),
    }
    return user, created, status, password_state


@csrf_exempt
def student_insight_resolve_users(request):
    """Resolve AP student payloads against Open edX/CMS users.

    URL contract:
      POST /api/ai-connector/v1/users/resolve

    Input supports both compact and rich payloads:
      {"usernames": ["he173548"]}
      {"students": [{"username": "he173548", "student_code": "HE173548", "ap_username": "email_or_ap_username"}]}

    Matching is intentionally exact by CMS username only.  Name/email fuzzy matching is
    avoided because student identity errors are more harmful than a visible
    "Chưa có trên CMS" state.
    """
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    raw_students = data.get('students')
    if raw_students is None:
        raw_students = data.get('usernames') or data.get('users') or []
    if not isinstance(raw_students, list):
        return _json_response({'ok': False, 'message': 'students/usernames phải là danh sách'}, status=400)
    max_batch = int(_setting_or_env('AI_CONNECTOR_MAX_BATCH_SIZE', _setting_or_env('AI_STUDENT_INSIGHT_MAX_BATCH_SIZE', '5000')) or '5000')
    max_batch = max(1, min(max_batch, 10000))
    raw_students = raw_students[:max_batch]

    create_missing = bool(data.get('create_missing') is True or data.get('create_missing_users') is True)
    requested: list[dict[str, Any]] = []
    invalid_students: list[dict[str, Any]] = []
    usernames: list[str] = []
    for item in raw_students:
        username = _student_payload_username(item)
        student_code = _student_payload_code(item)
        person_type = _payload_person_type(item)
        if person_type == 'student' and not student_code:
            invalid_students.append({
                'student_code': None,
                'roll_number': None,
                'ap_username': _student_payload_ap_username(item),
                'username': None,
                'openedx_username': None,
                'person_type': 'student',
                'exists': False,
                'created': False,
                'match_status': 'missing_student_code',
                'match_method': 'validation_failed',
                'note': 'Thiếu RollNumber/student_code nên không tạo user CMS/Open edX và không enroll',
            })
            continue
        if not username:
            continue
        requested.append({'raw': item, 'username': username, 'ap_username': _student_payload_ap_username(item), 'student_code': student_code, 'person_type': person_type})
        usernames.append(_normalize_username_input(username))
    unique_usernames = sorted(set(usernames))

    found_by_username: dict[str, Any] = {}
    if unique_usernames:
        try:
            from django.contrib.auth import get_user_model  # type: ignore
            from django.db.models.functions import Lower  # type: ignore

            User = get_user_model()
            users = User.objects.annotate(username_l=Lower('username')).filter(username_l__in=unique_usernames)
            for user in users:
                key = _normalize_username_input(getattr(user, 'username', ''))
                if key:
                    found_by_username[key] = user
        except Exception as exc:
            return _json_response({'ok': False, 'message': f'Không truy vấn được auth_user CMS/Open edX: {exc}'}, status=500)

    results: list[dict[str, Any]] = list(invalid_students)
    found: list[dict[str, Any]] = []
    missing: list[str] = []
    for item in requested:
        username = item['username']
        ap_username = item.get('ap_username') or username
        student_code = item['student_code']
        is_student_rollnumber = (item.get('person_type') or 'student') == 'student' and bool(student_code) and _normalize_username_input(username) == _normalize_username_input(student_code)
        match_method = 'exact_rollnumber_username' if is_student_rollnumber else 'exact_username'
        user = found_by_username.get(_normalize_username_input(username)) if username else None
        if user is not None:
            full_name = user.get_full_name() if hasattr(user, 'get_full_name') else ''
            profile_state = _ensure_user_profile(user, full_name=full_name, username=username)
            try:
                staff_state = ensure_required_cms_staff(
                    user,
                    required=(item.get('person_type') == 'teacher' and cms_staff_requested(item.get('raw'))),
                )
            except Exception as exc:
                message = 'Không thể cấp/xác nhận quyền CMS staff.'
                if _connector_debug_errors_enabled():
                    message = f'{message} {exc}'
                return _json_response({'ok': False, 'message': message}, status=500)
            row = {
                'student_code': student_code or None,
                'ap_username': ap_username,
                'username': username,
                'roll_number': student_code or None,
                'exists': True,
                'match_status': 'matched' if getattr(user, 'is_active', True) else 'inactive',
                'match_method': match_method,
                'openedx_user_id': str(getattr(user, 'id', '') or getattr(user, 'pk', '')),
                'openedx_username': getattr(user, 'username', None),
                'openedx_email': getattr(user, 'email', None),
                'openedx_is_active': bool(getattr(user, 'is_active', True)),
                'is_active': bool(getattr(user, 'is_active', True)),
                'full_name': full_name,
                **staff_state,
                **_existing_user_password_state(user),
                'user_profile_ok': bool(profile_state.get('ok')),
                'user_profile_created': bool(profile_state.get('created')),
                'user_profile_model_source': profile_state.get('source'),
                'user_profile_message': profile_state.get('message'),
                'note': ('Khớp chính xác RollNumber/student_code = CMS/Open edX username' if is_student_rollnumber else 'Khớp chính xác username = CMS/Open edX username') if profile_state.get('ok') else 'Khớp user nhưng chưa tạo/kiểm tra được UserProfile',
            }
            found.append(row)
        else:
            created_user = None
            created = False
            password_state = {'password_policy': 'not_created', 'password_login_enabled': None, 'password_note': ''}
            create_message = 'Không tìm thấy user CMS/Open edX theo RollNumber/student_code' if is_student_rollnumber else 'Không tìm thấy user CMS/Open edX theo username'
            if create_missing and username:
                try:
                    created_user, created, create_status, password_state = _ensure_cms_user(item.get('raw'), username, item.get('person_type') or 'student')
                    staff_state = ensure_required_cms_staff(
                        created_user,
                        required=(item.get('person_type') == 'teacher' and cms_staff_requested(item.get('raw'))),
                    ) if created_user is not None else {'is_staff': False, 'is_superuser': False, 'staff_updated': False}
                except Exception as exc:
                    created_user = None
                    create_message = 'Không tạo được user CMS/Open edX' + (f': {exc}' if _connector_debug_errors_enabled() else '')
            if created_user is not None:
                full_name = created_user.get_full_name() if hasattr(created_user, 'get_full_name') else ''
                row = {
                    'student_code': student_code or None,
                    'ap_username': ap_username,
                    'username': username,
                    'roll_number': student_code or None,
                    'person_type': item.get('person_type') or 'student',
                    'exists': True,
                    'created': created,
                    'match_status': 'matched',
                    'match_method': ('created_from_rollnumber' if created and is_student_rollnumber else ('created_from_ap' if created else ('migrated_legacy_email_to_rollnumber' if create_status == 'migrated_legacy_email_to_rollnumber' else match_method))),
                    'openedx_user_id': str(getattr(created_user, 'id', '') or getattr(created_user, 'pk', '')),
                    'openedx_username': getattr(created_user, 'username', None),
                    'openedx_email': getattr(created_user, 'email', None),
                    'openedx_is_active': bool(getattr(created_user, 'is_active', True)),
                    'is_active': bool(getattr(created_user, 'is_active', True)),
                    'full_name': full_name,
                    **staff_state,
                    **password_state,
                    'note': (('Đã tạo mới user CMS/Open edX từ RollNumber/student_code' if is_student_rollnumber else 'Đã tạo mới user CMS/Open edX từ dữ liệu AP') if created else ('Đã chuẩn hóa username user cũ theo RollNumber bằng email AP, giữ nguyên user ID và lịch sử' if create_status == 'migrated_legacy_email_to_rollnumber' else ('Khớp chính xác RollNumber/student_code = CMS/Open edX username' if is_student_rollnumber else 'Khớp chính xác username = CMS/Open edX username'))),
                }
                found.append(row)
            else:
                row = {
                    'student_code': student_code or None,
                    'ap_username': ap_username,
                    'username': username,
                    'roll_number': student_code or None,
                    'person_type': item.get('person_type') or 'student',
                    'exists': False,
                    'created': False,
                    'match_status': 'missing',
                    'match_method': 'not_found',
                    'openedx_user_id': None,
                    'openedx_username': None,
                    'openedx_email': None,
                    'openedx_is_active': None,
                    'is_active': None,
                    'is_staff': False,
                    'is_superuser': False,
                    'staff_updated': False,
                    **password_state,
                    'note': create_message,
                }
                if username:
                    missing.append(username)
        results.append(row)
    return _json_response({
        'ok': True,
        'results': results,
        'found': found,
        'missing': missing,
        'total': len(results),
        'found_count': len(found),
        'missing_count': len(missing) + len(invalid_students),
    })


def _course_item(course: Any) -> dict[str, Any]:
    course_id = str(getattr(course, 'id', '') or getattr(course, 'course_id', '') or '')
    return {
        'course_id': course_id,
        'id': course_id,
        'display_name': str(getattr(course, 'display_name', '') or getattr(course, 'name', '') or ''),
        'name': str(getattr(course, 'display_name', '') or getattr(course, 'name', '') or ''),
        'org': str(getattr(course, 'org', '') or ''),
        'number': str(getattr(course, 'number', '') or ''),
        'run': str(getattr(course, 'run', '') or ''),
    }


@csrf_exempt
def student_insight_course_search(request):
    """Search courses for AI Server academic subject-course auto mapping."""
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    query = str(data.get('query') or data.get('search') or '').strip()
    exact_course_id = str(data.get('exact_course_id') or data.get('course_id') or '').strip()
    limit = max(1, min(int(data.get('limit') or 20), 100))
    needle = (exact_course_id or query).lower()
    if not needle:
        return _json_response({'ok': True, 'results': [], 'total': 0})
    try:
        from openedx.core.djangoapps.content.course_overviews.models import CourseOverview  # type: ignore
    except Exception as exc:
        return _json_response({'ok': False, 'message': f'CourseOverview không khả dụng trong app này: {exc}', 'results': []}, status=501)

    candidates: list[dict[str, Any]] = []
    try:
        from django.db.models import Q  # type: ignore

        if exact_course_id:
            # Exact lookup first: this is the path used by auto-map and avoids
            # scanning all courses in deployments with 1,500+ course runs.
            # On Open edX Ulmo.3, CourseOverview.id is a CourseKeyField; comparing
            # it to a raw string can silently return no rows on some deployments.
            # Parse the opaque key explicitly so course-v1:FPT+WEB107+SU26 maps
            # even when the MFE URL already exists.
            exact_qs = []
            try:
                from opaque_keys.edx.keys import CourseKey  # type: ignore
                exact_key = CourseKey.from_string(_normalize_course_id(exact_course_id))
                exact_qs = list(CourseOverview.objects.filter(id=exact_key).order_by('id')[:limit])
            except Exception:
                exact_qs = []
            if not exact_qs:
                # Fallback for older/custom CourseOverview implementations where
                # id is stored as a string-compatible column.
                exact_qs = list(CourseOverview.objects.filter(id=exact_course_id).order_by('id')[:limit])
            for course in exact_qs:
                candidates.append(_course_item(course))
        if not candidates and query:
            q = Q(id__icontains=query) | Q(display_name__icontains=query)
            # Some older Open edX CourseOverview models may not expose org/number/run
            # as concrete fields. Add them only if the model has them.
            field_names = {field.name for field in CourseOverview._meta.fields}
            if 'org' in field_names:
                q |= Q(org__icontains=query)
            if 'number' in field_names:
                q |= Q(number__icontains=query)
            if 'run' in field_names:
                q |= Q(run__icontains=query)
            qs = CourseOverview.objects.filter(q).order_by('id')[:limit]
            for course in qs:
                row = _course_item(course)
                haystack = ' '.join([row.get('course_id') or '', row.get('display_name') or '', row.get('org') or '', row.get('number') or '', row.get('run') or '']).lower()
                if query.lower() in haystack:
                    candidates.append(row)
    except Exception as exc:
        return _json_response({'ok': False, 'message': f'Không tìm kiếm được course CMS/Open edX: {exc}', 'results': []}, status=500)
    return _json_response({'ok': True, 'results': candidates[:limit], 'courses': candidates[:limit], 'total': len(candidates[:limit])})


def _student_insight_requested_students(data: dict[str, Any]) -> list[dict[str, Any]]:
    raw_students = data.get('students')
    if raw_students is None:
        raw_students = data.get('usernames') or data.get('users') or []
    if not isinstance(raw_students, list):
        return []
    max_batch = int(_setting_or_env('AI_CONNECTOR_MAX_BATCH_SIZE', _setting_or_env('AI_STUDENT_INSIGHT_MAX_BATCH_SIZE', '5000')) or '5000')
    max_batch = max(1, min(max_batch, 10000))
    requested: list[dict[str, Any]] = []
    for item in raw_students[:max_batch]:
        username = _student_payload_username(item)
        student_code = _student_payload_code(item)
        openedx_user_id = ''
        if isinstance(item, dict):
            openedx_user_id = str(item.get('openedx_user_id') or item.get('user_id') or '').strip()
        raw = item if isinstance(item, dict) else {}
        person_type = _payload_person_type(item)
        if username or student_code or openedx_user_id or (person_type == 'student' and isinstance(item, dict)):
            requested.append({
                'raw': item,
                'username': username,
                'ap_username': _student_payload_ap_username(item),
                'student_code': student_code,
                'roll_number': student_code,
                'openedx_user_id': openedx_user_id,
                'person_type': person_type,
                'role': raw.get('role') or ('teacher' if person_type == 'teacher' else 'student'),
                'email': raw.get('email') or raw.get('mail'),
                'full_name': raw.get('full_name') or raw.get('name') or raw.get('display_name'),
                'first_name': raw.get('first_name'),
                'last_name': raw.get('last_name'),
                'create_missing': raw.get('create_missing') is True or raw.get('create_missing_users') is True,
            })
    return requested


def _student_insight_user_map(requested: list[dict[str, Any]]) -> dict[str, Any]:
    usernames = sorted({_normalize_username_input(item['username']) for item in requested if item.get('username')})
    ids = sorted({item['openedx_user_id'] for item in requested if item.get('openedx_user_id')})
    found: dict[str, Any] = {}
    if not usernames and not ids:
        return found
    try:
        from django.contrib.auth import get_user_model  # type: ignore
        from django.db.models import Q  # type: ignore
        from django.db.models.functions import Lower  # type: ignore
        User = get_user_model()
        q = Q()
        has_filter = False
        if usernames:
            q |= Q(username_l__in=usernames)
            has_filter = True
        numeric_ids = [int(value) for value in ids if str(value).isdigit()]
        if numeric_ids:
            q |= Q(id__in=numeric_ids)
            has_filter = True
        if not has_filter:
            return {}
        users = User.objects.annotate(username_l=Lower('username')).filter(q)
        for user in users:
            username = _normalize_username_input(getattr(user, 'username', ''))
            if username:
                found[username] = user
            found[f'id:{getattr(user, "id", "")}'] = user
    except Exception:
        return {}
    return found


def _course_key_from_string(course_id: str):
    try:
        from opaque_keys.edx.keys import CourseKey  # type: ignore
        normalized = _normalize_course_id(course_id)
        return CourseKey.from_string(normalized) if normalized else None
    except Exception:
        return None


def _enrollment_snapshot(course_key: Any, users: list[Any]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not course_key or not users:
        return result
    try:
        CourseEnrollment, _source, _import_error = _course_enrollment_model()
        if CourseEnrollment is None:
            return result
        user_ids = [getattr(user, 'id', None) for user in users if getattr(user, 'id', None) is not None]
        enrollments = CourseEnrollment.objects.filter(course_id=course_key, user_id__in=user_ids).select_related('user')
        for enrollment in enrollments:
            uid = int(getattr(enrollment, 'user_id', 0) or 0)
            active = bool(getattr(enrollment, 'is_active', False))
            result[uid] = {
                'status': 'enrolled' if active else 'inactive',
                'is_enrolled': active,
                'mode': str(getattr(enrollment, 'mode', '') or ''),
                'created': getattr(enrollment, 'created', None).isoformat() if getattr(enrollment, 'created', None) else None,
            }
    except Exception:
        return result
    return result


def _persistent_grade_snapshot(course_key: Any, users: list[Any]) -> dict[int, dict[str, Any]]:
    result: dict[int, dict[str, Any]] = {}
    if not course_key or not users:
        return result
    try:
        PersistentCourseGrade, _source, _import_error = _persistent_course_grade_model()
        if PersistentCourseGrade is None:
            return result
        user_ids = [getattr(user, 'id', None) for user in users if getattr(user, 'id', None) is not None]
        rows = PersistentCourseGrade.objects.filter(course_id=course_key, user_id__in=user_ids)
        for row in rows:
            uid = int(getattr(row, 'user_id', 0) or 0)
            percent = getattr(row, 'percent_grade', None)
            passed_timestamp = getattr(row, 'passed_timestamp', None)
            result[uid] = {
                'percent': float(percent) if percent is not None else None,
                'letter_grade': getattr(row, 'letter_grade', None),
                'passed': bool(passed_timestamp) if passed_timestamp is not None else None,
                'passed_timestamp': _datetime_iso(passed_timestamp),
                'modified': _datetime_iso(getattr(row, 'modified', None)),
            }
    except Exception:
        # Some Open edX installs keep grades computable but not persisted yet.
        # Do not fail the whole class sync: user existence/enrollment remains useful.
        return result
    return result


def _datetime_iso(value: Any) -> str | None:
    if value is None or value == '':
        return None
    try:
        if isinstance(value, datetime):
            dt = value
            if dt.tzinfo is not None:
                return dt.astimezone(VN_TZ).isoformat()
            return dt.replace(tzinfo=VN_TZ).isoformat()
        if hasattr(value, 'isoformat'):
            return value.isoformat()
    except Exception:
        pass
    raw = _safe_str(value)
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(raw.replace('Z', '+00:00'))
        if dt.tzinfo is not None:
            return dt.astimezone(VN_TZ).isoformat()
        return dt.replace(tzinfo=VN_TZ).isoformat()
    except Exception:
        return raw


def _safe_json_loads(value: Any) -> Any:
    if value is None:
        return None
    if isinstance(value, (dict, list, tuple)):
        return value
    raw = _safe_str(value).strip()
    if not raw or raw in {'{}', '[]', 'null', 'None', '""'}:
        return None
    try:
        return json.loads(raw)
    except Exception:
        return raw


_CONTAINER_STUDENT_MODULE_TYPES = {'course', 'chapter', 'sequential', 'vertical', 'library_content'}

# v25.9.16.5.98: StudentModule fallback denominator must match the
# raw course tree total. Studio Course Content Summary can include sections,
# subsections, units, hidden/orphan/draft remnants, and other non-learning
# containers. For StudentModule fallback we only divide by currently reachable
# learner-completable leaf components. This prevents false ratios such as
# 15/70 = 21.4% when 70 came from course tree/container counts rather than
# real completion-eligible learning items.
_STUDENTMODULE_FALLBACK_DENOMINATOR_TYPES = {
    'problem', 'video', 'html', 'discussion', 'openassessment', 'openassessmentblock',
    'lti', 'lti_consumer', 'drag-and-drop-v2', 'drag-and-drop', 'poll', 'survey',
    'word_cloud', 'wordcloud', 'xblock',
}
# Conservative activity types. These are safe to count as learner activity when
# a StudentModule row has non-empty state/grade. Do not include vertical,
# sequential, chapter, or course.
_STUDENTMODULE_ACTIVITY_DENOMINATOR_TYPES = _STUDENTMODULE_FALLBACK_DENOMINATOR_TYPES

# Course Home/CMS completion in this deployment counts learner-visible units
# (subsections/vertical learning activities), not every low-level XBlock row.
# Example from Studio/CMS: duongddph69321 = 5/8 = 62.5% -> 63%.
# Therefore StudentModule fallback must aggregate activity rows to the nearest
# reachable subsection instead of counting raw video/problem/html rows.
_STUDENTMODULE_FALLBACK_UNIT_TYPES = {'sequential'}


_ANSWER_ACTIVITY_KEYS = {'student_answers', 'saved_answers', 'submissions', 'submission', 'correct_map', 'input_state'}
_TRUE_ACTIVITY_KEYS = {'attempted', 'done', 'completed', 'completion', 'watched'}
_NUMERIC_ACTIVITY_KEYS = {'attempts', 'position', 'last_video_position', 'video_position', 'current_time'}
_TIMESTAMP_ACTIVITY_KEYS = {'last_submission_time'}


def _value_has_content(value: Any) -> bool:
    if value in (None, '', {}, [], 'null', 'None'):
        return False
    if isinstance(value, dict):
        return any(_value_has_content(child) for child in value.values())
    if isinstance(value, (list, tuple, set)):
        return any(_value_has_content(child) for child in value)
    return True


def _student_module_state_has_learning_activity(value: Any) -> bool:
    data = _safe_json_loads(value)
    if data is None:
        return False
    if isinstance(data, str):
        # Plain non-JSON state is rare; count it only when it is not an empty/default marker.
        text = data.strip()
        return bool(text and text not in {'{}', '[]', 'null', 'None', '""'})
    if isinstance(data, dict):
        if not data:
            return False
        for key in _ANSWER_ACTIVITY_KEYS:
            if _value_has_content(data.get(key)):
                return True
        for key in _TRUE_ACTIVITY_KEYS:
            raw = data.get(key)
            if raw is True:
                return True
            if isinstance(raw, str) and raw.strip().lower() in {'true', 'yes', 'done', 'completed'}:
                return True
        for key in _NUMERIC_ACTIVITY_KEYS:
            try:
                if float(data.get(key) or 0) > 0:
                    return True
            except Exception:
                continue
        for key in _TIMESTAMP_ACTIVITY_KEYS:
            if _value_has_content(data.get(key)):
                return True
        # Ignore default problem render state such as seed-only, empty input_state,
        # empty correct_map, and empty student_answers. These rows caused the
        # false 15/70 = 21.4% completion in v86.
        return False
    if isinstance(data, (list, tuple)):
        return any(_student_module_state_has_learning_activity(item) for item in data)
    return bool(data)


def _student_module_row_has_learning_activity(row: dict[str, Any]) -> bool:
    module_type = _safe_str(row.get('module_type')).lower()
    if module_type in _CONTAINER_STUDENT_MODULE_TYPES:
        return False
    grade = row.get('grade')
    max_grade = row.get('max_grade')
    try:
        if grade is not None and float(grade) >= 0:
            return True
    except Exception:
        pass
    try:
        if max_grade is not None and float(max_grade) > 0 and grade is not None:
            return True
    except Exception:
        pass
    return _student_module_state_has_learning_activity(row.get('state'))


def _student_module_sequential_state_has_position(value: Any) -> bool:
    """Return true only for learner-opened subsection StudentModule state.

    Production evidence for COM1071/SU26 shows Course Home/CMS completion is
    5/8 where the learner has exactly five StudentModule rows with
    ``module_type='sequential'`` and ``state={'position': 1}``. Problem-bank
    ``itembank`` rows are generated by random selection even for learners who
    have not studied yet, so they must never count toward Course completion.
    """
    data = _safe_json_loads(value)
    if not isinstance(data, dict):
        return False
    try:
        return float(data.get('position') or 0) > 0
    except Exception:
        return False


def _completion_denominator_block_snapshot(course_key: Any) -> dict[str, Any]:
    """Return completion denominator materialized by the unified course index."""
    index = _course_learning_index(course_key)
    return dict(index.get('completion_denominator') or _empty_completion_denominator_snapshot())


def _latest_datetime_iso(left: Any, right: Any) -> Any:
    if left is None:
        return right
    if right is None:
        return left
    try:
        return right if right > left else left
    except Exception:
        return right or left


def _quiz_numbers_from_label(value: Any) -> list[int]:
    raw = _safe_str(value).lower()
    if not raw:
        return []
    numbers: set[int] = set()
    for token in re.findall(r'(?:quiz|learning\s*check|lc)\s*#?\s*(\d{1,3})', raw, flags=re.I):
        try:
            n = int(token)
            if 1 <= n <= 200:
                numbers.add(n)
        except Exception:
            pass
    return sorted(numbers)


def _looks_like_quiz_component(name: Any, block: Any | None = None) -> bool:
    text = _safe_str(name).strip().lower()
    if any(token in text for token in ('quiz', 'learning check', 'lc ')):
        return True
    if block is not None:
        for attr in ('graded', 'has_score', 'weight'):
            try:
                value = getattr(block, attr, None)
                if value is True:
                    return True
            except Exception:
                pass
        try:
            fmt = _safe_str(getattr(block, 'format', '') or getattr(block, 'due', '')).lower()
            if 'quiz' in fmt:
                return True
        except Exception:
            pass
    return False


def _empty_completion_denominator_snapshot() -> dict[str, Any]:
    return {
        'denominator_source': 'lms_modulestore_reachable_subsections',
        'denominator_rule': 'count_reachable_sequential_subsections_first_then_leaf_components',
        'eligible_total': None,
        'subsection_total': 0,
        'leaf_eligible_total': 0,
        'problem_total': 0,
        'raw_reachable_blocks': 0,
        'non_container_blocks': 0,
        'container_blocks': 0,
        'leaf_blocks': 0,
        'breakdown_by_type': {},
        'eligible_breakdown_by_type': {},
        'excluded_breakdown_by_type': {},
        'completion_unit_keys_sample': [],
        'completion_unit_keys': [],
        'visited_keys_sample': [],
        'component_to_completion_unit': {},
        'error': None,
    }


def _materialize_course_learning_index(course_key: Any, *, store: Any | None = None) -> dict[str, Any]:
    """Traverse one course tree once and materialize all analytics structure maps."""
    index: dict[str, Any] = {
        'planned_components': [],
        'assessment_plan_complete': False,
        'problem_to_subsection': {},
        'problem_to_itembank': {},
        'itembanks': {},
        'display_names': {},
        'completion_denominator': _empty_completion_denominator_snapshot(),
        'error': None,
    }
    summary = index['completion_denominator']
    if not course_key:
        summary['error'] = 'missing_course_key'
        index['error'] = summary['error']
        return index

    try:
        if store is None:
            _CourseKey, modulestore = _load_openedx_modules()
            store = modulestore()
        course = store.get_course(course_key)
        if course is None:
            summary['error'] = 'course_not_found'
            index['error'] = summary['error']
            return index
    except Exception as exc:
        error = f'{exc.__class__.__name__}: {_safe_str(exc)[:220]}'
        summary['error'] = error
        index['error'] = error
        return index

    visited: set[str] = set()
    completion_units: set[str] = set()
    leaf_eligible_units: set[str] = set()
    component_to_unit: dict[str, str] = {}
    problem_to_subsection: dict[str, dict[str, Any]] = {}
    display_names: dict[str, str] = {}
    planned_candidates: list[dict[str, Any]] = []
    structure_complete = True
    problem_total = 0

    stack: list[tuple[Any, dict[str, Any] | None, str | None, dict | None]] = [
        (child, None, None, None)
        for child in reversed(list(getattr(course, 'children', []) or []))
    ]

    while stack:
        key, current_subsection, current_unit, current_itembank = stack.pop()
        raw_key = _safe_str(key)
        if not raw_key or raw_key in visited:
            continue
        visited.add(raw_key)

        if len(summary['visited_keys_sample']) < 20:
            summary['visited_keys_sample'].append(raw_key)

        block = _get_item_best_effort(store, key)
        if block is None:
            structure_complete = False
            continue

        block_type = _block_type(block) or 'unknown'
        children = _children_locations(block)
        has_children = bool(children)
        display = _display_name(block) or raw_key
        display_names[raw_key] = display
        is_itembank = block_type in {'itembank', 'library_content'}
        if is_itembank:
            index['itembanks'][raw_key] = {
                'children': [_safe_str(child) for child in children],
                'max_count': getattr(block, 'max_count', None),
            }
        if block_type == 'problem' and current_itembank:
            index['problem_to_itembank'][raw_key] = dict(current_itembank)

        # Open edX grades assignments at subsection level. Unit/problem names
        # (often just "Quiz") must never become additional grade columns.
        if block_type == 'sequential' and getattr(block, 'graded', False):
            name = (display or '').strip()
            assignment_format = _safe_str(getattr(block, 'format', '')).strip().lower()
            numbers = _quiz_numbers_from_label(name)
            is_final = assignment_format == 'final test' or name.lower() == 'final test'
            is_quiz = assignment_format == 'quiz' or bool(numbers) or name.lower() in {'quiz', 'learning check', 'lc'}
            if is_final or is_quiz:
                planned_candidates.append({
                    'key': raw_key,
                    'usage_key': raw_key,
                    'name': 'Final test' if is_final else name[:255],
                    'category': 'final_test' if is_final else 'quiz',
                    'assessment_type': 'final_test' if is_final else 'quiz',
                    'quiz_number': None if is_final else numbers[0] if numbers else None,
                    'earned': None,
                    'possible': None,
                    'percent': None,
                    'planned': True,
                    'source': 'course_outline',
                    'block_type': block_type,
                })

        # Problem -> nearest subsection grouping used by StudentModule fallback.
        next_subsection = current_subsection
        if block_type == 'sequential':
            next_subsection = {
                'key': raw_key,
                'name': display or raw_key,
                'category': 'subsection',
            }
        if block_type == 'problem':
            if next_subsection:
                problem_to_subsection[raw_key] = dict(next_subsection)
            else:
                problem_to_subsection[raw_key] = {
                    'key': raw_key,
                    'name': display or raw_key,
                    'category': 'problem',
                }

        # Completion denominator and descendant -> completion-unit map.
        summary['raw_reachable_blocks'] = int(summary.get('raw_reachable_blocks') or 0) + 1
        breakdown = summary['breakdown_by_type']
        breakdown[block_type] = int(breakdown.get(block_type) or 0) + 1

        next_unit = current_unit
        if block_type in _STUDENTMODULE_FALLBACK_UNIT_TYPES:
            next_unit = raw_key
            completion_units.add(raw_key)
            component_to_unit[raw_key] = raw_key
            if len(summary['completion_unit_keys_sample']) < 20:
                summary['completion_unit_keys_sample'].append(raw_key)

        if block_type in _CONTAINER_STUDENT_MODULE_TYPES or has_children:
            summary['container_blocks'] = int(summary.get('container_blocks') or 0) + 1
        else:
            summary['leaf_blocks'] = int(summary.get('leaf_blocks') or 0) + 1
        if block_type not in _CONTAINER_STUDENT_MODULE_TYPES:
            summary['non_container_blocks'] = int(summary.get('non_container_blocks') or 0) + 1

        is_leaf_eligible = (not has_children) and block_type in _STUDENTMODULE_FALLBACK_DENOMINATOR_TYPES
        if block_type == 'problem':
            problem_total += 1
        if is_leaf_eligible:
            unit_key = next_unit or raw_key
            component_to_unit[raw_key] = unit_key
            leaf_eligible_units.add(unit_key if completion_units else raw_key)
            eligible = summary['eligible_breakdown_by_type']
            eligible[block_type] = int(eligible.get(block_type) or 0) + 1
        else:
            excluded = summary['excluded_breakdown_by_type']
            excluded[block_type] = int(excluded.get(block_type) or 0) + 1
        if next_unit:
            component_to_unit.setdefault(raw_key, next_unit)

        for child in reversed(children):
            bank = {'key': raw_key, 'selected_child': _safe_str(child)} if is_itembank else current_itembank
            stack.append((child, next_subsection, next_unit, bank))

    planned_components: list[dict[str, Any]] = []
    reserved_numbers = {item['quiz_number'] for item in planned_candidates if item['quiz_number'] is not None}
    next_number = 1
    for position, item in enumerate(planned_candidates, start=1):
        row = dict(item)
        # Preserve course order; unnamed graded Quiz subsections use only the
        # unused Quiz numbers, never positions occupied by Final/Unit children.
        if row['assessment_type'] == 'quiz':
            if row['quiz_number'] is None:
                while next_number in reserved_numbers:
                    next_number += 1
                row['quiz_number'] = next_number
                reserved_numbers.add(next_number)
            row['name'] = f"Quiz {row['quiz_number']}"
        row['order'] = position
        planned_components.append(row)

    subsection_total = len(completion_units)
    leaf_eligible_total = len(leaf_eligible_units)
    summary['subsection_total'] = subsection_total
    summary['leaf_eligible_total'] = leaf_eligible_total
    summary['problem_total'] = problem_total
    summary['eligible_total'] = subsection_total or leaf_eligible_total or problem_total or None
    summary['completion_unit_keys'] = sorted(list(completion_units))
    summary['component_to_completion_unit'] = component_to_unit
    summary['component_to_completion_unit_count'] = len(component_to_unit)
    summary['denominator_source'] = (
        'lms_modulestore_reachable_subsections'
        if subsection_total
        else 'lms_modulestore_reachable_leaf_learning_components'
    )

    index['planned_components'] = planned_components
    index['assessment_plan_complete'] = structure_complete
    index['problem_to_subsection'] = problem_to_subsection
    index['display_names'] = display_names
    return index


def _build_course_learning_index(course_key: Any) -> dict[str, Any]:
    """Build the analytics course index inside one modulestore bulk operation.

    Large Split Modulestore courses can contain more than a thousand reachable
    XBlocks. Calling get_item() for every block outside bulk_operations causes
    repeated Mongo round-trips. The bulk context is request-scoped, so it keeps
    published course data fresh while allowing the modulestore to prefetch/reuse
    documents during this single traversal.
    """
    if not course_key:
        return _materialize_course_learning_index(course_key)

    try:
        _CourseKey, modulestore = _load_openedx_modules()
        store = modulestore()
    except Exception:
        # Preserve the structured error response produced by the materializer.
        return _materialize_course_learning_index(course_key)

    bulk_operations = getattr(store, 'bulk_operations', None)
    if not callable(bulk_operations):
        return _materialize_course_learning_index(course_key, store=store)

    try:
        with bulk_operations(course_key):
            return _materialize_course_learning_index(course_key, store=store)
    except Exception:
        # Keep the pre-optimization behavior as a safety net.  bulk_operations()
        # is only a read-performance optimization; if a backend/context-manager
        # implementation rejects it, fall back to the original traversal rather
        # than turning class analytics into a hard 500.
        return _materialize_course_learning_index(course_key, store=store)


def _course_learning_index(course_key: Any) -> dict[str, Any]:
    """Return one request-local unified course learning index."""
    cache = _COURSE_LEARNING_INDEX_REQUEST_CACHE.get()
    if cache is None:
        return _build_course_learning_index(course_key)

    cache_key = _safe_str(course_key)
    if cache_key not in cache:
        cache[cache_key] = _build_course_learning_index(course_key)
    return cache[cache_key]


def _course_outline_quiz_components(course_key: Any) -> list[dict[str, Any]]:
    index = _course_learning_index(course_key)
    return [dict(item) for item in (index.get('planned_components') or [])]


def _component_grade_snapshot(course_key: Any, users: list[Any]) -> dict[int, list[dict[str, Any]]]:
    """Best-effort subsection/component grade breakdown.

    Open edX keeps course-level grades in PersistentCourseGrade and, on most
    modern installs, subsection grades in PersistentSubsectionGrade. Field names
    vary by release, so this function only reads with getattr and never fails the
    whole class analytics response.
    """
    result: dict[int, list[dict[str, Any]]] = {}
    if not course_key or not users:
        return result
    planned_components = _course_outline_quiz_components(course_key)
    try:
        PersistentSubsectionGrade, _source, _import_error = _persistent_subsection_grade_model()
        user_ids = [getattr(user, 'id', None) for user in users if getattr(user, 'id', None) is not None]
        rows = (
            PersistentSubsectionGrade.objects.filter(course_id=course_key, user_id__in=user_ids)
            if PersistentSubsectionGrade is not None else []
        )
    except Exception:
        rows = []

    course_index = _course_learning_index(course_key)
    indexed_display_names = course_index.get('display_names') or {}
    display_cache: dict[str, str] = {}

    def _display_name_for_usage(usage_key: Any) -> str:
        raw = _safe_str(usage_key)
        if not raw:
            return 'Điểm thành phần'
        if raw in display_cache:
            return display_cache[raw]
        indexed = indexed_display_names.get(raw)
        if indexed:
            display_cache[raw] = _safe_str(indexed)
            return display_cache[raw]
        display = raw
        try:
            CourseKey, modulestore = _load_openedx_modules()
            block = _get_item_best_effort(modulestore(), usage_key)
            block_name = getattr(block, 'display_name', None) or getattr(block, 'display_name_with_default', None)
            if callable(block_name):
                block_name = block_name()
            if block_name:
                display = _safe_str(block_name)
        except Exception:
            pass
        display_cache[raw] = display
        return display

    for row in rows:
        try:
            uid = int(getattr(row, 'user_id', 0) or 0)
            usage_key = getattr(row, 'usage_key', None) or getattr(row, 'subsection_usage_key', None) or getattr(row, 'block_key', None)
            earned_graded = getattr(row, 'earned_graded', None)
            possible_graded = getattr(row, 'possible_graded', None)
            earned_all = getattr(row, 'earned_all', None)
            possible_all = getattr(row, 'possible_all', None)
            earned = earned_graded if earned_graded is not None else earned_all
            possible = possible_graded if possible_graded is not None else possible_all
            percent = None
            try:
                if possible is not None and float(possible) > 0 and earned is not None:
                    percent = float(earned) / float(possible) * 100.0
            except Exception:
                percent = None
            result.setdefault(uid, []).append({
                'key': _safe_str(usage_key),
                'usage_key': _safe_str(usage_key),
                'name': _display_name_for_usage(usage_key),
                'category': 'subsection',
                'earned': float(earned) if earned is not None else None,
                'possible': float(possible) if possible is not None else None,
                'percent': round(percent, 2) if percent is not None else None,
                'submitted_at': _datetime_iso(getattr(row, 'modified', None) or getattr(row, 'updated_at', None) or getattr(row, 'created', None)),
                'source': 'PersistentSubsectionGrade',
            })
        except Exception:
            continue
    for items in result.values():
        items.sort(key=lambda item: _safe_str(item.get('name') or item.get('key')))
    # Ulmo deployments do not always have PersistentSubsectionGrade populated.
    # Fill missing subsection scores by usage key, even for learners whose
    # persistent gradebook is only partially populated. Keep valid persisted
    # scores (including zero) authoritative. This keeps
    # Student Progress useful without fabricating a score when Open edX really
    # has no saved grade state.
    try:
        # Prune only with a complete traversal. Include every mapped subsection,
        # even when it is not named Quiz/Final or is absent from the outline.
        missing = None
        candidates = users
        mapping = course_index.get('problem_to_subsection') or {}
        if course_index.get('assessment_plan_complete') is True and mapping:
            sections = {_safe_str(group['key']) for group in mapping.values()}
            missing = {}
            candidates = []
            for user in users:
                uid = getattr(user, 'id', None)
                if uid is None:
                    continue
                known = {item['key'] for item in result.get(uid, []) if item.get('percent') is not None}
                needed = sections - known
                if needed:
                    missing[uid] = needed
                    candidates.append(user)
        fallback = _student_module_problem_grade_snapshot(course_key, candidates, missing) if candidates else {}
        for uid, items in fallback.items():
            merged = {
                _safe_str(item.get('usage_key') or item.get('key')): item
                for item in result.get(uid, [])
            }
            for item in items:
                key = _safe_str(item.get('usage_key') or item.get('key'))
                existing = merged.get(key)
                if existing is None or existing.get('percent') is None:
                    merged[key] = item
            result[uid] = sorted(merged.values(), key=lambda item: _safe_str(item.get('name') or item.get('key')))
    except Exception:
        pass
    if planned_components:
        user_ids = [int(getattr(user, 'id', 0) or 0) for user in users if getattr(user, 'id', None) is not None]
        for uid in user_ids:
            merged = {
                _safe_str(item.get('usage_key') or item.get('key')): dict(item)
                for item in result.get(uid, [])
            }
            for planned in planned_components:
                key = _safe_str(planned.get('usage_key') or planned.get('key'))
                existing = merged.get(key)
                merged[key] = {**planned, **(existing or {})}
                merged[key]['planned'] = bool(existing.get('planned', False)) if existing else True
                # Use the current subsection identity while preserving actual
                # points/source. Unattempted assignments remain null shells.
                for field in ('name', 'assessment_type', 'quiz_number', 'order', 'block_type'):
                    if field in planned:
                        merged[key][field] = planned[field]
            result[uid] = sorted(merged.values(), key=lambda item: _safe_str(item.get('name') or item.get('key')))
    return result


def _subsection_problem_index(course_key: Any) -> dict[str, dict[str, Any]]:
    """Map problem usage keys to their nearest subsection from the unified index."""
    index = _course_learning_index(course_key)
    return {
        key: dict(value)
        for key, value in (index.get('problem_to_subsection') or {}).items()
    }


def _stored_itembank_grade_scope(course_key: Any, user_ids: list, index: dict, StudentModule: Any, bank_sections: dict, missing: dict | None) -> dict:
    """Read persisted selections; never promote stale/incomplete random scores."""
    banks = index.get('itembanks') or {}
    problem_banks = index.get('problem_to_itembank') or {}
    if not banks:
        return {}
    targets = {
        key: [uid for uid in user_ids if missing is None or bank_sections[key] & missing[uid]]
        for key in bank_sections
    }
    targets = {key: ids for key, ids in targets.items() if ids}
    if not targets:
        return {}
    state_rows = StudentModule.objects.filter(
        course_id=course_key, student_id__in=user_ids, module_state_key__in=list(targets),
    ).only('student_id', 'module_state_key', 'state')
    states = {(int(row.student_id), _safe_str(row.module_state_key)): row.state for row in state_rows}
    by_child = {}
    for key, metadata in problem_banks.items():
        by_child.setdefault((metadata['key'], metadata['selected_child']), set()).add(key)
    scopes = {}
    for bank_key, ids in targets.items():
        bank = banks[bank_key]
        children = set(bank['children'])
        for uid in ids:
            identity = (int(uid), bank_key)
            scopes[identity] = None
            try:
                state = states.get(identity)
                state = json.loads(state) if isinstance(state, str) else state
                selected = state.get('selected') if isinstance(state, dict) else None
                if not isinstance(selected, list):
                    continue
                count = int(bank['max_count'])
                target = len(children) if count < 0 else min(count, len(children))
                keys = []
                for entry in selected:
                    if not isinstance(entry, (list, tuple)) or len(entry) != 2 or not all(isinstance(part, str) for part in entry):
                        raise ValueError('invalid stored selection')
                    keys.append(_safe_str(course_key.make_usage_key(*entry)))
                if len(keys) != target or len(set(keys)) != len(keys) or not set(keys).issubset(children):
                    continue
                scopes[identity] = {
                    problem for child in keys for problem in by_child.get((bank_key, child), ())
                }
            except (AttributeError, KeyError, TypeError, ValueError):
                continue
    return scopes


def _student_module_problem_grade_snapshot(course_key: Any, users: list[Any], missing: dict | None = None) -> dict[int, list[dict[str, Any]]]:
    """Fallback component grades from StudentModule problem grade/max_grade."""
    result: dict[int, list[dict[str, Any]]] = {}
    if not course_key or not users:
        return result
    try:
        StudentModule, _source, _import_error = _student_module_model()
        if StudentModule is None:
            return result
        user_ids = [getattr(user, 'id', None) for user in users if getattr(user, 'id', None) is not None]
    except Exception:
        return result
    course_index = _course_learning_index(course_key)
    problem_index = course_index.get('problem_to_subsection') or {}
    problem_banks = course_index.get('problem_to_itembank') or {}
    bank_sections = {}
    for key, metadata in problem_banks.items():
        section = _safe_str((problem_index.get(key) or {}).get('key'))
        bank_sections.setdefault(metadata['key'], set()).add(section)
    scopes = _stored_itembank_grade_scope(course_key, user_ids, course_index, StudentModule, bank_sections, missing)
    filters = {}
    if missing is not None:
        # A single bounded batch query. Check each learner's own scope again
        # below, since selections and missing subsections may differ.
        needed = set().union(*missing.values())
        keys = {
            key for key, group in problem_index.items()
            if key not in problem_banks and _safe_str(group['key']) in needed
        }
        for selected in scopes.values():
            if selected:
                keys.update(selected)
        if not keys:
            return result
        filters['module_state_key__in'] = sorted(keys)
    rows = list(StudentModule.objects.filter(
        course_id=course_key, student_id__in=user_ids, module_type='problem', **filters,
    ).only('student_id', 'module_state_key', 'grade', 'max_grade', 'modified'))
    scored = set()
    for row in rows:
        try:
            if row.grade is not None and row.max_grade is not None and float(row.max_grade) > 0:
                scored.add((int(row.student_id), _safe_str(row.module_state_key)))
        except (TypeError, ValueError):
            continue
    blocked_subsections = set()
    for (uid, bank_key), selected in scopes.items():
        if selected is None or not all((uid, key) in scored for key in selected):
            blocked_subsections.update((uid, section) for section in bank_sections[bank_key])
    buckets: dict[tuple[int, str], dict[str, Any]] = {}
    for row in rows:
        try:
            uid = int(getattr(row, 'student_id', 0) or 0)
            problem_key = _safe_str(getattr(row, 'module_state_key', None) or getattr(row, 'usage_key', None) or '')
            grade = getattr(row, 'grade', None)
            max_grade = getattr(row, 'max_grade', None)
            if uid <= 0 or grade is None or max_grade is None:
                continue
            possible = float(max_grade)
            if possible <= 0:
                continue
            earned = float(grade)
            group = problem_index.get(problem_key) or {'key': problem_key or 'problem_grade', 'name': problem_key or 'Problem grades', 'category': 'problem'}
            bucket_key = (uid, _safe_str(group.get('key') or group.get('name')))
            if missing is not None and bucket_key[1] not in missing.get(uid, ()):
                continue
            if bucket_key in blocked_subsections:
                continue
            bank = problem_banks.get(problem_key)
            if bank and problem_key not in (scopes.get((uid, bank['key'])) or set()):
                continue
            bucket = buckets.setdefault(bucket_key, {
                'key': _safe_str(group.get('key') or group.get('name')),
                'usage_key': _safe_str(group.get('key') or group.get('name')),
                'name': _safe_str(group.get('name') or group.get('key') or 'Điểm thành phần'),
                'category': group.get('category') or 'subsection',
                'earned': 0.0,
                'possible': 0.0,
                'problem_count': 0,
                'submitted_at_raw': None,
                'source': 'StudentModule.problem_grade',
            })
            bucket['earned'] += earned
            bucket['possible'] += possible
            bucket['problem_count'] += 1
            bucket['submitted_at_raw'] = _latest_datetime_iso(bucket.get('submitted_at_raw'), getattr(row, 'modified', None) or getattr(row, 'updated_at', None) or getattr(row, 'created', None))
        except Exception:
            continue
    for (uid, _key), bucket in buckets.items():
        possible = float(bucket.get('possible') or 0.0)
        earned = float(bucket.get('earned') or 0.0)
        percent = round((earned / possible) * 100.0, 2) if possible > 0 else None
        result.setdefault(uid, []).append({
            'key': bucket['key'],
            'usage_key': bucket['usage_key'],
            'name': bucket['name'],
            'category': bucket['category'],
            'earned': round(earned, 2),
            'possible': round(possible, 2),
            'percent': percent,
            'submitted_at': _datetime_iso(bucket.get('submitted_at_raw')),
            'problem_count': int(bucket.get('problem_count') or 0),
            'source': bucket['source'],
        })
    for items in result.values():
        items.sort(key=lambda item: _safe_str(item.get('name') or item.get('key')))
    return result


def _extract_completion_percent_from_payload(value: Any) -> float | None:
    """Extract Course completion percent from nested official progress payloads.

    Open edX releases differ: some Course Home APIs return ``percent`` directly,
    others return completed/total counts or complete/incomplete summary objects.
    This extractor intentionally avoids grade-only keys and is used only on
    payloads that came from Course Home / completion APIs.
    """
    seen: set[int] = set()
    preferred_keys = {
        'course_completion_percent', 'courseCompletionPercent', 'completion_percent',
        'completionPercent', 'percent_complete', 'percentComplete', 'completion_rate',
        'completionRate', 'course_completion', 'courseCompletion', 'completed_percent',
        'completedPercent', 'progress_percent', 'progressPercent', 'percent',
        'percentage', 'value',
    }

    def as_number(raw: Any) -> float | None:
        try:
            return float(raw)
        except Exception:
            return None

    def as_percent(raw: Any) -> float | None:
        number = as_number(raw)
        if number is None:
            return None
        if 0 <= number <= 1:
            number *= 100.0
        if 0 <= number <= 100:
            return round(number, 2)
        return None

    def percent_from_counts(node: dict[str, Any]) -> float | None:
        completed = (
            node.get('completed_blocks')
            or node.get('complete_count')
            or node.get('completed_count')
            or node.get('completed')
            or node.get('complete')
            or node.get('done')
            or node.get('visited')
        )
        total = (
            node.get('total_blocks')
            or node.get('total_count')
            or node.get('block_count')
            or node.get('total')
            or node.get('required')
            or node.get('possible')
        )
        completed_number = as_number(completed)
        total_number = as_number(total)
        if completed_number is not None and total_number and total_number > 0:
            return round(max(0.0, min(100.0, completed_number / total_number * 100.0)), 2)

        incomplete = (
            node.get('incomplete_blocks')
            or node.get('incomplete_count')
            or node.get('incomplete')
            or node.get('not_completed')
            or node.get('remaining')
            or node.get('todo')
        )
        incomplete_number = as_number(incomplete)
        if completed_number is not None and incomplete_number is not None and completed_number + incomplete_number > 0:
            return round(max(0.0, min(100.0, completed_number / (completed_number + incomplete_number) * 100.0)), 2)
        return None

    def walk(node: Any, depth: int = 0) -> float | None:
        if depth > 8:
            return None
        if isinstance(node, dict):
            marker = id(node)
            if marker in seen:
                return None
            seen.add(marker)
            for key in preferred_keys:
                if key not in node:
                    continue
                value = node.get(key)
                if isinstance(value, dict):
                    nested = walk(value, depth + 1)
                    if nested is not None:
                        return nested
                percent = as_percent(value)
                if percent is not None:
                    return percent
            counted = percent_from_counts(node)
            if counted is not None:
                return counted
            for child_key in (
                'completion', 'course_completion', 'courseCompletion', 'progress',
                'course_progress', 'courseProgress', 'summary', 'data', 'result',
                'completion_summary', 'completionSummary', 'progress_summary',
                'progressSummary', 'progressTab', 'courseware', 'home', 'body',
            ):
                if child_key in node:
                    nested = walk(node.get(child_key), depth + 1)
                    if nested is not None:
                        return nested
        elif isinstance(node, list):
            for item in node:
                nested = walk(item, depth + 1)
                if nested is not None:
                    return nested
        return None

    return walk(value)


def _payload_has_completion_summary(value: Any, depth: int = 0) -> bool:
    if depth > 6:
        return False
    if isinstance(value, dict):
        summary = value.get('completion_summary') or value.get('completionSummary')
        if isinstance(summary, dict) and (
            'complete_count' in summary
            or 'completed_count' in summary
            or 'incomplete_count' in summary
        ):
            return True
        return any(_payload_has_completion_summary(child, depth + 1) for child in value.values())
    if isinstance(value, list):
        return any(_payload_has_completion_summary(item, depth + 1) for item in value)
    return False


def _serialize_response_payload(response: Any) -> Any:
    try:
        data = getattr(response, 'data', None)
        if data is not None:
            return data
    except Exception:
        pass
    try:
        import json
        raw = getattr(response, 'content', b'') or b''
        if raw:
            return json.loads(raw.decode('utf-8'))
    except Exception:
        pass
    return {}


def _course_home_view_response(view_cls: Any, request: Any, course_key: Any, course_id_text: str) -> Any | None:
    """Call Course Home progress views across Open edX signature variants."""
    try:
        view = view_cls.as_view()
    except Exception:
        return None
    call_variants = [
        {'course_id': course_id_text},
        {'course_key_string': course_id_text},
        {'course_key': course_key},
        {'course_key': course_id_text},
        {'course_id': course_key},
        {'course_key_string': course_key},
        {},
    ]
    for kwargs in call_variants:
        try:
            return view(request, **kwargs)
        except TypeError:
            continue
        except Exception:
            continue
    return None


def _authenticate_synthetic_request(request: Any, user: Any) -> None:
    """Attach learner identity to RequestFactory requests for DRF/Django views.

    Course Home progress is exposed by the exact LMS URL
    ``/api/course_home/progress/<course_id>`` and resolves the learner from
    ``request.user``.  DRF views may ignore a bare ``request.user`` unless the
    request is force-authenticated, so set both forms when available.
    """
    try:
        request.user = user
    except Exception:
        pass
    try:
        from rest_framework.test import force_authenticate  # type: ignore
        force_authenticate(request, user=user)
    except Exception:
        pass


def _course_home_resolved_response(request: Any, course_id_text: str) -> tuple[Any | None, str | None]:
    """Call the actual Course Home progress route registered in this LMS.

    Ulmo deployments can name the backing class differently from upstream
    examples.  The browser-proven source on this system is
    ``/api/course_home/progress/<course_id>``.  Resolving and invoking the
    registered callback avoids guessing class names such as ProgressTabView.
    """
    try:
        from django.urls import resolve  # type: ignore
    except Exception:
        return None, None
    paths = [
        f'/api/course_home/progress/{course_id_text}',
        f'/api/course_home/progress/{course_id_text}/',
        f'/api/course_home/v1/progress/{course_id_text}',
        f'/api/course_home/v1/progress/{course_id_text}/',
    ]
    for path in paths:
        try:
            match = resolve(path)
        except Exception:
            continue
        try:
            return match.func(request, *match.args, **match.kwargs), path
        except TypeError:
            try:
                return match.func(request, **match.kwargs), path
            except Exception:
                continue
        except Exception:
            continue
    return None, None


def _completion_api_progress_snapshot(course_key: Any, users: list[Any]) -> dict[int, dict[str, Any]]:
    """Read the exact completion summary used by the Open edX Course Home card."""
    result: dict[int, dict[str, Any]] = {}
    if not course_key or not users:
        return result
    try:
        courseware_courses = importlib.import_module('lms.djangoapps.courseware.courses')
        get_summary = getattr(courseware_courses, 'get_course_blocks_completion_summary')
        from lms.djangoapps.course_blocks.transformers.itembank_read_only import (
            observe_itembank_selections_read_only,
        )
    except Exception:
        return result

    for user in users:
        uid = int(getattr(user, 'id', 0) or 0)
        if uid <= 0:
            continue
        try:
            with optional_reporting_dependency() as refused_sql, observe_itembank_selections_read_only() as selection_observation:
                payload = get_summary(course_key, user)
        except Exception:
            result[uid] = {
                'official_progress_status': 'unavailable',
                'fallback_reason': 'official_progress_unavailable_read_only',
            }
            continue
        if refused_sql:
            result[uid] = {
                'official_progress_status': 'unavailable',
                'fallback_reason': 'official_progress_requires_primary_sql',
            }
            continue
        if selection_observation.requires_write:
            result[uid] = {
                'itembank_selection_status': selection_observation.status,
                'itembank_selection_issue_count': len(selection_observation.issues),
                'itembank_selection_issues': selection_observation.issues,
                'official_progress_status': 'unavailable',
                'fallback_reason': 'itembank_selection_not_ready_read_only',
            }
            continue
        if not isinstance(payload, dict):
            continue
        summary = payload.get('completion_summary') if isinstance(payload.get('completion_summary'), dict) else payload
        try:
            completed = max(0, int(summary.get('complete_count') or 0))
            incomplete = max(0, int(summary.get('incomplete_count') or 0))
            locked = max(0, int(summary.get('locked_count') or 0))
        except Exception:
            continue
        total = completed + incomplete + locked
        if total <= 0:
            continue
        result[uid] = {
            'percent': round(completed / total * 100.0, 2),
            'source': 'CourseHomeOfficial:get_course_blocks_completion_summary',
            'completed_blocks': completed,
            'total_blocks': total,
            'complete_count': completed,
            'incomplete_count': incomplete,
            'locked_count': locked,
            'itembank_selection_status': 'ready',
        }
    return result


def _course_home_progress_snapshot(course_key: Any, users: list[Any]) -> dict[int, dict[str, Any]]:
    """Return official completion without invoking synthetic HTTP/view routes.

    Runtime measurements on Ulmo show the direct API returns 32 learners in
    2.567 seconds cold, while RequestFactory route emulation took 19-23 seconds
    and still fell back. StudentModule remains the explicit fallback in
    ``_completion_snapshot`` when this API is unavailable.
    """
    return _completion_api_progress_snapshot(course_key, users)


def _completion_snapshot(course_key: Any, users: list[Any], *, skip_course_home_progress: bool = False) -> tuple[dict[int, dict[str, Any]], int | None]:
    result: dict[int, dict[str, Any]] = {}
    total_blocks: int | None = None
    if not course_key or not users:
        return result, total_blocks
    user_ids = [getattr(user, 'id', None) for user in users if getattr(user, 'id', None) is not None]
    if not skip_course_home_progress:
        official_progress = _course_home_progress_snapshot(course_key, users)
        if official_progress:
            result.update(official_progress)
    # v25.9.16.5.93 deliberately skips BlockCompletion row counts for Course
    # completion fallback. In large courses this table can be heavy to aggregate,
    # and its rows are not the same denominator that CMS displays for the class
    # view. Official Course Home progress is still attempted above; if it is not
    # available, the fast StudentModule sequential-only fallback below is used.
    denominator_snapshot = _completion_denominator_block_snapshot(course_key)
    try:
        total_blocks = denominator_snapshot.get('eligible_total')
    except Exception:
        total_blocks = None
    # v25.9.16.5.98: do not scan all StudentModule rows for progress.
    # On UAT, learners who had not studied still had 15 `itembank` rows because
    # Problem Bank random selection created state such as {"selected": ...}.
    # Those rows caused false completion.  The CMS card for this course is
    # Course completion = completed sequential/subsection rows / total reachable
    # sequential/subsections.  Therefore, when the course has reachable
    # sequentials, query only `module_type='sequential'` and only the small state
    # field needed to check `position > 0`.
    try:
        StudentModule, _source, _import_error = _student_module_model()
        student_module_rows = []
        subsection_total = int((denominator_snapshot or {}).get('subsection_total') or 0)
        completion_unit_keys = set((denominator_snapshot or {}).get('completion_unit_keys') or [])
        if StudentModule is None:
            student_module_rows = []
        elif subsection_total > 0:
            qs = (
                StudentModule.objects
                .filter(course_id=course_key, student_id__in=user_ids, module_type='sequential')
                .values('student_id', 'module_state_key', 'state', 'modified')
                .iterator(chunk_size=1000)
            )
            raw_counts: dict[int, int] = {int(uid): 0 for uid in user_ids if uid is not None}
            completed_units_by_uid: dict[int, set[str]] = {int(uid): set() for uid in user_ids if uid is not None}
            last_activity_by_uid: dict[int, Any] = {}
            ignored_counts: dict[int, int] = {int(uid): 0 for uid in user_ids if uid is not None}
            for sm_row in qs:
                uid = int(sm_row.get('student_id') or 0)
                if uid <= 0:
                    continue
                raw_counts[uid] = raw_counts.get(uid, 0) + 1
                module_key = _safe_str(sm_row.get('module_state_key'))
                if completion_unit_keys and module_key not in completion_unit_keys:
                    ignored_counts[uid] = ignored_counts.get(uid, 0) + 1
                    continue
                if _student_module_sequential_state_has_position(sm_row.get('state')):
                    completed_units_by_uid.setdefault(uid, set()).add(module_key)
                    last_activity_by_uid[uid] = _latest_datetime_iso(last_activity_by_uid.get(uid), _datetime_iso(sm_row.get('modified')))
                else:
                    ignored_counts[uid] = ignored_counts.get(uid, 0) + 1
            student_module_rows = [
                {
                    'student_id': int(uid),
                    'completed': len(completed_units_by_uid.get(int(uid), set())),
                    'raw_activity_rows': len(completed_units_by_uid.get(int(uid), set())),
                    'activity_unit_keys_sample': sorted(list(completed_units_by_uid.get(int(uid), set())))[:20],
                    'raw_rows': raw_counts.get(int(uid), 0),
                    'ignored_rows': ignored_counts.get(int(uid), 0),
                    'last_activity': last_activity_by_uid.get(int(uid)),
                    'fallback_mode': 'sequential_position_only',
                }
                for uid in user_ids if uid is not None
            ]
        else:
            # Last-resort legacy fallback for unusual courses without any reachable
            # sequential/subsection. This path still excludes itembank and containers.
            raw_student_module_rows = (
                StudentModule.objects
                .filter(course_id=course_key, student_id__in=user_ids, module_type__in=list(_STUDENTMODULE_ACTIVITY_DENOMINATOR_TYPES))
                .values('student_id', 'module_state_key', 'module_type', 'state', 'grade', 'max_grade', 'modified')
                .iterator(chunk_size=1000)
            )
            raw_counts: dict[int, int] = {int(uid): 0 for uid in user_ids if uid is not None}
            activity_units_by_uid: dict[int, set[str]] = {int(uid): set() for uid in user_ids if uid is not None}
            raw_activity_rows_by_uid: dict[int, int] = {int(uid): 0 for uid in user_ids if uid is not None}
            last_activity_by_uid: dict[int, Any] = {}
            ignored_counts: dict[int, int] = {int(uid): 0 for uid in user_ids if uid is not None}
            component_to_unit = (denominator_snapshot or {}).get('component_to_completion_unit') or {}
            for sm_row in raw_student_module_rows:
                uid = int(sm_row.get('student_id') or 0)
                if uid <= 0:
                    continue
                raw_counts[uid] = raw_counts.get(uid, 0) + 1
                if _student_module_row_has_learning_activity(sm_row):
                    raw_activity_rows_by_uid[uid] = raw_activity_rows_by_uid.get(uid, 0) + 1
                    module_key = _safe_str(sm_row.get('module_state_key'))
                    unit_key = component_to_unit.get(module_key) or module_key
                    if unit_key:
                        activity_units_by_uid.setdefault(uid, set()).add(unit_key)
                    last_activity_by_uid[uid] = _latest_datetime_iso(last_activity_by_uid.get(uid), _datetime_iso(sm_row.get('modified')))
                else:
                    ignored_counts[uid] = ignored_counts.get(uid, 0) + 1
            student_module_rows = [
                {
                    'student_id': int(uid),
                    'completed': len(activity_units_by_uid.get(int(uid), set())),
                    'raw_activity_rows': raw_activity_rows_by_uid.get(int(uid), 0),
                    'activity_unit_keys_sample': sorted(list(activity_units_by_uid.get(int(uid), set())))[:20],
                    'raw_rows': raw_counts.get(int(uid), 0),
                    'ignored_rows': ignored_counts.get(int(uid), 0),
                    'last_activity': last_activity_by_uid.get(int(uid)),
                    'fallback_mode': 'legacy_leaf_activity_without_sequentials',
                }
                for uid in user_ids if uid is not None
            ]
        for row in student_module_rows:
            uid = int(row.get('student_id') or 0)
            completed = int(row.get('completed') or 0)
            raw_rows = int(row.get('raw_rows') or 0)
            raw_activity_rows = int(row.get('raw_activity_rows') or 0)
            ignored_rows = int(row.get('ignored_rows') or 0)
            last_activity = row.get('last_activity')
            bucket = result.setdefault(uid, {'source': 'StudentModuleSequentialFallback'})
            source_text = _safe_str(bucket.get('source')).lower()
            official = ('coursehome' in source_text or 'completionapi' in source_text or 'courseprogress' in source_text)
            bucket['student_module_raw_rows'] = raw_rows
            bucket['student_module_ignored_rows'] = ignored_rows
            bucket['student_module_raw_activity_rows'] = raw_activity_rows
            bucket['student_module_activity_unit_keys_sample'] = row.get('activity_unit_keys_sample') or []
            bucket['student_module_activity_blocks'] = completed
            bucket['student_module_completed_blocks'] = completed
            bucket['student_module_last_activity_at'] = _datetime_iso(last_activity) or last_activity
            bucket['student_module_source'] = _source or 'StudentModule'
            bucket['student_module_fallback_mode'] = row.get('fallback_mode')
            if not official:
                bucket['source'] = 'StudentModuleSequentialFallback' if subsection_total > 0 else 'StudentModuleLeafFallback'
                bucket['completed_blocks'] = completed
                bucket['last_activity_at'] = _datetime_iso(last_activity) or last_activity
            elif bucket.get('completed_blocks') is None:
                bucket['completed_blocks'] = completed
            if bucket.get('last_activity_at') is None:
                bucket['last_activity_at'] = _datetime_iso(last_activity) or last_activity
            # Valid fallback exists even when completed is 0. This is required so
            # learners with only itembank rows become 0/8, not N/A or 15/8.
            bucket['has_student_module_fallback'] = bool(total_blocks)
            bucket['student_module_fallback_rule'] = 'sequential_position_rows_only' if subsection_total > 0 else 'leaf_activity_rows_grouped_by_reachable_units'
            bucket['student_module_denominator_rule'] = 'reachable_sequential_subsections_first_then_leaf_components'
            bucket['student_module_denominator_source'] = (denominator_snapshot or {}).get('denominator_source')
            bucket['student_module_denominator_breakdown'] = (denominator_snapshot or {}).get('eligible_breakdown_by_type')
            bucket['student_module_subsection_total'] = (denominator_snapshot or {}).get('subsection_total')
            bucket['student_module_leaf_eligible_total'] = (denominator_snapshot or {}).get('leaf_eligible_total')
            bucket['student_module_completion_unit_keys_sample'] = (denominator_snapshot or {}).get('completion_unit_keys_sample')
            bucket['student_module_component_to_completion_unit_count'] = (denominator_snapshot or {}).get('component_to_completion_unit_count')
            bucket['student_module_content_tree_breakdown'] = (denominator_snapshot or {}).get('breakdown_by_type')
            bucket['student_module_content_tree_raw_reachable_blocks'] = (denominator_snapshot or {}).get('raw_reachable_blocks')
            bucket['student_module_content_tree_non_container_blocks'] = (denominator_snapshot or {}).get('non_container_blocks')
            bucket['student_module_content_tree_leaf_blocks'] = (denominator_snapshot or {}).get('leaf_blocks')
            bucket['student_module_denominator_error'] = (denominator_snapshot or {}).get('error')
    except Exception as exc:
        for uid in user_ids:
            try:
                key = int(uid or 0)
            except Exception:
                continue
            if key > 0:
                result.setdefault(key, {})['student_module_error'] = _safe_str(exc)[:300]

    if total_blocks:
        for item in result.values():
            completed = item.get('completed_blocks')
            if completed is None:
                completed = item.get('student_module_completed_blocks') or 0
            source_text = _safe_str(item.get('source')).lower()
            official = ('coursehome' in source_text or 'completionapi' in source_text or 'courseprogress' in source_text)
            if not official or item.get('total_blocks') is None:
                item['total_blocks'] = total_blocks
            # Official Course Home/Completion API remains preferred. When it is
            # unavailable but StudentModule counts exist, expose a deliberate
            # fallback completion ratio. This is the production recovery path for
            # Ulmo deployments where /api/course_home/progress is not active in
            # the connector process but StudentModule rows are populated.
            if item.get('percent') is None and item.get('has_student_module_fallback'):
                item['percent'] = round(max(0.0, min(100.0, float(completed or 0) / float(total_blocks) * 100.0)), 2)
                item['source'] = item.get('source') or 'StudentModuleSequentialFallback'
                item.setdefault('fallback_reason', 'course_home_progress_unavailable_student_module_sequential_counts')
            elif item.get('percent') is None and source_text.startswith('coursehomeapi'):
                item['percent'] = round(max(0.0, min(100.0, float(completed or 0) / float(total_blocks) * 100.0)), 2)
    return result, total_blocks


def _compact_progress_payload(progress: dict[str, Any]) -> dict[str, Any]:
    """Return only fields AI Server needs for class detail persistence.

    Heavy denominator samples/breakdowns were useful while debugging v86-v90,
    but sending them for every class sync wastes JSON size and LMS/AI parsing
    time. Keep canonical counts/source and drop tree diagnostics.
    """
    if not isinstance(progress, dict):
        return {}
    keys = [
        'percent',
        'source',
        'completed_blocks',
        'total_blocks',
        'last_activity_at',
        'has_student_module_fallback',
        'student_module_completed_blocks',
        'student_module_activity_blocks',
        'student_module_raw_rows',
        'student_module_ignored_rows',
        'student_module_subsection_total',
        'student_module_fallback_mode',
        'student_module_fallback_rule',
        'student_module_denominator_rule',
        'fallback_reason',
        'official_progress_status',
        'itembank_selection_status',
        'itembank_selection_issue_count',
    ]
    return {key: progress.get(key) for key in keys if key in progress and progress.get(key) is not None}


def _student_learning_results_on_selected_database_uncached(course_id: str, requested: list[dict[str, Any]], *, compact: bool = False, skip_course_home_progress: bool = False) -> list[dict[str, Any]]:
    course_key = _course_key_from_string(course_id)
    found_by_key = _student_insight_user_map(requested)
    users = []
    for item in requested:
        user = None
        if item.get('username'):
            user = found_by_key.get(item['username'])
        if user is None and item.get('openedx_user_id'):
            user = found_by_key.get(f"id:{item['openedx_user_id']}")
        if user is not None:
            users.append(user)
    enrollment = _enrollment_snapshot(course_key, users)
    grades = _persistent_grade_snapshot(course_key, users)
    component_grades = _component_grade_snapshot(course_key, users)
    assessment_plan_complete = _course_learning_index(course_key).get('assessment_plan_complete') is True
    completion, total_blocks = _completion_snapshot(course_key, users, skip_course_home_progress=skip_course_home_progress)
    results: list[dict[str, Any]] = []
    for item in requested:
        username = item.get('username') or ''
        user = found_by_key.get(username) if username else None
        if user is None and item.get('openedx_user_id'):
            user = found_by_key.get(f"id:{item['openedx_user_id']}")
        uid = int(getattr(user, 'id', 0) or 0) if user is not None else 0
        enroll = enrollment.get(uid) or {'status': 'not_enrolled' if user is not None else 'missing_user', 'is_enrolled': False}
        grade = grades.get(uid) or {}
        progress = completion.get(uid) or {}
        components = component_grades.get(uid) or []
        progress_payload = _compact_progress_payload(progress) if compact else progress
        results.append({
            'student_code': item.get('student_code') or None,
            'ap_username': item.get('ap_username') or username,
            'username': _normalize_username_input(getattr(user, 'username', username)) if user is not None else username,
            'openedx_username': getattr(user, 'username', None) if user is not None else None,
            'openedx_user_id': str(getattr(user, 'id', '') or '') if user is not None else None,
            'exists': user is not None,
            'enrollment_status': enroll.get('status'),
            'enrollment_mode': enroll.get('mode'),
            'progress_percent': progress.get('percent'),
            'progress_source': progress.get('source'),
            'grade_percent': grade.get('percent'),
            'passed': grade.get('passed'),
            'completed_blocks': progress.get('completed_blocks'),
            'total_blocks': progress.get('total_blocks') or total_blocks,
            'itembank_selection_status': progress.get('itembank_selection_status'),
            'itembank_selection_issue_count': progress.get('itembank_selection_issue_count'),
            'last_activity_at': progress.get('last_activity_at') or grade.get('modified'),
            'enrollment': enroll,
            'progress': progress_payload,
            'grade': {**grade, 'components': components},
            'component_scores': components,
            'component_grades': components,
            'assessment_plan_complete': assessment_plan_complete,
        })
    return results


def _student_learning_results_on_selected_database(
    course_id: str,
    requested: list[dict[str, Any]],
    *,
    compact: bool = False,
    skip_course_home_progress: bool = False,
) -> list[dict[str, Any]]:
    """Materialize one analytics response with one shared XBlock lookup cache.

    The cache is deliberately request-local.  It deduplicates modulestore
    get_item calls across component grades, StudentModule grouping, and
    completion denominator traversal while guaranteeing the next request sees
    the latest published course structure.
    """
    xblock_token = _XBLOCK_REQUEST_CACHE.set({})
    course_index_token = _COURSE_LEARNING_INDEX_REQUEST_CACHE.set({})
    try:
        return _student_learning_results_on_selected_database_uncached(
            course_id,
            requested,
            compact=compact,
            skip_course_home_progress=skip_course_home_progress,
        )
    finally:
        _COURSE_LEARNING_INDEX_REQUEST_CACHE.reset(course_index_token)
        _XBLOCK_REQUEST_CACHE.reset(xblock_token)


@replica_reads
def _student_learning_results(course_id: str, requested: list[dict[str, Any]], *, compact: bool = False, skip_course_home_progress: bool = False) -> list[dict[str, Any]]:
    """Default report path: always read the configured replica."""

    return _student_learning_results_on_selected_database(
        course_id,
        requested,
        compact=compact,
        skip_course_home_progress=skip_course_home_progress,
    )


@primary_reads
def _student_learning_results_primary(course_id: str, requested: list[dict[str, Any]], *, compact: bool = False, skip_course_home_progress: bool = False) -> list[dict[str, Any]]:
    """Strong read used only by the immediate post-enrollment full-sync call."""

    return _student_learning_results_on_selected_database(
        course_id,
        requested,
        compact=compact,
        skip_course_home_progress=skip_course_home_progress,
    )


def _should_skip_course_home_progress(data: dict[str, Any]) -> bool:
    """Keep legacy rollout safe while allowing v106 direct official progress."""
    legacy_skip = bool(data.get('skip_course_home_progress') or data.get('fast_student_module'))
    return legacy_skip and not bool(data.get('use_official_course_home_progress'))


def _learning_connector_diagnostics() -> dict[str, Any]:
    CourseEnrollment, ce_source, ce_error = _course_enrollment_model()
    PersistentCourseGrade, pcg_source, pcg_error = _persistent_course_grade_model()
    PersistentSubsectionGrade, psg_source, psg_error = _persistent_subsection_grade_model()
    StudentModule, sm_source, sm_error = _student_module_model()
    course_home_views: list[str] = []
    for module_name, attr in [
        ('lms.djangoapps.course_home_api.progress.views', 'CourseProgressView'),
        ('lms.djangoapps.course_home_api.progress.views', 'ProgressTabView'),
        ('lms.djangoapps.course_home_api.progress.views', 'CourseHomeProgressView'),
        ('openedx.features.course_experience.views.course_home', 'CourseHomeProgressView'),
        ('openedx.features.course_experience.views.course_home', 'CourseHomeProgressTabView'),
    ]:
        try:
            module = importlib.import_module(module_name)
            getattr(module, attr)
            course_home_views.append(f'{module_name}.{attr}')
        except Exception:
            continue
    completion_api_functions: list[str] = []
    try:
        completion_api = importlib.import_module('lms.djangoapps.courseware.courses')
        name = 'get_course_blocks_completion_summary'
        if callable(getattr(completion_api, name, None)):
            completion_api_functions.append(f'lms.djangoapps.courseware.courses.{name}')
    except Exception:
        pass
    return {
        'connector_version': CONNECTOR_VERSION,
        'connector_contract_version': CONNECTOR_CONTRACT_VERSION,
        'progress_contract': PROGRESS_CONTRACT,
        'active_http_namespace': '/api/ai-connector/v1',
        'course_learning_index_mode': 'request_local_single_traversal',
        'xblock_request_cache_enabled': True,
        'student_module_model_available': StudentModule is not None,
        'student_module_model_source': sm_source or None,
        'student_module_import_error': sm_error,
        'student_module_fallback_enabled': True,
        'student_module_progress_ratio_enabled': True,
        'student_module_progress_rule': 'activity_rows_only_excluding_empty_container_rows',
        'student_module_denominator_rule': 'reachable_leaf_learning_components_only',
        'course_enrollment_model_available': CourseEnrollment is not None,
        'course_enrollment_model_source': ce_source or None,
        'course_enrollment_import_error': ce_error,
        'persistent_course_grade_model_available': PersistentCourseGrade is not None,
        'persistent_course_grade_model_source': pcg_source or None,
        'persistent_course_grade_import_error': pcg_error,
        'persistent_subsection_grade_model_available': PersistentSubsectionGrade is not None,
        'persistent_subsection_grade_model_source': psg_source or None,
        'persistent_subsection_grade_import_error': psg_error,
        'course_home_progress_views': course_home_views,
        'completion_api_functions': completion_api_functions,
    }


def _replica_error_response(error):
    return _json_response({
        'ok': False,
        'code': 'connector_replica_unavailable',
        'message': str(error),
        'results': [],
    }, status=503)


@csrf_exempt
def student_insight_class_analytics(request):
    """Return enrollment/progress/grade snapshots for a class in one call.

    URL contract:
      POST /api/ai-connector/v1/class-analytics
      {course_id, students:[{username, student_code, openedx_user_id?}]}
    """
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    if not course_id:
        return _json_response({'ok': False, 'message': 'Thiếu course_id'}, status=400)
    requested = _student_insight_requested_students(data)
    read_consistency = normalize_analytics_read_consistency(data.get('read_consistency'))
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    if not requested:
        return _json_response({'ok': True, 'course_id': course_id, 'read_consistency': read_consistency, 'results': [], 'total': 0})
    try:
        compact = bool(data.get('compact') or data.get('lite') or data.get('minimal'))
        include_diagnostics = bool(data.get('include_diagnostics'))
        skip_course_home_progress = _should_skip_course_home_progress(data)
        reader = _student_learning_results_primary if read_consistency == 'primary_after_enrollment' else _student_learning_results
        results = reader(course_id, requested, compact=compact, skip_course_home_progress=skip_course_home_progress)
    except ConnectorReplicaError as exc:
        return _replica_error_response(exc)
    except Exception:
        return _json_response({'ok': False, 'code': 'class_analytics_failed', 'message': 'Không lấy được dữ liệu học tập CMS/Open edX', 'results': []}, status=500)
    counts: dict[str, int] = {}
    for item in results:
        status = str(item.get('enrollment_status') or 'unknown')
        counts[status] = counts.get(status, 0) + 1
    source_counts: dict[str, int] = {}
    for item in results:
        source = _safe_str(item.get('progress_source') or (item.get('progress') or {}).get('source') or 'none') or 'none'
        source_counts[source] = source_counts.get(source, 0) + 1
    learning_counts = {
        'enrolled': sum(1 for item in results if bool((item.get('enrollment') or {}).get('is_enrolled'))),
        'with_progress': sum(1 for item in results if item.get('progress_percent') is not None or item.get('completed_blocks') is not None),
        'with_progress_percent': sum(1 for item in results if item.get('progress_percent') is not None),
        'with_student_module_blocks': sum(1 for item in results if bool((item.get('progress') or {}).get('has_student_module_fallback')) or item.get('progress_source') == 'StudentModule'),
        'student_module_raw_rows': sum(int((item.get('progress') or {}).get('student_module_raw_rows') or 0) for item in results),
        'student_module_ignored_rows': sum(int((item.get('progress') or {}).get('student_module_ignored_rows') or 0) for item in results),
        'with_total_grade': sum(1 for item in results if item.get('grade_percent') is not None),
        'with_component_grades': sum(1 for item in results if item.get('component_scores')),
        'completion_sources': source_counts,
    }
    envelope = {
        'ok': True,
        'course_id': course_id,
        'connector_version': CONNECTOR_VERSION,
        'connector_contract_version': CONNECTOR_CONTRACT_VERSION,
        'read_consistency': read_consistency,
        'progress_contract': PROGRESS_CONTRACT,
        'total': len(results),
        'counts': counts,
        'learning_counts': learning_counts,
        'results': results,
    }
    if include_diagnostics:
        envelope['diagnostics'] = _learning_connector_diagnostics()
    return _json_response(envelope)


def _student_insight_enroll_results(course_id: str, requested: list[dict[str, Any]], *, mode: str = 'audit', force: bool = False, create_missing: bool = False) -> list[dict[str, Any]]:
    """Enroll AP students and add AP teachers to the mapped Open edX course.

    Students are enrolled as learners. AP teachers are created if needed and granted
    only Course Limited Staff access. Existing full Course Staff assignments created
    by earlier sync versions are downgraded. Student user creation is exact by
    RollNumber/student_code when AI Server sends it as username; AP username is
    preserved as an alias only.
    """
    course_key = _course_key_from_string(course_id)
    if course_key is None:
        return [{
            'student_code': item.get('student_code') or None,
            'ap_username': item.get('ap_username') or item.get('username') or '',
            'username': item.get('username') or '',
            'exists': False,
            'status': 'failed',
            'enrollment_status': 'failed',
            'is_enrolled': False,
            'message': 'Course ID không hợp lệ',
        } for item in requested]
    found_by_key = _student_insight_user_map(requested)
    clean_mode = str(mode or _setting_or_env('AI_CONNECTOR_DEFAULT_ENROLLMENT_MODE', _setting_or_env('AI_STUDENT_INSIGHT_DEFAULT_ENROLLMENT_MODE', 'audit')) or 'audit').strip() or 'audit'
    results: list[dict[str, Any]] = []
    CourseEnrollment, course_enrollment_source, course_enrollment_import_error = _course_enrollment_model()
    if CourseEnrollment is None:
        return [{
            'student_code': item.get('student_code') or None,
            'ap_username': item.get('ap_username') or item.get('username') or '',
            'username': item.get('username') or '',
            'exists': False,
            'status': 'failed',
            'enrollment_status': 'failed',
            'is_enrolled': False,
            'verified_after_write': False,
            'message': 'Không import được CourseEnrollment trên Open edX LMS. Đã thử common.djangoapps.student.models.CourseEnrollment và student.models.CourseEnrollment.',
            'diagnostics': {
                'course_enrollment_model_source': None,
                'course_enrollment_import_error': course_enrollment_import_error,
                'course_id': course_id,
            },
        } for item in requested]

    for item in requested:
        username = item.get('username') or ''
        person_type = str(item.get('person_type') or item.get('role') or 'student').strip().lower()
        is_teacher = person_type in {'teacher', 'staff', 'instructor'}
        student_code = str(item.get('student_code') or item.get('roll_number') or '').strip()
        if not is_teacher and not student_code:
            results.append({
                'student_code': None,
                'ap_username': item.get('ap_username') or '',
                'username': None,
                'person_type': 'student',
                'exists': False,
                'created_user': False,
                'status': 'skipped_missing_rollnumber',
                'enrollment_status': 'skipped_missing_rollnumber',
                'is_enrolled': False,
                'verified_after_write': False,
                'message': 'Thiếu RollNumber/student_code nên không tạo user CMS/Open edX và không enroll',
            })
            continue
        user = found_by_key.get(_normalize_username_input(username)) if username else None
        if user is None and item.get('openedx_user_id'):
            user = found_by_key.get(f"id:{item['openedx_user_id']}")
        created_user = False
        password_state = _existing_user_password_state(user) if user is not None else {'password_policy': 'not_created', 'password_login_enabled': None, 'password_note': ''}
        if user is None and (create_missing or item.get('create_missing')) and username:
            try:
                user, created_user, _create_status, password_state = _ensure_cms_user(item.get('raw') if item.get('raw') else item, username, 'teacher' if is_teacher else 'student')
            except Exception as exc:
                results.append({
                    'student_code': item.get('student_code') or None,
                    'ap_username': item.get('ap_username') or username,
                    'username': username,
                    'person_type': 'teacher' if is_teacher else 'student',
                    'exists': False,
                    'created_user': False,
                    'status': 'create_user_failed',
                    'enrollment_status': 'failed',
                    'is_enrolled': False,
                    'message': 'Không tạo được user CMS/Open edX' + (f": {exc}" if _connector_debug_errors_enabled() else ''),
                })
                continue
        base = {
            'student_code': item.get('student_code') or None,
            'ap_username': item.get('ap_username') or username,
            'username': username,
            'person_type': 'teacher' if is_teacher else 'student',
            'openedx_username': getattr(user, 'username', None) if user is not None else None,
            'openedx_user_id': str(getattr(user, 'id', '') or '') if user is not None else None,
            'openedx_email': getattr(user, 'email', None) if user is not None else None,
            'exists': user is not None,
            'created_user': created_user,
            **password_state,
            'enrollment_mode': clean_mode,
            'course_enrollment_model_source': course_enrollment_source,
        }
        if user is None:
            results.append({**base, 'status': 'missing_user', 'enrollment_status': 'missing_user', 'is_enrolled': False, 'message': 'Không tìm thấy user CMS/Open edX'})
            continue
        if getattr(user, 'is_active', True) is False:
            results.append({**base, 'status': 'inactive_user', 'enrollment_status': 'inactive_user', 'is_enrolled': False, 'message': 'User CMS/Open edX inactive'})
            continue

        profile_full_name = user.get_full_name() if hasattr(user, 'get_full_name') else ''
        profile_state = _ensure_user_profile(user, full_name=profile_full_name, username=username)
        base = {
            **base,
            'user_profile_ok': bool(profile_state.get('ok')),
            'user_profile_created': bool(profile_state.get('created')),
            'user_profile_model_source': profile_state.get('source'),
        }
        if not profile_state.get('ok'):
            results.append({
                **base,
                'status': 'user_profile_failed',
                'enrollment_status': 'failed',
                'is_enrolled': False,
                'verified_after_write': False,
                'message': 'User CMS thiếu profile và connector không tạo/kiểm tra được UserProfile. Enrollment trên Ulmo.3 sẽ fail với lỗi User has no profile.',
                'diagnostics': {
                    'user_profile_model_source': profile_state.get('source'),
                    'user_profile_import_error': profile_state.get('import_error'),
                    'user_profile_error': profile_state.get('error'),
                },
            })
            continue

        if is_teacher:
            try:
                CourseLimitedStaffRole, limited_staff_role_source, limited_staff_role_import_error = _course_limited_staff_role_class()
                CourseStaffRole, course_staff_role_source, course_staff_role_import_error = _course_staff_role_class()
                if CourseLimitedStaffRole is None or CourseStaffRole is None:
                    results.append({
                        **base,
                        'status': 'course_limited_staff_import_failed',
                        'enrollment_status': 'failed',
                        'is_enrolled': False,
                        'course_role': 'limited_staff',
                        'verified_after_write': False,
                        'message': 'Không import được CourseLimitedStaffRole/CourseStaffRole trên Open edX LMS.',
                        'diagnostics': {
                            'course_limited_staff_role_import_error': limited_staff_role_import_error,
                            'course_staff_role_import_error': course_staff_role_import_error,
                        },
                    })
                    continue

                limited_role = CourseLimitedStaffRole(course_key)
                full_staff_role = CourseStaffRole(course_key)
                already_limited = _course_role_has_exact_user(limited_role, user)
                had_full_staff = _course_role_has_exact_user(full_staff_role, user)

                # Grant the restricted role first so a migration never creates an
                # access gap, then remove the old full Staff role if Batch 28 or an
                # earlier sync assigned it.
                if not already_limited or force:
                    limited_role.add_users(user)
                verified_limited = _course_role_has_exact_user(limited_role, user)
                if not verified_limited:
                    results.append({
                        **base,
                        'status': 'course_limited_staff_not_verified',
                        'enrollment_status': 'failed',
                        'is_enrolled': False,
                        'course_role': 'limited_staff',
                        'verified_after_write': False,
                        'message': 'Đã gọi CourseLimitedStaffRole.add_users nhưng chưa xác nhận được giảng viên trong Limited Staff',
                    })
                    continue

                if had_full_staff:
                    full_staff_role.remove_users(user)

                verified_limited = _course_role_has_exact_user(limited_role, user)
                full_staff_remaining = _course_role_has_exact_user(full_staff_role, user)
                if not verified_limited or full_staff_remaining:
                    results.append({
                        **base,
                        'status': 'course_limited_staff_policy_not_verified',
                        'enrollment_status': 'failed',
                        'is_enrolled': False,
                        'course_role': 'limited_staff',
                        'verified_after_write': False,
                        'removed_course_staff': had_full_staff and not full_staff_remaining,
                        'full_course_staff_remaining': full_staff_remaining,
                        'message': 'Không xác nhận được policy chỉ Limited Staff cho giảng viên AP',
                    })
                    continue

                if had_full_staff:
                    status_value = 'course_limited_staff_migrated'
                    message = 'Đã chuyển giảng viên AP từ Course Staff sang Limited Staff'
                elif already_limited:
                    status_value = 'already_course_limited_staff'
                    message = 'Giảng viên AP đã có Limited Staff'
                else:
                    status_value = 'course_limited_staff_added'
                    message = 'Đã gán Limited Staff cho giảng viên AP'

                results.append({
                    **base,
                    'status': status_value,
                    'enrollment_status': 'course_limited_staff',
                    'is_enrolled': True,
                    'course_role': 'limited_staff',
                    'course_limited_staff_role_model_source': limited_staff_role_source,
                    'course_staff_role_model_source': course_staff_role_source,
                    'removed_course_staff': had_full_staff,
                    'full_course_staff_remaining': False,
                    'verified_after_write': True,
                    'message': message,
                })
            except Exception as exc:
                results.append({
                    **base,
                    'status': 'course_limited_staff_failed',
                    'enrollment_status': 'failed',
                    'is_enrolled': False,
                    'course_role': 'limited_staff',
                    'verified_after_write': False,
                    'message': 'Không gán được Limited Staff cho giảng viên AP' + (f": {exc}" if _connector_debug_errors_enabled() else ''),
                })
            continue
        try:
            enrollment = CourseEnrollment.objects.filter(user=user, course_id=course_key).first()
            if enrollment and getattr(enrollment, 'is_active', False) and not force:
                results.append({
                    **base,
                    'status': 'already_enrolled',
                    'enrollment_status': 'enrolled',
                    'is_enrolled': True,
                    'verified_after_write': True,
                    'enrollment_id': str(getattr(enrollment, 'id', '') or ''),
                    'enrollment': {
                        'status': 'enrolled',
                        'is_enrolled': True,
                        'mode': getattr(enrollment, 'mode', clean_mode),
                        'id': str(getattr(enrollment, 'id', '') or ''),
                    },
                })
                continue
            if enrollment:
                try:
                    enrollment.is_active = True
                    if clean_mode and getattr(enrollment, 'mode', None) != clean_mode:
                        enrollment.mode = clean_mode
                    enrollment.save()
                    status_value = 'reactivated'
                except Exception:
                    # Fall back to model helper below.
                    status_value = ''
            else:
                status_value = ''
            if not enrollment or not status_value:
                enroll_method = getattr(CourseEnrollment, 'enroll', None)
                if not enroll_method:
                    raise RuntimeError('CourseEnrollment.enroll không khả dụng')
                try:
                    enroll_method(user, course_key, mode=clean_mode, check_access=False)
                except TypeError:
                    try:
                        enroll_method(user, course_key, mode=clean_mode)
                    except TypeError:
                        enroll_method(user, course_key)
                status_value = 'created'

            # Hard verification: never report success unless the enrollment row
            # really exists and is active after the write. Earlier builds could
            # return success when CourseEnrollment.enroll() did not create a row
            # in this Open edX release, which made AI Server mark enrollment as
            # successful even though LMS had no enrollment.
            enrollment = CourseEnrollment.objects.filter(user=user, course_id=course_key).first()
            if not enrollment:
                results.append({
                    **base,
                    'status': 'enrollment_not_created',
                    'enrollment_status': 'failed',
                    'is_enrolled': False,
                    'verified_after_write': False,
                    'message': 'CourseEnrollment không được tạo sau khi gọi Open edX enroll API',
                })
                continue
            mode_value = getattr(enrollment, 'mode', clean_mode) or clean_mode
            active = bool(getattr(enrollment, 'is_active', False))
            if not active:
                results.append({
                    **base,
                    'status': 'enrollment_inactive_after_write',
                    'enrollment_status': 'inactive',
                    'is_enrolled': False,
                    'verified_after_write': False,
                    'enrollment_id': str(getattr(enrollment, 'id', '') or ''),
                    'enrollment_mode': mode_value,
                    'enrollment': {'status': 'inactive', 'is_enrolled': False, 'mode': mode_value, 'id': str(getattr(enrollment, 'id', '') or '')},
                    'message': 'Enrollment được tạo nhưng đang inactive trong Open edX',
                })
                continue
            results.append({
                **base,
                'status': status_value,
                'enrollment_status': 'enrolled',
                'is_enrolled': True,
                'verified_after_write': True,
                'enrollment_id': str(getattr(enrollment, 'id', '') or ''),
                'enrollment_mode': mode_value,
                'enrollment': {'status': 'enrolled', 'is_enrolled': True, 'mode': mode_value, 'id': str(getattr(enrollment, 'id', '') or '')},
            })
        except Exception as exc:
            results.append({
                **base,
                'status': 'failed',
                'enrollment_status': 'failed',
                'is_enrolled': False,
                'verified_after_write': False,
                'message': 'Không enroll được sinh viên vào Course CMS' + (f': {exc}' if _connector_debug_errors_enabled() else ''),
            })
    return results


def _student_insight_remove_access_results(course_id: str, requested: list[dict[str, Any]]) -> list[dict[str, Any]]:
    course_key = _course_key_from_string(course_id)
    if course_key is None:
        return [{'username': item.get('username') or '', 'person_type': item.get('person_type') or 'student', 'status': 'failed', 'verified_after_write': False, 'message': 'Course ID không hợp lệ'} for item in requested]
    found_by_key = _student_insight_user_map(requested)
    CourseEnrollment, _enroll_source, enroll_error = _course_enrollment_model()
    CourseLimitedStaffRole, _limited_source, limited_error = _course_limited_staff_role_class()
    CourseStaffRole, _staff_source, staff_error = _course_staff_role_class()
    results: list[dict[str, Any]] = []
    for item in requested:
        username = str(item.get('username') or '').strip()
        user = found_by_key.get(_normalize_username_input(username)) if username else None
        if user is None and item.get('openedx_user_id'):
            user = found_by_key.get(f"id:{item['openedx_user_id']}")
        person_type = str(item.get('person_type') or item.get('role') or 'student').strip().lower()
        is_teacher = person_type in {'teacher', 'staff', 'instructor'}
        base = {'student_code': item.get('student_code') or None, 'username': username or None, 'person_type': 'teacher' if is_teacher else 'student', 'openedx_user_id': str(getattr(user, 'id', '') or '') if user is not None else None}
        if user is None:
            results.append({**base, 'status': 'missing_user', 'verified_after_write': True, 'message': 'User không tồn tại; không còn access để dọn.'})
            continue
        if is_teacher:
            if CourseLimitedStaffRole is None or CourseStaffRole is None:
                results.append({**base, 'status': 'course_role_import_failed', 'verified_after_write': False, 'message': 'Không import được Course role để dọn quyền.', 'diagnostics': {'limited_role_import_error': limited_error, 'staff_role_import_error': staff_error}})
                continue
            try:
                limited_role = CourseLimitedStaffRole(course_key)
                full_role = CourseStaffRole(course_key)
                had_limited = _course_role_has_exact_user(limited_role, user)
                had_full = _course_role_has_exact_user(full_role, user)
                if had_limited:
                    limited_role.remove_users(user)
                if had_full:
                    full_role.remove_users(user)
                limited_remaining = _course_role_has_exact_user(limited_role, user)
                full_remaining = _course_role_has_exact_user(full_role, user)
                results.append({**base, 'status': 'course_roles_removed' if (had_limited or had_full) and not (limited_remaining or full_remaining) else ('already_no_course_role' if not (had_limited or had_full) else 'course_roles_remove_not_verified'), 'verified_after_write': not (limited_remaining or full_remaining), 'removed_limited_staff': had_limited, 'removed_course_staff': had_full})
            except Exception as exc:
                results.append({**base, 'status': 'course_roles_remove_failed', 'verified_after_write': False, 'message': 'Không dọn được quyền Course' + (f': {exc}' if _connector_debug_errors_enabled() else '')})
            continue
        if CourseEnrollment is None:
            results.append({**base, 'status': 'course_enrollment_import_failed', 'verified_after_write': False, 'message': 'Không import được CourseEnrollment để dọn enrollment.', 'diagnostics': {'course_enrollment_import_error': enroll_error}})
            continue
        try:
            enrollment = CourseEnrollment.objects.filter(user=user, course_id=course_key).first()
            if not enrollment or not bool(getattr(enrollment, 'is_active', False)):
                results.append({**base, 'status': 'already_not_enrolled', 'verified_after_write': True})
                continue
            unenroll = getattr(CourseEnrollment, 'unenroll', None)
            if callable(unenroll):
                try:
                    unenroll(user, course_key)
                except TypeError:
                    unenroll(user=user, course_id=course_key)
            else:
                enrollment.is_active = False
                enrollment.save(update_fields=['is_active'])
            enrollment = CourseEnrollment.objects.filter(user=user, course_id=course_key).first()
            active = bool(enrollment and getattr(enrollment, 'is_active', False))
            results.append({**base, 'status': 'unenroll_not_verified' if active else 'unenrolled', 'verified_after_write': not active})
        except Exception as exc:
            results.append({**base, 'status': 'unenroll_failed', 'verified_after_write': False, 'message': 'Không unenroll được Course cũ' + (f': {exc}' if _connector_debug_errors_enabled() else '')})
    return results


@csrf_exempt
def student_insight_course_enrollment_remove(request):
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    if not course_id:
        return _json_response({'ok': False, 'message': 'Thiếu course_id'}, status=400)
    requested = _student_insight_requested_students(data)
    raw_teachers = data.get('teachers') or []
    if isinstance(raw_teachers, list):
        for teacher in raw_teachers:
            if isinstance(teacher, str):
                teacher = {'username': teacher, 'person_type': 'teacher', 'role': 'teacher'}
            elif isinstance(teacher, dict):
                teacher = {**teacher, 'person_type': 'teacher', 'role': teacher.get('role') or 'teacher'}
            else:
                continue
            requested.extend(_student_insight_requested_students({'students': [teacher]}))
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    results = _student_insight_remove_access_results(course_id, requested)
    counts: dict[str, int] = {}
    for item in results:
        value = str(item.get('status') or 'unknown')
        counts[value] = counts.get(value, 0) + 1
    ok = all(item.get('verified_after_write') is True for item in results)
    return _json_response({'ok': ok, 'course_id': course_id, 'total': len(results), 'counts': counts, 'results': results}, status=200 if ok else 409)


@csrf_exempt
def student_insight_course_enrollment_enroll(request):
    """Enroll resolved CMS/Open edX users into a course.

    URL contract:
      POST /api/ai-connector/v1/course-enrollment/enroll
      {course_id, mode:'audit', force:false, students:[{username, openedx_user_id?}]}
    """
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    if not course_id:
        return _json_response({'ok': False, 'message': 'Thiếu course_id'}, status=400)
    requested = _student_insight_requested_students(data)
    raw_teachers = data.get('teachers') or []
    if isinstance(raw_teachers, list):
        for teacher in raw_teachers:
            if isinstance(teacher, str):
                teacher = {'username': teacher, 'person_type': 'teacher', 'role': 'teacher'}
            elif isinstance(teacher, dict):
                teacher = {**teacher, 'person_type': 'teacher', 'role': teacher.get('role') or 'teacher'}
            else:
                continue
            extra = _student_insight_requested_students({'students': [teacher]})
            requested.extend(extra)
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    if not requested:
        return _json_response({'ok': True, 'course_id': course_id, 'results': [], 'total': 0, 'counts': {}})
    mode = str(data.get('mode') or _setting_or_env('AI_CONNECTOR_DEFAULT_ENROLLMENT_MODE', _setting_or_env('AI_STUDENT_INSIGHT_DEFAULT_ENROLLMENT_MODE', 'audit')) or 'audit')
    force = bool(data.get('force') is True)
    create_missing = bool(data.get('create_missing') is True or data.get('create_missing_users') is True)
    results = _student_insight_enroll_results(course_id, requested, mode=mode, force=force, create_missing=create_missing)
    counts: dict[str, int] = {}
    for item in results:
        status = str(item.get('status') or item.get('enrollment_status') or 'unknown')
        counts[status] = counts.get(status, 0) + 1
    return _json_response({'ok': True, 'course_id': course_id, 'total': len(results), 'counts': counts, 'results': results})


@csrf_exempt
def student_insight_course_enrollment_batch(request):
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    requested = _student_insight_requested_students(data)
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    try:
        results = _student_learning_results(course_id, requested) if course_id and requested else []
    except ConnectorReplicaError as exc:
        return _replica_error_response(exc)
    return _json_response({'ok': True, 'course_id': course_id, 'results': [{'username': item.get('username'), 'student_code': item.get('student_code'), 'enrollment': item.get('enrollment'), 'enrollment_status': item.get('enrollment_status'), 'enrollment_mode': item.get('enrollment_mode')} for item in results], 'total': len(results)})


@csrf_exempt
def student_insight_course_progress_batch(request):
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    requested = _student_insight_requested_students(data)
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    try:
        results = _student_learning_results(course_id, requested) if course_id and requested else []
    except ConnectorReplicaError as exc:
        return _replica_error_response(exc)
    return _json_response({'ok': True, 'course_id': course_id, 'results': [{'username': item.get('username'), 'student_code': item.get('student_code'), 'progress': item.get('progress'), 'progress_percent': item.get('progress_percent'), 'progress_source': item.get('progress_source'), 'completed_blocks': item.get('completed_blocks'), 'total_blocks': item.get('total_blocks')} for item in results], 'total': len(results)})


@csrf_exempt
def student_insight_quiz_grades_batch(request):
    if request.method != 'POST':
        return _json_response({'ok': False, 'message': 'Method not allowed'}, status=405)
    auth_error = _require_student_insight_hmac(request)
    if auth_error:
        return auth_error
    data, error = _read_json_body(request)
    if error:
        return error
    data = data or {}
    course_id = str(data.get('course_id') or '').strip()
    requested = _student_insight_requested_students(data)
    batch_error = _batch_too_large_response(len(requested))
    if batch_error:
        return batch_error
    try:
        results = _student_learning_results(course_id, requested) if course_id and requested else []
    except ConnectorReplicaError as exc:
        return _replica_error_response(exc)
    return _json_response({'ok': True, 'course_id': course_id, 'results': [{'username': item.get('username'), 'student_code': item.get('student_code'), 'grade': item.get('grade'), 'grade_percent': item.get('grade_percent'), 'passed': item.get('passed')} for item in results], 'total': len(results)})
