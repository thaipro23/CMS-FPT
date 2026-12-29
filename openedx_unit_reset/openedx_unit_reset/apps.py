from django.apps import AppConfig


class UnitResetConfig(AppConfig):
    """
    Open edX plugin app config.

    This keeps the string-based plugin_app format used by many Tutor/Open edX
    Ulmo installations. The important bit is that every settings module below
    exposes plugin_settings(settings).
    """

    name = "openedx_unit_reset"
    verbose_name = "Open edX Unit Reset"

    def ready(self):
        from django.conf import settings

        if self.apps.is_installed('cms.djangoapps.contentstore'):
            from openedx_events.content_authoring.signals import COURSE_RERUN_COMPLETED
            from .rerun import on_course_rerun

            COURSE_RERUN_COMPLETED.connect(
                on_course_rerun, dispatch_uid='openedx_unit_reset.copy_rerun_timers',
            )

        if not getattr(settings, 'UNIT_RESET_QUIZ_ANALYTICS_ENABLED', True):
            return
        try:
            from .analytics import install_capa_tracking
            install_capa_tracking()
        except ModuleNotFoundError as exc:
            if exc.name not in ('xmodule', 'xmodule.capa_block'):
                import logging
                logging.getLogger(__name__).warning('Quiz analytics dependency unavailable', exc_info=True)
        except Exception:
            import logging
            logging.getLogger(__name__).warning('Quiz analytics hook is unavailable', exc_info=True)

    plugin_app = {
        "url_config": {
            "lms.djangoapp": {
                "namespace": "openedx_unit_reset",
                "regex": "^api/unit-reset/",
                "relative_path": "urls",
            },
        },
        "settings_config": {
            "lms.djangoapp": {
                "common": {"relative_path": "settings.common"},
                "production": {"relative_path": "settings.production"},
                "devstack": {"relative_path": "settings.devstack"},
            },
            "cms.djangoapp": {
                "common": {"relative_path": "settings.common"},
                "production": {"relative_path": "settings.production"},
                "devstack": {"relative_path": "settings.devstack"},
            },
        },
    }
