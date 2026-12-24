"""The middleware of the site."""

import codecs
import typing as t

from django.http import HttpResponseBadRequest

if t.TYPE_CHECKING:
    from collections.abc import Callable

    from django.http import HttpRequest
    from django.http import HttpResponseBase

# The names that codecs.lookup gives. No text in one of these charsets decodes to a lone surrogate.
REQUEST_CHARSETS: t.Final = frozenset({"utf-8", "ascii", "iso8859-1", "cp1252"})


def refuse_unusual_charsets(get_response: Callable[[HttpRequest], HttpResponseBase]) -> t.Any:
    """Answer 400 to a request whose Content-Type names a charset that is not in REQUEST_CHARSETS.

    Django decodes the fields and the query string with each codec of Python that the client names.
    "raw_unicode_escape" and "utf-7" can give a lone surrogate, which the database and the templates
    cannot encode, and "hex" is not a codec for text. Each of them is a server error, with a mail to
    the administrators.
    """

    def middleware(request: HttpRequest) -> HttpResponseBase:
        # Django sets the encoding only from a charset that Python knows
        if request.encoding is not None and codecs.lookup(request.encoding).name not in REQUEST_CHARSETS:
            return HttpResponseBadRequest("The request must use the UTF-8 charset.")

        return get_response(request)

    return middleware
