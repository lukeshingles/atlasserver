"""Keep the pending-verification marker in step with accounts activated outside the flow.

verify_email clears the marker, but an administrator ticking is_active -- the usual answer to "I
never got the email" -- does not. A marker left on an active account matters once that account is
disabled: awaiting_verification() would read it as unverified again, and the resend path would
hand out a link undoing the disable.

Known gap: QuerySet.update() emits no signals, so update(is_active=True) leaves the marker behind.
That is what update() is, a deliberate bypass of save() that skips auto_now and full_clean too;
closing it means a database trigger, which is a lot of machinery for a shell idiom. Every
Model.save() path is covered. If you do activate accounts with update(), delete their rows too.
"""

import typing as t

from django.conf import settings
from django.db.models import Q
from django.db.models.signals import post_save
from django.db.models.signals import pre_delete
from django.dispatch import receiver
from rest_framework.authtoken.models import Token

from atlasserver.forcephot.models import PendingEmailVerification
from atlasserver.forcephot.models import Task


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="forcephot.clear_verification_marker")
def clear_verification_marker(sender: t.Any, instance: t.Any, **kwargs: t.Any) -> None:
    """Delete the pending-verification row once its account is active, however that happened."""
    # login() saves with update_fields=["last_login"], which is by far the most frequent write to
    # this table; skipping the ones that cannot have touched is_active keeps this off that path.
    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "is_active" not in update_fields:
        return

    if instance.is_active:
        PendingEmailVerification.objects.filter(user=instance).delete()


@receiver(pre_delete, sender=settings.AUTH_USER_MODEL, dispatch_uid="forcephot.reclaim_task_files")
def reclaim_task_files(sender: t.Any, instance: t.Any, **kwargs: t.Any) -> None:
    """Remove the result files of the tasks that go with an account, before the cascade takes the rows.

    The collector deletes the rows with bulk SQL and never calls Task.delete(), so the data files,
    the private input copies and the cached plot data stayed on disk, where the web server serves
    the results without Django. The image requests that other users made from this account's tasks
    go with them too, by cascade, so their files are reclaimed here as well.
    """
    # This function locks the rows before any file goes, as Task.delete does. A PDF render
    # publishes its file only for a live row that it locked, so it cannot publish after the files
    # went. This runs inside the transaction of the collector, which holds the locks until the commit.
    # The lock is on the primary key in the order of the ids, for the reason that
    # forcephot.queue.calculate_queue_positions gives: a locking read through a different index
    # can deadlock with Task.delete.
    goingids = set(Task.objects.filter(Q(user=instance) | Q(parent_task__user=instance)).values_list("id", flat=True))
    list(Task.objects.select_for_update().filter(id__in=sorted(goingids)).order_by("id").values_list("id", flat=True))

    going = (
        Task.objects.filter(id__in=goingids)
        .select_related("parent_task")
        .prefetch_related(Task.prefetch_imagerequests())
    )
    for task in going:
        task.delete_result_files(going=goingids)
        task.forget_derived_cache()


@receiver(post_save, sender=settings.AUTH_USER_MODEL, dispatch_uid="forcephot.delete_token_on_password_change")
def delete_token_on_password_change(sender: t.Any, instance: t.Any, created: bool, **kwargs: t.Any) -> None:
    """Delete the API token of an account when its password changes.

    The token has no expiry. Thus temporary access to an account must not survive a change or a
    reset of the password; see verification.send_email_change_confirmation.

    set_password() keeps the new raw password in _password, and AbstractBaseUser.save() clears it
    after this signal. Each path that sets a password calls set_password() and then save(): the
    password change page, the password reset page, the two admin forms and the shell. An
    administrator can also disable the password, and set_unusable_password() does not set
    _password; see admin.PasswordChangeForm for that case.

    A login can also write a new hash, when the hasher or its parameters change. The setter of
    check_password() clears _password before it saves, so that write keeps the token. Otherwise a
    change of the hasher deletes the token of each user at the next login.
    """
    if created or getattr(instance, "_password", None) is None:
        return

    update_fields = kwargs.get("update_fields")
    if update_fields is not None and "password" not in update_fields:
        return

    Token.objects.filter(user=instance).delete()
