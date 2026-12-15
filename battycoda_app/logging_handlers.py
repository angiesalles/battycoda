"""Include the current request's user in Django admin error emails."""

from contextvars import ContextVar

from django.db import DatabaseError
from django.utils.log import AdminEmailHandler

_alert_user = ContextVar("alert_user", default="unknown")


def _request_user(request):
    if request is None:
        return "no-request"
    try:
        user = getattr(request, "user", None)
        if not hasattr(user, "is_authenticated"):
            return "unknown"
        return user.username if user.is_authenticated else "anonymous"
    except DatabaseError:
        # Resolving Django's lazy user may itself fail during an outage.
        return "unknown"


class UserContextAdminEmailHandler(AdminEmailHandler):
    """Keep the username local to this alert, including nested logging calls."""

    def emit(self, record):
        # Django calls format_subject before send_mail and passes only a string.
        token = _alert_user.set(_request_user(getattr(record, "request", None)))
        try:
            super().emit(record)
        finally:
            _alert_user.reset(token)

    def format_subject(self, subject):
        level, separator, detail = subject.partition(": ")
        level = level.removesuffix(" (EXTERNAL IP)").removesuffix(" (internal IP)")
        return super().format_subject(f"{level} (user: {_alert_user.get()}){separator}{detail}")
