import logging

from django.utils.cache import patch_cache_control


class PrivateResponseMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        patch_cache_control(response, private=True, no_store=True, max_age=0)
        return response


class SafeHTTPLogFilter(logging.Filter):
    """Do not put hostile URLs, field values or exception bodies in request logs."""
    def filter(self, record):
        record.msg = "HTTP request rejected or failed (status %s)."
        record.args = (getattr(record, "status_code", "unknown"),)
        record.exc_info = None
        record.exc_text = None
        record.stack_info = None
        return True

