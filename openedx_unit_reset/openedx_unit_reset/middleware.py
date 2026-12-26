import json
import logging
from urllib.parse import unquote

from django.http import JsonResponse

from .services import is_late_submit_blocked

log = logging.getLogger(__name__)


class UnitQuizSessionSubmitGuardMiddleware:
    """Block late problem submissions for custom timed practice quizzes.

    Frontend locking is not enough because students can manually call submit
    endpoints. This middleware best-effort blocks Open edX problem_check-style
    requests after the learner's quiz session is expired/locked.
    """

    SUBMIT_PATH_MARKERS = (
        'problem_check',
        'save_problem_success',
        'xmodule_handler/problem_check',
        '/handler/xmodule_handler/problem_check',
    )

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if self._looks_like_problem_submit(request):
            try:
                course_id, problem_usage_key = self._extract_course_and_problem(request)
                blocked, session = is_late_submit_blocked(request.user, course_id, problem_usage_key)
                if blocked:
                    return JsonResponse(
                        {
                            'success': False,
                            'error': 'QUIZ_TIME_EXPIRED',
                            'code': 'QUIZ_TIME_EXPIRED',
                            'message': 'Đã hết giờ. Lượt làm này đã bị khóa, không thể nộp thêm đáp án.',
                            'course_id': course_id,
                            'unit_usage_key': getattr(session, 'unit_usage_key', None),
                            'reset_available_at': session.reset_available_at.isoformat() if getattr(session, 'reset_available_at', None) else None,
                        },
                        status=403,
                    )
            except Exception:
                log.exception('Timed quiz submit guard failed; allowing request to avoid breaking Open edX submit flow')

        response = self.get_response(request)
        try:
            return self._inject_timer_runtime_for_lms_iframe(request, response)
        except Exception:
            log.exception('Could not inject timed quiz runtime script; returning original response')
            return response

    def _inject_timer_runtime_for_lms_iframe(self, request, response):
        """Inject runtime.js only into complete authenticated LMS HTML documents.

        The Learning MFE can only post a timeout message to the LMS iframe.
        It cannot safely drive native Open edX controls from the top window
        because the iframe is cross-origin. Therefore the LMS HTML document
        must also load runtime.js so it can receive AI_QUIZ_TIMEOUT_API_SUBMIT
        and submit selected answers through Open edX problem_check APIs from
        inside the iframe.

        Only successful GET responses containing a complete HTML document are
        mutated. In particular, enrollment POST responses, redirects, API-like
        HTML fragments, and error pages must pass through untouched; otherwise
        the injected script can be mistaken for a redirect/error payload by the
        caller and corrupt navigation after enrollment.
        """
        # Never mutate enrollment/submit/API responses. Runtime injection is only
        # valid for browser document loads.
        if getattr(request, 'method', '').upper() != 'GET':
            return response

        # Do not alter redirects, errors, or other non-success responses.
        if getattr(response, 'status_code', None) != 200:
            return response

        path = (getattr(request, 'path', '') or '').lower()
        if '/api/unit-reset/v1/quiz-session/runtime.js' in path:
            return response

        content_type = (response.get('Content-Type', '') or '').lower()
        if 'text/html' not in content_type:
            return response
        if getattr(response, 'streaming', False):
            return response

        user = getattr(request, 'user', None)
        if not getattr(user, 'is_authenticated', False):
            return response

        try:
            html = response.content.decode(response.charset or 'utf-8')
        except Exception:
            return response

        marker = 'openedx-unit-reset-quiz-runtime-js'
        if marker in html:
            return response

        # Only inject into a complete HTML document. Never append the script to
        # an HTML fragment because callers may treat that fragment as a redirect
        # URL or status message (for example the native Open edX enroll flow).
        lower = html.lower()
        idx = lower.rfind('</body>')
        if idx < 0:
            return response

        script = '<script id="openedx-unit-reset-quiz-runtime-js" src="/api/unit-reset/v1/quiz-session/runtime.js" defer></script>'
        html = html[:idx] + script + html[idx:]

        response.content = html.encode(response.charset or 'utf-8')
        if response.has_header('Content-Length'):
            response['Content-Length'] = str(len(response.content))
        return response

    def _looks_like_problem_submit(self, request):
        if request.method not in ('POST', 'PUT', 'PATCH'):
            return False
        path = (getattr(request, 'path', '') or '').lower()
        return any(marker in path for marker in self.SUBMIT_PATH_MARKERS)

    def _extract_course_and_problem(self, request):
        data = {}
        for source in (getattr(request, 'POST', None), getattr(request, 'GET', None)):
            try:
                for key in ('course_id', 'course_key', 'problem_id', 'usage_id', 'module_id', 'id'):
                    value = source.get(key) if source is not None else None
                    if value and key not in data:
                        data[key] = value
            except Exception:
                pass
        try:
            if request.body:
                body_text = request.body.decode('utf-8')
                if body_text.strip().startswith('{'):
                    body = json.loads(body_text)
                    if isinstance(body, dict):
                        data.update({k: v for k, v in body.items() if isinstance(v, str)})
        except Exception:
            pass

        path = unquote(getattr(request, 'path', '') or '')
        problem_usage_key = data.get('problem_id') or data.get('usage_id') or data.get('module_id') or data.get('id')
        if not problem_usage_key and 'block-v1:' in path:
            idx = path.find('block-v1:')
            problem_usage_key = path[idx:].split('/')[0]
        course_id = data.get('course_id') or data.get('course_key')
        if not course_id and problem_usage_key and 'block-v1:' in problem_usage_key:
            # block-v1:ORG+COURSE+RUN+type@problem+block@...
            try:
                parts = problem_usage_key.split('+')
                if len(parts) >= 3:
                    course_id = '+'.join(parts[:3]).replace('block-v1:', 'course-v1:')
            except Exception:
                course_id = None
        return course_id, problem_usage_key
