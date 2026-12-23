import datetime as dt
import typing as t
from typing import override

from django import forms
from django.contrib import admin
from django.contrib import messages
from django.contrib.admin.helpers import ActionForm
from django.contrib.admin.models import CHANGE
from django.contrib.admin.models import LogEntry
from django.contrib.admin.widgets import AutocompleteSelectMultiple

# this import also registers the stock admin classes of User and Group. atlasserver.forcephot
# comes before django.contrib.auth in INSTALLED_APPS, so without it the unregister calls below
# find no User and no Group.
from django.contrib.auth.admin import GroupAdmin
from django.contrib.auth.admin import UserAdmin
from django.contrib.auth.forms import AdminPasswordChangeForm
from django.contrib.auth.forms import UserChangeForm
from django.contrib.auth.models import Group
from django.contrib.auth.models import User
from django.db.models import Case
from django.db.models import Count
from django.db.models import F
from django.db.models import FloatField
from django.db.models import IntegerField
from django.db.models import Max
from django.db.models import Model
from django.db.models import OuterRef
from django.db.models import Subquery
from django.db.models import Sum
from django.db.models import Value
from django.db.models import When
from django.db.models.functions import Coalesce
from django.urls import reverse
from django.utils import formats
from django.utils import timezone
from django.utils.html import format_html
from django.utils.html import format_html_join
from rest_framework.authtoken.models import Token

import atlasserver.forcephot.models
from atlasserver.forcephot.forms import email_is_taken
from atlasserver.forcephot.misc import country_code_to_name
from atlasserver.forcephot.misc import country_region_to_name
from atlasserver.forcephot.models import Task
from atlasserver.forcephot.models import UsageDay
from atlasserver.forcephot.queue import HIGH_PRIORITY_GROUP
from atlasserver.forcephot.queue import RECALC_MAX_INTERVAL_SECONDS
from atlasserver.forcephot.queue import USAGE_HALF_LIFE_DAYS
from atlasserver.forcephot.queue import usage_records
from atlasserver.forcephot.queue import USAGE_RETENTION_DAYS
from atlasserver.forcephot.queue import usage_weight
from atlasserver.forcephot.queue import utcnow
from atlasserver.taskrunner import status as runnerstatus

if t.TYPE_CHECKING:
    from django.http import HttpRequest


class TaskUserFilter(admin.SimpleListFilter):
    """The filter of the list of the tasks that selects the tasks of one user.

    The page of a user has a link to the list with this filter. The list then shows the name of
    the user at its side, and a link that removes the filter.

    Without a user in the request, the filter has no choice and the list does not show it. A
    choice for each user makes a list that is too long for the side of the page.
    """

    title = "user"
    parameter_name = "user"

    def userid(self) -> int | None:
        """Return the id in the request, or None if the request has no id or the value is not a number."""
        try:
            return int(self.value() or "")
        except ValueError:
            return None

    @override
    def lookups(self, request: HttpRequest, model_admin: t.Any) -> list[tuple[str, str]]:
        value = self.value()
        if value is None:
            return []
        userid = self.userid()
        user = User.objects.filter(pk=userid).first() if userid is not None else None
        # A value with no user is also a choice. The list then shows that it has a filter, and
        # not all the tasks.
        return [(value, user.username if user is not None else "Unknown user")]

    @override
    def queryset(self, request: HttpRequest, queryset: t.Any) -> t.Any:
        if self.value() is None:
            return queryset
        userid = self.userid()
        return queryset.filter(user_id=userid) if userid is not None else queryset.none()


