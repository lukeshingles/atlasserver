"""The doors of the site that take a password: the login page, the admin's, and the token endpoint.

Each applies the failed-login budget of throttles, which counts wrong passwords per client address
and refuses the check itself once the address is over budget. A Basic header on any API view is
metered there too, by ThrottledBasicAuthentication. The page that changes the password of a
signed-in account uses the budget of that account (ThrottledPasswordChangeView).
"""

import typing as t
from typing import override

from django import forms
from django.contrib.admin.forms import AdminAuthenticationForm
from django.contrib.auth.forms import AuthenticationForm
from django.contrib.auth.views import LoginView
from django.contrib.auth.views import PasswordChangeView
from django.core.exceptions import NON_FIELD_ERRORS
from django.utils.decorators import method_decorator
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.debug import sensitive_variables
from rest_framework import serializers
from rest_framework.authtoken.views import ObtainAuthToken
from rest_framework.exceptions import Throttled

from atlasserver.forcephot.forms import ThrottledPasswordChangeForm
from atlasserver.forcephot.throttles import ForcedPhotRateThrottle
from atlasserver.forcephot.throttles import LOGIN_FAILURE_WINDOW_SECONDS
from atlasserver.forcephot.throttles import login_failures_exceeded
from atlasserver.forcephot.throttles import LOGIN_LIMIT_MESSAGE
from atlasserver.forcephot.throttles import note_login_failure
from atlasserver.forcephot.throttles import password_was_wrong

if t.TYPE_CHECKING:
    # only for the annotations. FormView has no __class_getitem__, so FormView[t.Any] is correct
    # only because Python evaluates an annotation when a program reads it, and no code reads it.
    from django.http import HttpResponse
    from django.views.generic.edit import FormView
    from rest_framework.request import Request
    from rest_framework.response import Response


class LoginFailureLimitMixin(AuthenticationForm):
    """Refuse the password check once an address is over budget, and count each wrong password.

    Refused before the check: an over-budget address must not learn whether the password was
    right. The error carries the code "throttled", which ThrottledLoginView turns into a 429.

    An AuthenticationForm subclass rather than a bare mixin, so that super().clean() resolves for
    the type checkers; in the two forms below it still reaches the admin's clean() first.
    """

    @override
    def clean(self) -> dict[str, t.Any]:
        if self.request is not None and login_failures_exceeded(self.request):
            raise forms.ValidationError(LOGIN_LIMIT_MESSAGE, code="throttled")

        try:
            return super().clean()
        except forms.ValidationError:
            if self.request is not None and self.password_was_wrong():
                note_login_failure(self.request)
            raise

    def password_was_wrong(self) -> bool:
        """Return whether the refusal was for the password; see throttles.password_was_wrong."""
        if self.user_cache is not None:
            # the password checked out, and the account was refused after that
            return False

        return password_was_wrong(self.cleaned_data.get("username"), self.cleaned_data.get("password"))


class ThrottledAuthenticationForm(LoginFailureLimitMixin, AuthenticationForm):
    """The login page's form."""


class ThrottledAdminAuthenticationForm(LoginFailureLimitMixin, AdminAuthenticationForm):
    """The admin login's form; the admin reads site.login_form at request time."""


def throttled_form_invalid(view: FormView[t.Any], form: forms.BaseForm, field: str) -> HttpResponse:
    """Render the invalid form of a view. Answer a form that a budget refused with 429 and a Retry-After.

    `field` is the field that carries the error with the code "throttled". A 429 with a Retry-After
    is the answer of each other limit too.
    """
    refused = form.has_error(field, code="throttled")
    response = view.render_to_response(view.get_context_data(form=form), status=429 if refused else 200)
    if refused:
        response["Retry-After"] = str(int(LOGIN_FAILURE_WINDOW_SECONDS))

    return response


class ThrottledLoginView(LoginView):
    """Django's login page, with the failed-login budget of the client address."""

    authentication_form = ThrottledAuthenticationForm

    @override
    def form_invalid(self, form: AuthenticationForm) -> HttpResponse:
        return throttled_form_invalid(self, form, NON_FIELD_ERRORS)


class ThrottledPasswordChangeView(PasswordChangeView):
    """Django's page to change the password, with the failed-password budget of the account."""

    form_class = ThrottledPasswordChangeForm

    @override
    def form_invalid(self, form: forms.Form) -> HttpResponse:
        return throttled_form_invalid(self, form, "old_password")


# The error mails show the fields of the request. The decorator hides the password in them.
@method_decorator(sensitive_post_parameters("password"), name="dispatch")
class ObtainAuthTokenThrottled(ObtainAuthToken):
    """DRF's token endpoint, with the rate limit its base class removes and the failed-login budget.

    ObtainAuthToken sets throttle_classes = (), so the one endpoint that returns a token that does
    not expire was the one unmetered endpoint. No authenticators, because APIView.initial()
    authenticates before it throttles: a wrong password in an Authorization header was answered
    401 before the throttle ran, so one extra header turned the limit off. Nothing here reads
    request.user, and dropping SessionAuthentication drops only a CSRF check that a view acting on
    the credentials in its own body does not need.
    """

    authentication_classes = ()
    throttle_classes = [ForcedPhotRateThrottle]
    throttle_scope = "forcephotlogin"

    # no names, for the reason in ThrottledBasicAuthentication.authenticate
    @override
    @sensitive_variables()
    def post(self, request: Request, *args: t.Any, **kwargs: t.Any) -> Response:
        if login_failures_exceeded(request):
            raise Throttled(wait=LOGIN_FAILURE_WINDOW_SECONDS, detail=LOGIN_LIMIT_MESSAGE)

        try:
            return super().post(request, *args, **kwargs)
        except serializers.ValidationError as ex:
            # only a wrong password counts. The serializer marks a refused login with the code
            # "authorization", for a wrong password and a refused account alike; a body with no
            # password fails earlier, with another code.
            codes = ex.get_codes()
            # get_codes() keys its mapping by field name, or by list index for a list serializer.
            # Only the field-named form carries "non_field_errors", so a lookup by name on the
            # index-keyed form is a miss and not an error.
            codesbyfield = t.cast("dict[str, t.Any]", codes) if isinstance(codes, dict) else {}
            fieldcodes = codesbyfield.get("non_field_errors")
            body: dict[str, t.Any] = request.data if isinstance(request.data, dict) else {}
            if (
                isinstance(fieldcodes, list)
                and "authorization" in fieldcodes
                and password_was_wrong(body.get("username"), body.get("password"))
            ):
                note_login_failure(request)
            raise
