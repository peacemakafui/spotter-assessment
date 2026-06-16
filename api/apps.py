from django.apps import AppConfig


class ApiConfig(AppConfig):
    default_auto_field = 'django.db.models.BigAutoField'
    name = 'api'

    def ready(self):
        """Load fuel station index into memory at startup (once)."""
        from django.conf import settings
        from .station_index import station_index
        station_index.load(settings.FUEL_PRICES_CSV)
