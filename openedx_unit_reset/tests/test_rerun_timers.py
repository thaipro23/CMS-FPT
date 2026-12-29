"""Studio boundaries are simulated. ORM writes and opaque keys are real."""
from contextlib import nullcontext
from types import ModuleType, SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

import django
from django.conf import settings

if not settings.configured:
    settings.configure(
        SECRET_KEY='rerun-tests', USE_TZ=True,
        INSTALLED_APPS=['django.contrib.auth', 'django.contrib.contenttypes', 'openedx_unit_reset'],
        DATABASES={'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': ':memory:'}},
    )
django.setup()

from django.apps import apps
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.utils import timezone
from django.db import connection
from django.dispatch import Signal
from django.test import override_settings
from django.test.utils import CaptureQueriesContext
from opaque_keys.edx.keys import CourseKey
from openedx_unit_reset import rerun, services
from openedx_unit_reset.models import UnitQuizTimerConfig, UnitQuizSession

SOURCE = CourseKey.from_string('course-v1:FPS+DOM1111+FA26')
DEST = CourseKey.from_string('course-v1:FPS+DOM1111+2027')


class Studio:
    def __init__(self):
        self.units = {}

    def add(self, block):
        unit = DEST.make_usage_key('vertical', block)
        self.units[unit] = DEST.make_usage_key('sequential', 'parent-' + block).for_branch('draft')
        return unit

    def bulk_operations(self, course):
        assert course == DEST
        return nullcontext()

    def has_item(self, unit):
        return unit in self.units

    def get_parent_location(self, unit):
        return self.units[unit]


class RerunTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        name = str(connection.settings_dict['NAME'])
        if name != ':memory:' and not name.startswith('reset_test_'):
            raise unittest.SkipTest('Disposable reset_test_* database required')
        call_command('migrate', verbosity=0)

    def setUp(self):
        UnitQuizSession.objects.all().delete()
        UnitQuizTimerConfig.objects.all().delete()
        self.store = Studio()

    def add(self, block, kind='quiz', **fields):
        self.store.add(block)
        return UnitQuizTimerConfig.objects.create(
            course_id=str(SOURCE), unit_usage_key=str(SOURCE.make_usage_key('vertical', block)),
            sequence_usage_key=str(SOURCE.make_usage_key('sequential', 'outdated')),
            title='Bài kiểm tra', metadata_json={
                'assessment_type': kind, 'retake_cooldown_base': 'started_at',
                'course_quiz_instance_id': 'private', 'metadata': {'answers': [1]}},
            **fields)

    def copy(self):
        return rerun.copy_timers(SOURCE, DEST, self.store)

    def test_quiz_final_and_replay_preserve_destination(self):
        quiz = self.add('quiz', duration_seconds=751, cooldown_seconds=0,
                        auto_submit_on_timeout=False, lock_after_timeout=False)
        self.add('final', 'final_test', duration_seconds=3600, cooldown_seconds=1800)
        learner, _ = get_user_model().objects.get_or_create(username='rerun-test')
        session = UnitQuizSession.objects.create(
            config=quiz, user=learner, course_id=str(SOURCE), unit_usage_key=quiz.unit_usage_key,
            expires_at=timezone.now(), timeout_payload={'answers': ['A']})
        before = UnitQuizSession.objects.values().get(pk=session.pk)
        self.assertEqual(self.copy(), 2)
        rows = UnitQuizTimerConfig.objects.filter(course_id=str(DEST))
        for block, kind, expected in [('quiz', 'quiz', (751, 0, False, False)),
                                      ('final', 'final_test', (3600, 1800, True, True))]:
            row = rows.get(unit_usage_key=str(DEST.make_usage_key('vertical', block)))
            self.assertEqual(row.sequence_usage_key, str(DEST.make_usage_key('sequential', 'parent-' + block)))
            self.assertEqual((row.duration_seconds, row.cooldown_seconds,
                              row.auto_submit_on_timeout, row.lock_after_timeout), expected)
            self.assertEqual(row.metadata_json, {'assessment_type': kind, 'retake_cooldown_base': 'started_at'})
        rows.update(duration_seconds=999, enabled=False)
        self.assertEqual(self.copy(), 0)
        self.assertEqual(rows.filter(duration_seconds=999, enabled=False).count(), 2)
        quiz.refresh_from_db()
        self.assertEqual(quiz.duration_seconds, 751)
        self.assertEqual(UnitQuizSession.objects.values().get(), before)

    def test_deleted_or_invalid_units_do_not_block_valid_quiz(self):
        self.add('valid')
        self.add('deleted')
        del self.store.units[DEST.make_usage_key('vertical', 'deleted')]
        self.add('orphan')
        self.store.units[DEST.make_usage_key('vertical', 'orphan')] = None
        self.add('disabled', enabled=False)
        self.add('native', native_timed_exam=True)
        self.store.add('foreign')
        other = DEST.make_usage_key('vertical', 'foreign')
        for key in ('invalid', str(other), str(SOURCE.make_usage_key('sequential', 'valid')),
                    'block-v1:version@aaaaaaaaaaaaaaaaaaaaaaaa+type@vertical+block@quiz'):
            UnitQuizTimerConfig.objects.create(course_id=str(SOURCE), unit_usage_key=key)
        self.assertEqual(self.copy(), 1)
        row = UnitQuizTimerConfig.objects.get(course_id=str(DEST))
        self.assertEqual(row.unit_usage_key, str(DEST.make_usage_key('vertical', 'valid')))

    def test_legacy_cooldown_and_batched_insert(self):
        for i in range(15):
            self.add('item' + str(i))
        UnitQuizTimerConfig.objects.update(metadata_json={})
        with CaptureQueriesContext(connection) as queries:
            self.assertEqual(self.copy(), 15)
        self.assertEqual(sum('INSERT INTO' in q['sql'] for q in queries), 1)
        row = UnitQuizTimerConfig.objects.filter(course_id=str(DEST)).first()
        self.assertIsNone(services._initial_retake_deadline(row, row.created_at))

    @override_settings(UNIT_RESET_QUIZ_ANALYTICS_ENABLED=False)
    def test_studio_event_connected_once_even_without_analytics(self):
        signal = Signal()
        events = ModuleType('openedx_events.content_authoring.signals')
        events.COURSE_RERUN_COMPLETED = signal
        config = apps.get_app_config('openedx_unit_reset')
        with patch.dict(sys.modules, {events.__name__: events}), patch.object(config.apps, 'is_installed', return_value=True):
            config.ready()
            config.ready()
        with patch.object(rerun, 'copy_for_rerun') as copy:
            signal.send(sender=None, course=SimpleNamespace(course_key=DEST), metadata={})
            copy.assert_called_once_with(DEST)

    def test_only_successful_rerun_uses_source_from_studio(self):
        state = ModuleType('common.djangoapps.course_action_state.models')
        store = ModuleType('xmodule.modulestore.django')
        store.modulestore = lambda: self.store
        manager = Mock()
        manager.State.SUCCEEDED = 'succeeded'
        manager.ACTION = 'rerun'
        state.CourseRerunState = SimpleNamespace(objects=manager)
        first = manager.filter.return_value.first
        self.add('quiz')
        with patch.dict(sys.modules, {state.__name__: state, store.__name__: store}):
            first.return_value = None
            rerun.copy_for_rerun(DEST)
            manager.filter.assert_called_once_with(course_key=DEST, action='rerun', state='succeeded')
            self.assertFalse(UnitQuizTimerConfig.objects.filter(course_id=str(DEST)).exists())
            first.return_value = SimpleNamespace(source_course_key=SOURCE)
            rerun.copy_for_rerun(DEST)
        self.assertTrue(UnitQuizTimerConfig.objects.filter(course_id=str(DEST)).exists())

    def test_transient_error_retries_copy_only(self):
        with patch.object(rerun, 'copy_for_rerun', side_effect=RuntimeError), \
                patch.object(rerun.retry_timer_copy, 'apply_async') as enqueue, self.assertLogs(rerun.log, 'ERROR'):
            rerun.on_course_rerun(sender=None, course=SimpleNamespace(course_key=DEST))
            enqueue.assert_called_once_with(args=(str(DEST),), countdown=30)
        with patch.object(rerun, 'copy_for_rerun') as copy:
            rerun.retry_timer_copy.run(str(DEST))
            copy.assert_called_once_with(DEST)

    def test_database_conflict_is_atomic_and_replay_fills_only_missing(self):
        self.add('first')
        self.add('second')

        # Simulate another worker creating a custom timer after the initial read.
        def concurrent_write(unit):
            if unit.block_id == 'second':
                UnitQuizTimerConfig.objects.create(
                    course_id=str(DEST), unit_usage_key=str(unit), duration_seconds=1234)
            return True

        from django.db import IntegrityError
        with patch.object(self.store, 'has_item', side_effect=concurrent_write), self.assertRaises(IntegrityError):
            self.copy()
        rows = UnitQuizTimerConfig.objects.filter(course_id=str(DEST))
        self.assertEqual(rows.count(), 1)
        self.assertEqual(self.copy(), 1)
        self.assertEqual(rows.count(), 2)
        self.assertEqual(rows.get(unit_usage_key=str(DEST.make_usage_key('vertical', 'second'))).duration_seconds, 1234)

    def test_no_custom_config_does_not_create_defaults_or_open_store(self):
        self.store.add('untimed')
        with patch.object(self.store, 'bulk_operations') as bulk:
            self.assertEqual(self.copy(), 0)
            bulk.assert_not_called()
        self.assertFalse(UnitQuizTimerConfig.objects.exists())

    def test_independent_units_including_untimed_and_existing_destination(self):
        self.add('quiz1', duration_seconds=900, cooldown_seconds=120)
        self.add('quiz2', duration_seconds=1200, cooldown_seconds=60)
        self.add('final', 'final_test', duration_seconds=3600, cooldown_seconds=0)
        self.store.add('untimed')
        key = str(DEST.make_usage_key('vertical', 'quiz2'))
        custom = UnitQuizTimerConfig.objects.create(
            course_id=str(DEST), unit_usage_key=key, duration_seconds=1500, cooldown_seconds=0,
            auto_submit_on_timeout=False, lock_after_timeout=False, metadata_json={'custom': True})
        before = UnitQuizTimerConfig.objects.values().get(pk=custom.pk)
        self.assertEqual(self.copy(), 2)
        rows = UnitQuizTimerConfig.objects.filter(course_id=str(DEST))
        self.assertEqual(rows.values().get(pk=custom.pk), before)
        self.assertEqual(dict(rows.values_list('unit_usage_key', 'duration_seconds')), {
            str(DEST.make_usage_key('vertical', 'quiz1')): 900,
            key: 1500,
            str(DEST.make_usage_key('vertical', 'final')): 3600,
        })
