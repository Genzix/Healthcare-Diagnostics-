from django.apps import AppConfig


class AccountsConfig(AppConfig):
    name = 'accounts'

    def ready(self):
        from django.core.checks import register
        from .google_maps import check_maps_config
        from .sms import check_sms_config
        register(check_sms_config)
        register(check_maps_config)