# pyrefly: ignore [implicit-any-type-argument]
# ModelAdmin is generic only in django-stubs; at runtime it has no __class_getitem__, so
# ModelAdmin[Task] as a base class raises TypeError on import. django-stubs-ext exists to
# monkeypatch that, but it is not worth a runtime dependency for one class.
class CustomAdmin(admin.ModelAdmin):
    # the changelist renders Task.__str__, which reads task.user — a lazy load the admin's own
    # foreign-key detection cannot see, costing one User query per row without this
    list_select_related = ["user"]
    list_filter = [TaskUserFilter]

    # make all fields read-only
    @override
    def has_change_permission(self, request: HttpRequest, obj: Model | None = None) -> bool:
        return False

    # Tasks come from the API and the queue page, which give them a queue position and the
    # fields the runner dispatches on. A row added here has neither, and a NULL queue position
    # sorts ahead of every task that is waiting.
    @override
    def has_add_permission(self, request: HttpRequest) -> bool:
        return False

    # Django's bulk action calls queryset.delete(), which never reaches Task.delete(): the rows
    # went while their result files and cached plot data stayed, and a finished task was removed
    # where every other path archives it.
    @override
    def delete_queryset(self, request: HttpRequest, queryset: t.Any) -> None:
        for task in queryset:
            task.delete()


admin.site.register(atlasserver.forcephot.models.Task, CustomAdmin)


