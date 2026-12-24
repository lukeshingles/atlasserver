"""The error reports that Django sends to the administrators.

settings.py names these classes. The logging configuration loads this module before the apps, so
it must import no model.
"""

import logging
import time
import typing as t
from typing import override

from django.utils.log import AdminEmailHandler
from django.views.debug import SafeExceptionReporterFilter

if t.TYPE_CHECKING:
    from django.http import HttpRequest

# The maximum number of error mails of all the processes together in one window. An anonymous client
# can repeat a request that ends in a server error, and the error mails use the same mail account
# as the result mails and the verification mails. The log file keeps each record.
ERROR_MAIL_WINDOW_SECONDS: t.Final = 3600
ERROR_MAIL_LIMIT: t.Final = 10

HELD_BACK_NOTE: t.Final = (
    f"This is error mail {ERROR_MAIL_LIMIT} in one window of {ERROR_MAIL_WINDOW_SECONDS // 60} minutes. "
    "The server sends no more error mails until the window ends. The log file has each error."
)


class PostedSecretsFilter(SafeExceptionReporterFilter):
    """Django's filter, which also hides each posted field with a secret name, e.g. a password.

    sensitive_post_parameters marks the request when the decorated view starts. A database error can
    occur before that, for example when the admin site reads the user.
    """

    @override
    def get_post_parameters(self, request: HttpRequest | None) -> dict[str, t.Any]:
        parameters = super().get_post_parameters(request)
        return {name: self.cleanse_setting(name, value) for name, value in parameters.items()}


def encodable(text: str) -> str:
    """Return the text with an escape sequence for each lone surrogate, which UTF-8 cannot encode."""
    return text.encode("utf-8", errors="backslashreplace").decode("utf-8")


class UnavailableFilter(logging.Filter):
    """Refuse the record of a 503 answer.

    The site answers 503 on purpose, for example for a PDF plot that is not ready. Django logs each
    answer with a status of 500 or more at ERROR.
    """

    @override
    def filter(self, record: logging.LogRecord) -> bool:
        return getattr(record, "status_code", None) != 503


class ErrorMailHandler(AdminEmailHandler):
    """Django's handler for the error mails, but no error goes out of it.

    Each middleware layer reports an error of the handler as a new server error, and each report
    makes one more error mail. One request can then hold a worker for many seconds.

    The handler sends a maximum of ERROR_MAIL_LIMIT mails in one window. The last one says so.
    """

    # the window of this process, for use when the shared cache is not available
    _localwindow: tuple[int, float] = (0, 0.0)

    @override
    def emit(self, record: logging.LogRecord) -> None:
        try:
            super().emit(record)
        except Exception:  # noqa: BLE001 (see the docstring of the class)
            self.handleError(record)

    def count_mail(self) -> int:
        """Count one mail, and return the number of mails in the present window.

        The four web workers share the count. The error that the mail reports can be an error of the
        cache, for example a full disk. This process then counts its own mails.
        """
        try:
            # here and not at the top: this module loads before the apps
            from atlasserver.forcephot.throttles import count_in_window

            return count_in_window("error-mails", ERROR_MAIL_WINDOW_SECONDS)
        except Exception:  # noqa: BLE001 (a report must not depend on the cache)
            count, started = self._localwindow
            now = time.monotonic()
            if count == 0 or now - started >= ERROR_MAIL_WINDOW_SECONDS:
                count, started = 0, now
            self._localwindow = (count + 1, started)
            return count + 1

    @override
    def send_mail(self, subject: t.Any, message: t.Any, *args: t.Any, **kwargs: t.Any) -> None:
        count = self.count_mail()
        if count > ERROR_MAIL_LIMIT:
            return
        if count == ERROR_MAIL_LIMIT:
            message = f"{HELD_BACK_NOTE}\n\n{message}"

        # a request can contain a lone surrogate, and the report shows the values of the request
        if html_message := kwargs.get("html_message"):
            kwargs["html_message"] = encodable(html_message)
        super().send_mail(encodable(str(subject)), encodable(str(message)), *args, **kwargs)
