from django.apps import AppConfig


def _configure_sqlite(sender, connection, **kwargs):
    if connection.vendor != "sqlite":
        return
    with connection.cursor() as cursor:
        cursor.execute("PRAGMA journal_mode=WAL;")
        cursor.execute("PRAGMA synchronous=NORMAL;")
        cursor.execute("PRAGMA busy_timeout=20000;")


class MonitorConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "monitor"
    verbose_name = "Traffic Monitor IoT"

    def ready(self):
        from django.db.backends.signals import connection_created

        connection_created.connect(_configure_sqlite, dispatch_uid="monitor_sqlite_wal")