# pyrefly: ignore [implicit-any-type-argument]
# ModelForm is generic only in django-stubs, as ModelAdmin is above.
class GroupMembersForm(forms.ModelForm):
    """The form of a group, with a field for the users who are its members.

    The stock form of a group has no such field: the members are the reverse side of User.groups.
    The widget gets the users from the search of the user admin. Thus the page holds only the
    current members, and not the full table of users. The source field of the widget is the
    foreign key to the user in the table that joins users and groups.
    """

    members = forms.ModelMultipleChoiceField(
        queryset=User.objects.all(),
        required=False,
        widget=AutocompleteSelectMultiple(
            User.groups.through._meta.get_field("user"),  # noqa: SLF001
            admin.site,
        ),
        # This form is the form of each group, and only one group has an effect on the queue.
        help_text=(
            "Search by username, name or email address. "
            f"A change of the members of the group '{HIGH_PRIORITY_GROUP}' has an effect on the queue "
            f"in a maximum of {RECALC_MAX_INTERVAL_SECONDS:.0f} seconds."
        ),
    )

    class Meta:
        model = Group
        fields = "__all__"  # noqa: DJ007

    def __init__(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Show the current members of a group that is in the database."""
        super().__init__(*args, **kwargs)
        if self.instance.pk is not None and "members" in self.fields:
            self.fields["members"].initial = self.instance.user_set.all()


class GroupWithMembersAdmin(GroupAdmin):
    form = GroupMembersForm

    def can_change_members(self, request: HttpRequest, obj: t.Any = None) -> bool:
        """Return whether this user can change the members of a group.

        A group gives its permissions to its members. Thus a change of the members is a change of
        the users, and it needs the permission to change users as well as the permission to change
        the group. Without this rule, a staff user who can change only groups can put permissions
        in a group, join the group, and get those permissions.
        """
        user: t.Any = request.user
        return self.has_change_permission(request, obj) and bool(user.has_perm("auth.change_user"))

    @override
    def get_form(
        self, request: HttpRequest, obj: t.Any = None, change: bool = False, **kwargs: t.Any
    ) -> type[forms.ModelForm]:  # pyrefly: ignore [implicit-any-type-argument]
        form: t.Any = super().get_form(request, obj, change=change, **kwargs)
        if self.can_change_members(request, obj):
            return form
        # A declared field with the value None is not a field of the subclass. The field must be
        # absent and not only hidden: a form that has the field and gets no value for it removes
        # all the members.
        return type(form.__name__, (form,), {"members": None})

    @override
    def save_related(self, request: HttpRequest, form: t.Any, formsets: t.Any, change: bool) -> None:
        super().save_related(request, form, formsets, change)
        if "members" in form.cleaned_data:
            form.instance.user_set.set(form.cleaned_data["members"])


admin.site.unregister(Group)
admin.site.register(Group, GroupWithMembersAdmin)


class GroupActionForm(ActionForm):
    # the changelist shows this field next to the action list. The field is optional, because the
    # other actions (e.g. the delete action) do not use a group.
    group = forms.ModelChoiceField(queryset=Group.objects.all(), required=False, label="Group:")


# the number of the tasks in the list of the last tasks on the page of a user
LAST_TASKS_COUNT: t.Final = 10
# The number of the locations with a row of their own in the list of the locations on the page
# of a user. One row shows the sum of the other locations.
TASK_LOCATIONS_COUNT: t.Final = 10
# The maximum number of the tasks that the list of the locations includes. The query for the
# locations reads the row of each task that it counts, and a user can have very many tasks.
TASK_LOCATIONS_TASKS = 20000


def task_state(task: Task, *, runner_stale: bool) -> str:
    """Return the state of a task for the page of its user, e.g. "finished, error: no data, archived".

    `runner_stale` tells that the task runner writes no status; see taskrunner.status.runner_is_stale.
    A task keeps the marker of its attempt (Task.attempt_open) while the task runner does not
    run. Nothing runs the task in that time; see Task.status.
    """
    state = task.status()
    if state == "running" and runner_stale:
        state += " (the task runner is not active)"
    elif state == "queued" and task.attempt_count:
        state += f", attempts: {task.attempt_count}"
    if task.error_msg:
        state += f", error: {task.error_msg}"
    # an archived task is a finished task that a user deleted or that the maintenance archived
    if task.is_archived:
        state += ", archived"
    return state


# The style sheet of the admin hides the part of a read-only field that is wider than its row.
# A table is as wide as its longest word. Two styles keep each column of a table on the page.
#
# The style of a table cell that shows text from outside of the server. Such text can be one
# long word, and the browser divides that word into lines. An error message can have many lines,
# and the cell keeps its line breaks.
LONG_TEXT_STYLE: t.Final = "overflow-wrap: anywhere; white-space: pre-line"
# The styles of the two boxes around a table, for a screen that is narrower than the table. The
# inner box gives the table a horizontal scroll bar. The field is as wide as its contents, and
# the grid column of the outer box has a minimum width of zero. Thus the field gets the width of
# its row, and not the width of the table.
TABLE_GRID_STYLE: t.Final = "display: grid; grid-template-columns: minmax(0, 1fr)"
TABLE_SCROLL_STYLE: t.Final = "overflow-x: auto"


def readonly_table(headers: t.Sequence[str], rows: t.Any) -> str:
    """Return a table for a read-only field of the admin. `rows` is the markup of the rows."""
    return format_html(
        '<div style="{}"><div style="{}"><table><thead><tr>{}</tr></thead><tbody>{}</tbody></table></div></div>',
        TABLE_GRID_STYLE,
        TABLE_SCROLL_STYLE,
        format_html_join("", '<th scope="col">{}</th>', ((header,) for header in headers)),
        rows,
    )


class PasswordChangeForm(AdminPasswordChangeForm[User]):
    """The admin form for the password of a user. It deletes the API token if the password is disabled.

    An administrator disables the password to stop the use of an account, and the token has no
    expiry. The signal delete_token_on_password_change deletes the token for a new password.
    """

    @override
    def save(self, commit: bool = True) -> t.Any:
        user = super().save(commit=commit)
        if commit and not self.cleaned_data["set_usable_password"]:
            Token.objects.filter(user=user).delete()
        return user


# pyrefly: ignore [implicit-any-type-argument]
# UserChangeForm has no __class_getitem__ at runtime
class UserEmailForm(UserChangeForm):
    """The admin form of a user. It refuses the email address of a different account.

    The database has a unique index on the address, which Django does not know. Without this check,
    the save raises an error and the page answers 500.
    """

    def clean_email(self) -> str:
        email = self.cleaned_data["email"]
        # an account with no address, and an account from before the index, can keep its value
        if email and "email" in self.changed_data and email_is_taken(email, exclude_user=self.instance):
            msg = "An account with that email address already exists."
            raise forms.ValidationError(msg, code="email_taken")
        return email


# pyrefly: ignore [implicit-any-type-argument]
# see CustomAdmin: UserAdmin has no __class_getitem__ at runtime either
class GroupUserAdmin(UserAdmin):
    form = UserEmailForm
    change_password_form = PasswordChangeForm
    action_form = GroupActionForm
    actions = ["add_to_group"]
    # The page of a user shows the values of these functions, and has no form field for them.
    # The read-only fields of the stock class stay read-only.
    readonly_fields = (
        *UserAdmin.readonly_fields,
        "email_verification",
        "usage_runtime",
        "usage_decayed",
        "queued_tasks",
        "tasks_total",
        "task_locations",
        "last_tasks",
    )

    # The usage, the tasks that wait or run, and the date of the registration of each user. The
    # usage sets the place of the tasks of the user in the queue; see
    # forcephot.queue.calculate_queue_positions. A click on the header of one of these columns
    # sorts the list by that column.
    #
    # The address of a sorted list has the position of the column (e.g. "?o=-6"). A new column
    # thus goes at the end, and a saved address of a sorted list stays correct.
    @override
    def get_list_display(self, request: HttpRequest) -> t.Any:
        return (*super().get_list_display(request), "usage_runtime", "usage_decayed", "queued_tasks", "date_joined")

    @override
    def get_fieldsets(self, request: HttpRequest, obj: t.Any = None) -> t.Any:
        fieldsets = super().get_fieldsets(request, obj)
        # the page that adds a user has no user, and thus no usage and no task
        if obj is None:
            return fieldsets
        tasks: dict[str, t.Any] = {"fields": ["queued_tasks"]}
        # The list of the users shows the usage and the number of the tasks that wait or run to
        # each staff member who can view the users. The targets of the tasks are data of the
        # tasks, and they need the permission to view the tasks.
        if self.admin_site.get_model_admin(Task).has_view_permission(request):
            tasks["fields"] += ["tasks_total", "task_locations", "last_tasks"]
            # The total is not the number of the tasks that the user submitted; see
            # Task.delete and taskrunner.main.do_maintenance.
            tasks["description"] = (
                "A user can delete a task that waits or runs, and the maintenance of the task runner deletes "
                "the old tasks. Thus the tasks in the database are not all the tasks that the user submitted."
            )
        return (
            *fieldsets,
            ("Account state", {"fields": ["email_verification"]}),
            ("Usage", {"fields": ["usage_runtime", "usage_decayed"]}),
            ("Tasks", tasks),
        )

    @override
    def get_queryset(self, request: HttpRequest) -> t.Any:
        # The values of the three columns come with the row of the user. A query for each row of
        # the list is thus not necessary, and the database can sort the list by each column.
        today = utcnow().date()

        def of_user(rows: t.Any, total: t.Any, zero: float) -> Coalesce:
            # the subquery has no row for a user with no row in `rows`, and the value is then zero
            totals = rows.filter(user=OuterRef("pk")).values("user").annotate(total=total).values("total")
            return Coalesce(Subquery(totals), Value(zero), output_field=total.output_field)

        # The weight of a usage record is a function of its day, and the usage records are of a
        # small number of days. The weights thus come from the function that the queue order
        # uses, and the database does no date arithmetic.
        weight = Case(
            *(
                When(day=today - dt.timedelta(days=agedays), then=Value(usage_weight(agedays)))
                for agedays in range(USAGE_RETENTION_DAYS + 1)
            ),
            default=Value(0.0),
            output_field=FloatField(),
        )
        firstday = today - dt.timedelta(days=USAGE_HALF_LIFE_DAYS - 1)
        return (
            super()
            .get_queryset(request)
            .annotate(
                usage_runtime_sum=of_user(
                    UsageDay.objects.filter(day__gte=firstday), Sum("seconds", output_field=FloatField()), 0.0
                ),
                usage_decayed_sum=of_user(usage_records(), Sum(F("seconds") * weight, output_field=FloatField()), 0.0),
                queued_tasks_count=of_user(Task.queued(), Count("pk", output_field=IntegerField()), 0),
            )
        )

    @admin.display(description=f"Run time ({USAGE_HALF_LIFE_DAYS} days)", ordering="usage_runtime_sum")
    def usage_runtime(self, user: t.Any) -> str:
        return f"{user.usage_runtime_sum / 3600:.1f} h"

    # the usage that the queue order uses: older run time counts less
    @admin.display(description="Usage in the queue", ordering="usage_decayed_sum")
    def usage_decayed(self, user: t.Any) -> str:
        return f"{user.usage_decayed_sum / 3600:.1f} h"

    # The tasks of the user that wait or run. The Queue badge of the navigation bar shows the same
    # number to the user. The label does not say "queued": that word is the state of one task
    # that waits (Task.status), and this number includes the tasks that run.
    @admin.display(description="Tasks that wait or run", ordering="queued_tasks_count")
    def queued_tasks(self, user: t.Any) -> int:
        return user.queued_tasks_count

    # An account is inactive for one of two causes. The user did not verify the email address of
    # the registration, or an administrator made the account inactive. The "Active" box of the
    # page does not tell the cause. The rule is that of views.awaiting_verification.
    @admin.display(description="Email verification")
    def email_verification(self, user: t.Any) -> str:
        # The two values come from the database and not from `user`. After a POST with an error,
        # `user` has the values of the form, and the database does not have them.
        active, linkdate = (
            User.objects.filter(pk=user.pk).values_list("is_active", "pending_verification__created").get()
        )
        if not active and linkdate is not None:
            # The row has the date of the last verification link. The server writes the date
            # before it sends the email, and the send can fail; see views.resend_verification.
            made = formats.localize(timezone.localtime(linkdate))
            return (
                "The account waits for the verification of its email address. "
                f"On {made}, the server made the last verification link."
            )
        if active:
            return "The account does not wait for the verification of its email address."
        return "The account is inactive, and it does not wait for the verification of its email address."

    # the total includes the archived tasks, which the list of the tasks shows also
    @admin.display(description="Tasks in the database")
    def tasks_total(self, user: t.Any) -> str:
        return format_html(
            '{} (<a href="{}?{}={}">show the list</a>)',
            Task.objects.filter(user=user).count(),
            reverse(f"{self.admin_site.name}:forcephot_task_changelist"),
            TaskUserFilter.parameter_name,
            user.pk,
        )

    # The location of a task is the location of the address of its request; see
    # views.client_location_fields. An image request with no location of its own has the location
    # of its parent task; see Task.new_imagerequest. Many accounts with one location can be the
    # accounts of one person.
    @admin.display(description="Locations of the tasks")
    def task_locations(self, user: t.Any) -> str:
        tasks_of_user = Task.objects.filter(user=user)
        # The newest task that the list does not include, for a user with more tasks than the
        # maximum. The index of the foreign key to the user gives this id with no read of a row.
        excluded = list(
            tasks_of_user.order_by("-pk").values_list("pk", flat=True)[TASK_LOCATIONS_TASKS : TASK_LOCATIONS_TASKS + 1]
        )
        if excluded:
            tasks_of_user = tasks_of_user.filter(pk__gt=excluded[0])
        groups = tasks_of_user.values_list("country_code", "region").annotate(tasks=Count("pk"), last=Max("timestamp"))
        # Two groups can have one name. Each country code that has no name is an unknown location.
        # Such a code is no code, the code "XX", or a code that pycountry does not know, e.g. "XK".
        locations: dict[str, tuple[int, dt.datetime]] = {}
        for country_code, region, tasks, last in groups:
            known = country_code_to_name(country_code) != "Unknown"
            name = country_region_to_name(country_code, region) if known else "Unknown"
            tasks_before, last_before = locations.get(name, (0, last))
            locations[name] = (tasks_before + tasks, max(last_before, last))
        if not locations:
            return "The user has no task in the database."

        ordered = sorted(locations.items(), key=lambda item: (-item[1][0], item[0]))
        # One location above the maximum has a row of its own. A row for the sum of one location
        # is not shorter, and it does not show the name of the location.
        own_rows = TASK_LOCATIONS_COUNT + 1 if len(ordered) == TASK_LOCATIONS_COUNT + 1 else TASK_LOCATIONS_COUNT
        shown, others = ordered[:own_rows], ordered[own_rows:]
        rows = [(name, tasks, formats.localize(timezone.localtime(last))) for name, (tasks, last) in shown]
        if others:
            lastother = max(last for _name, (_tasks, last) in others)
            rows.append(
                (
                    f"Other locations ({len(others)})",
                    sum(tasks for _name, (tasks, _last) in others),
                    formats.localize(timezone.localtime(lastother)),
                )
            )
        table = readonly_table(
            ("Location", "Tasks", "Last task"),
            format_html_join("", "<tr><td>{}</td><td>{}</td><td>{}</td></tr>", rows),
        )
        if not excluded:
            return table
        return format_html(
            "{}<p>The list includes only the newest {} tasks of the user.</p>", table, TASK_LOCATIONS_TASKS
        )

    @admin.display(description=f"Last {LAST_TASKS_COUNT} tasks")
    def last_tasks(self, user: t.Any) -> str:
        # The order is the order of the ids, which is the order of the submission. The index of
        # the foreign key to the user gives the rows in this order. Thus the database reads only
        # the rows that the page shows.
        tasks = list(Task.objects.filter(user=user).order_by("-pk")[:LAST_TASKS_COUNT])
        if not tasks:
            return "The user has no task in the database."

        # one read of the status file, and only for a page that shows a task with an open attempt
        runner_stale = any(task.status() == "running" for task in tasks) and runnerstatus.runner_is_stale()

        # format_html_join escapes each value: the name of the target and the error message are
        # text from outside of the server
        rows = format_html_join(
            "",
            '<tr><td><a href="{}">{}</a></td><td>{}</td><td>{}</td><td style="{}">{}</td><td>{}</td>'
            '<td style="{}">{}</td></tr>',
            (
                (
                    reverse(f"{self.admin_site.name}:forcephot_task_change", args=[task.pk]),
                    task.pk,
                    formats.localize(timezone.localtime(task.timestamp)),
                    task.get_request_type_display(),
                    LONG_TEXT_STYLE,
                    task.describe_target(),
                    "API" if task.from_api else "Website",
                    LONG_TEXT_STYLE,
                    task_state(task, runner_stale=runner_stale),
                )
                for task in tasks
            ),
        )
        return readonly_table(("Task", "Submitted", "Type", "Target", "Source", "State"), rows)

    # A group gives its permissions to its members, so the action needs the permission to change
    # users. A staff member who can only view the users does not get the action.
    @admin.action(permissions=["change"], description="Add the selected users to the group")
    def add_to_group(self, request: HttpRequest, queryset: t.Any) -> None:
        # Django validates the action form before it calls an action. Thus the value is the key of
        # a group, or it is empty.
        key = request.POST.get("group")
        group: t.Any = Group.objects.filter(pk=key).first() if key else None
        if group is None:
            self.message_user(request, "Select a group. The action changed no user.", messages.ERROR)
            return

        new_members = list(queryset.exclude(groups=group))
        group.user_set.add(*new_members)
        # the history page of each new member shows the administrator and the group
        administrator: t.Any = request.user
        LogEntry.objects.log_actions(
            administrator.pk, new_members, CHANGE, change_message=f"Added to the group '{group.name}'."
        )
        self.message_user(
            request,
            f"The group '{group.name}' contains all selected users. New members: {len(new_members)}.",
            messages.SUCCESS,
        )


admin.site.unregister(User)
admin.site.register(User, GroupUserAdmin)
