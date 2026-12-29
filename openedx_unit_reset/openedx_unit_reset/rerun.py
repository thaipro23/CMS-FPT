"""Carry custom timers across Studio course reruns without copying learner state."""
import logging

from celery import shared_task
from opaque_keys import InvalidKeyError
from opaque_keys.edx.keys import CourseKey, UsageKey
from opaque_keys.edx.locator import BlockUsageLocator

from .models import UnitQuizTimerConfig

log = logging.getLogger(__name__)


def _destination_unit(key, source, destination):
    # Ulmo's split store clones the structure with the same block IDs.
    try:
        unit = UsageKey.from_string(key)
        if not isinstance(unit, BlockUsageLocator) or unit.block_type != 'vertical':
            return None
        if unit.course_key.for_branch(None).version_agnostic() != source:
            return None
        return unit.map_into_course(destination)
    except InvalidKeyError:
        return None


def copy_timers(source, destination, store):
    """Insert missing timers only. The unique course/unit constraint arbitrates races."""
    if source == destination:
        return 0
    configs = UnitQuizTimerConfig.objects
    timers = configs.filter(course_id=str(source), enabled=True, native_timed_exam=False).order_by('pk')
    if not timers:
        return 0

    existing = set(configs.filter(course_id=str(destination)).values_list('unit_usage_key', flat=True))
    pending = []
    skipped = 0
    with store.bulk_operations(destination):
        for timer in timers:
            unit = _destination_unit(timer.unit_usage_key, source, destination)
            if unit is None or not store.has_item(unit):
                skipped += 1
                continue
            if str(unit) in existing:
                continue
            # Use the actual parent, including for units moved in Studio since creation.
            parent = store.get_parent_location(unit)
            if parent is None or parent.block_type != 'sequential':
                skipped += 1
                continue
            metadata = timer.metadata_json if isinstance(timer.metadata_json, dict) else {}
            pending.append(UnitQuizTimerConfig(
                course_id=str(destination), unit_usage_key=str(unit),
                sequence_usage_key=str(parent.map_into_course(destination)),
                title=timer.title, duration_seconds=timer.duration_seconds,
                cooldown_seconds=timer.cooldown_seconds,
                auto_submit_on_timeout=timer.auto_submit_on_timeout,
                lock_after_timeout=timer.lock_after_timeout,
                metadata_json={key: metadata[key] for key in ('assessment_type', 'retake_cooldown_base')
                               if key in metadata},
                created_by='studio_rerun', updated_by='studio_rerun',
            ))
            existing.add(str(unit))

    # bulk_create is atomic, including when split into batches. Retry on conflicts
    # with a fresh destination read instead of ignoring unrelated MySQL errors.
    configs.bulk_create(pending, batch_size=100)
    log.info('Quiz timers rerun source=%s destination=%s created=%d skipped_invalid=%d',
             source, destination, len(pending), skipped)
    return len(pending)


def copy_for_rerun(destination):
    """The event contains only the target. Resolve its successful Studio operation."""
    from common.djangoapps.course_action_state.models import CourseRerunState
    from xmodule.modulestore.django import modulestore

    runs = CourseRerunState.objects
    run = runs.filter(course_key=destination, action=runs.ACTION, state=runs.State.SUCCEEDED).first()
    if run is None:
        log.warning('No successful Studio rerun for %s. Skipping quiz timers.', destination)
        return 0
    return copy_timers(run.source_course_key, destination, modulestore())


@shared_task(bind=True, max_retries=2, default_retry_delay=30)
def retry_timer_copy(self, course_id):
    """Retry just the idempotent copy, never the course clone."""
    try:
        return copy_for_rerun(CourseKey.from_string(course_id))
    except Exception as exc:
        log.exception('Quiz timer retry failed for %s', course_id)
        raise self.retry(exc=exc)


def on_course_rerun(sender, course, **kwargs):
    """Run synchronously in the CMS worker. Never trigger Studio's course cleanup."""
    destination = course.course_key
    try:
        copy_for_rerun(destination)
    except Exception:
        log.exception('Quiz timer copy failed for %s. Scheduling retry.', destination)
        try:
            retry_timer_copy.apply_async(args=(str(destination),), countdown=30)
        except Exception:
            log.exception('Could not enqueue quiz timer recovery for %s', destination)
