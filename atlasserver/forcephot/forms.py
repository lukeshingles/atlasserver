import logging
import typing as t
from typing import override

from django import forms
from django.contrib.auth import get_user_model
from django.contrib.auth.forms import PasswordChangeForm
from django.contrib.auth.forms import PasswordResetForm
from django.contrib.auth.forms import UserCreationForm
from django.contrib.auth.models import User
from django.core.mail import EmailMultiAlternatives
from django.template import loader
from django.utils.translation import gettext_lazy as _

from atlasserver.forcephot.throttles import ACCOUNT_GUESS_LIMIT_MESSAGE
from atlasserver.forcephot.throttles import account_password_failures_exceeded
from atlasserver.forcephot.throttles import note_account_password_failure

logger = logging.getLogger(__name__)


def unverified_accounts_at(email: str):
    """Return the accounts at this address that wait for the confirmation of the address.

    The queryset form of views.awaiting_verification: inactive, and with a PendingEmailVerification
    row.
    """
    return get_user_model().objects.filter(email__iexact=email, is_active=False, pending_verification__isnull=False)


def email_is_taken(email: str, exclude_user=None, *, ignore_unverified: bool = False) -> bool:
    """Return True if another account already uses this email address.

    Django does not enforce uniqueness on User.email, but duplicates make the password reset flow
    ambiguous (it emails a reset link for every matching account), so reject them here.

    With `ignore_unverified`, an account that waits for the confirmation of the address does not
    count; see RegistrationForm.clean_email.
    """
    others = get_user_model().objects.filter(email__iexact=email)
    if exclude_user is not None and exclude_user.pk is not None:
        others = others.exclude(pk=exclude_user.pk)
    if ignore_unverified:
        others = others.exclude(pk__in=unverified_accounts_at(email).values("pk"))

    return others.exists()


class EmailChangeForm(forms.Form):
    """A form for a logged-in user to change their account email address after confirming their password."""

    error_messages = {
        "password_incorrect": _("Your password was entered incorrectly. Please enter it again."),
        "email_taken": _("An account with that email address already exists."),
    }
    password = forms.CharField(
        label=_("Current password"),
        strip=False,
        widget=forms.PasswordInput(attrs={"autocomplete": "current-password"}),
        help_text=_("For security, please enter your current password."),
    )
    new_email = forms.EmailField(
        label=_("New email address"), max_length=254, help_text=_("Give a valid email address.")
    )

    def __init__(self, user: User, *args, **kwargs) -> None:
        """Bind the form to the account whose address is being changed."""
        self.user = user
        super().__init__(*args, **kwargs)

    def clean_password(self):
        password = self.cleaned_data["password"]

        # The person who guesses here has a session for this account, so the budget is for the
        # account; see throttles.account_password_failures_exceeded. This code refuses the check
        # before it reads the password. Thus a guess over the budget gets no answer.
        if account_password_failures_exceeded(self.user.pk):
            raise forms.ValidationError(ACCOUNT_GUESS_LIMIT_MESSAGE, code="throttled")

        if not self.user.check_password(password):
            note_account_password_failure(self.user.pk)
            raise forms.ValidationError(self.error_messages["password_incorrect"], code="password_incorrect")
        return password

    def clean_new_email(self):
        new_email = self.cleaned_data["new_email"]

        # Only once the password has been proved. Django runs every clean_<field> independently and
        # carries on past a failed one, so this used to answer "is this address registered here?"
        # for anyone with any account and no password at all -- an enumeration oracle over the
        # whole user table, rendered right next to the field.
        #
        # password is declared above new_email, so it has already been cleaned by now; its absence
        # from cleaned_data is exactly the case where clean_password rejected it.
        if "password" not in self.cleaned_data:
            return new_email

        # An account that waits for the confirmation of the address does not count, as in
        # RegistrationForm.clean_email. views.confirm_email_change deletes such an account.
        if email_is_taken(new_email, exclude_user=self.user, ignore_unverified=True):
            raise forms.ValidationError(self.error_messages["email_taken"], code="email_taken")
        return new_email


class ResendVerificationForm(forms.Form):
    """Asks only for the address, so that someone locked out of an unverified account can recover.

    No password field: the point is to reach a user who cannot log in, and the link goes to the
    address itself, so knowing the address is not enough to take anything over.
    """

    email = forms.EmailField(
        label=_("Email address"),
        max_length=254,
        help_text=_("The address you registered with. We'll send a fresh verification link."),
    )


class RegistrationForm(UserCreationForm[User]):
    """A form that creates a user, with no privileges, from the given username and password."""

    error_messages = {
        "password_mismatch": _("The two password fields didn't match."),
        "email_taken": _("An account with that email address already exists."),
    }
    email = forms.EmailField(max_length=254, help_text="Required. Give a valid email address.")

    def username_is_replaced(self, username: str) -> bool:
        """Return whether each account with this username is an account that this registration replaces.

        views.register deletes the unverified accounts at the submitted address before it saves
        the new account; see clean_email. A person who registers again with the username of such
        an account, for example after the loss of the password, can thus use that username. The
        address is the raw value, because clean_username runs before clean_email. If the account
        becomes active at the same time, register does not delete it, and the unique index of the
        username then refuses the new account.
        """
        email = str(self.data.get("email") or "").strip()
        holders = get_user_model().objects.filter(username__iexact=username)
        return (
            bool(email)
            and holders.exists()
            and not holders.exclude(pk__in=unverified_accounts_at(email).values("pk")).exists()
        )

    @override
    def clean_username(self):
        username = self.cleaned_data.get("username")
        if username and self.username_is_replaced(username):
            return username

        return super().clean_username()

    @override
    def validate_unique(self):
        # The model check of the unique username, with the same exception as clean_username. The
        # username passed its field checks, because it is in cleaned_data. Thus the only error that
        # the model check adds to it is the error for a username that exists.
        username = self.cleaned_data.get("username")
        replaced = bool(username) and self.username_is_replaced(username)

        super().validate_unique()

        if replaced and "username" in self.errors:
            del self.errors["username"]
            self.cleaned_data["username"] = username

    def clean_email(self):
        email = self.cleaned_data["email"]

        # An account that waits for the confirmation of this address does not block a new
        # registration, and views.register replaces that account. Nobody proved the address for
        # either account. Without this rule, a person who registers first with the address of
        # someone else holds that address, and a resend every few days keeps the account.
        if email_is_taken(email, ignore_unverified=True):
            raise forms.ValidationError(self.error_messages["email_taken"], code="email_taken")
        return email

    # pyrefly: ignore [bad-override]
    class Meta:
        model = get_user_model()
        fields = (
            "username",
            "email",
            "password1",
            "password2",
        )


class ReportingPasswordResetForm(PasswordResetForm):
    """Django's form for a password reset, which also tells the view that a mail failed.

    Django's send_mail records an error in the log and returns nothing. The view needs the result,
    because a failed mail must not use the send permit of the address.
    """

    send_failed = False

    @override
    def send_mail(
        self,
        subject_template_name: str,
        email_template_name: str,
        context: dict[str, t.Any],
        from_email: str | None,
        to_email: str,
        html_email_template_name: str | None = None,
    ) -> None:
        # the subject of a mail must not contain a line end
        subject = "".join(loader.render_to_string(subject_template_name, context).splitlines())
        body = loader.render_to_string(email_template_name, context)
        message = EmailMultiAlternatives(subject, body, from_email, [to_email])
        if html_email_template_name is not None:
            message.attach_alternative(loader.render_to_string(html_email_template_name, context), "text/html")

        try:
            message.send()
        except Exception:
            self.send_failed = True
            logger.exception("Could not send a password reset email to user %s", context["user"].pk)


class ThrottledPasswordChangeForm(PasswordChangeForm):
    """Django's form to change the password, with the failed-password budget of the account.

    The person who guesses the old password here has a session for this account; see
    throttles.account_password_failures_exceeded.
    """

    @override
    def clean_old_password(self):
        if account_password_failures_exceeded(self.user.pk):
            raise forms.ValidationError(ACCOUNT_GUESS_LIMIT_MESSAGE, code="throttled")

        try:
            return super().clean_old_password()
        except forms.ValidationError:
            note_account_password_failure(self.user.pk)
            raise


class ThrottledAdminPasswordChangeForm(ThrottledPasswordChangeForm):
    """The form of the admin page that changes the password of the signed-in account.

    AdminSite.password_change reads site.password_change_form at request time. Its default form
    checks the old password with no budget.
    """

    # the same as django.contrib.admin.forms.AdminPasswordChangeForm
    required_css_class = "required"
