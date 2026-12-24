import math
import typing as t
from typing import override

from django.conf import settings
from django.contrib.staticfiles.storage import staticfiles_storage
from django.core.exceptions import ObjectDoesNotExist
from rest_framework import serializers
from rest_framework.reverse import reverse

from atlasserver.forcephot.models import get_mjd_min_default
from atlasserver.forcephot.models import MPC_NAME_WHITESPACE
from atlasserver.forcephot.models import Task
from atlasserver.forcephot.throttles import client_key
from atlasserver.forcephot.throttles import count_in_window
from atlasserver.forcephot.webhooks import CALLBACK_RESOLVE_TIMEOUT_LIMIT
from atlasserver.forcephot.webhooks import CALLBACK_RESOLVE_TIMEOUT_WINDOW_SECONDS
from atlasserver.forcephot.webhooks import CallbackResolveTimeoutError
from atlasserver.forcephot.webhooks import CallbackUrlError
from atlasserver.forcephot.webhooks import validate_callback_url

if t.TYPE_CHECKING:
    from collections.abc import Mapping


def stack_requests_allowed(context: Mapping[str, t.Any]) -> bool:
    """Return whether the caller in this serializer context may submit an image stack request.

    The queue page reads the same rule to decide whether to offer the option, so the two cannot
    drift: an account that sees the box can submit, and one that does not see it cannot.
    """
    user = getattr(context.get("request"), "user", None)
    if user is None or not getattr(user, "is_authenticated", False):
        return False

    return bool(getattr(user, "is_staff", False) or user.pk in settings.TEST_USERS)


def is_finite_float(val):
    if val is None:
        return False
    try:
        f_val = float(val)
    except TypeError, ValueError:
        # TypeError as well as ValueError: a JSON body can put a list or an object where a number
        # belongs, and float() raises TypeError for those, which would surface as a 500
        return False

    return math.isfinite(f_val)


class ForcePhotTaskSerializer(serializers.ModelSerializer[Task]):
    # memoised queue offset, or None before the first computation. 0 is a normal value, thus
    # it cannot be the marker for "not computed yet".
    _min_queuepos_cache: int | None = None

    # The result links below name the file's static path, which the web server answers without
    # Django. A check that a Django view makes (see views._taskresultfile_response) does not reach
    # a link that was already handed out.
    def get_result_url(self, obj) -> str | None:
        localresultfile = obj.localresultfile()
        if localresultfile and not obj.error_msg and (request := self.context.get("request")):
            return request.build_absolute_uri(staticfiles_storage.url(localresultfile))

        return None

    def get_parent_task_url(self, obj) -> str | None:
        if obj.parent_task_id and (request := self.context.get("request")):
            try:
                # select_related("parent_task") on the viewset queryset means this is already
                # loaded; the attribute access only falls back to a query for unprefetched callers
                parent = obj.parent_task
            except ObjectDoesNotExist:
                return None
            if parent is None or parent.is_archived:
                return None
            return request.build_absolute_uri(reverse("task-detail", args=[obj.parent_task_id]))

        return None

    def get_pdfplot_url(self, obj) -> str | None:
        # only a forced photometry task has a light curve; see views.taskpdfplot
        if (
            obj.request_type == Task.RequestType.FP
            and obj.localresultfile()
            and not obj.error_msg
            and (request := self.context.get("request"))
        ):
            return request.build_absolute_uri(reverse("taskpdfplot", args=[obj.id]))

        return None

    def get_previewimage_url(self, obj) -> str | None:
        if obj.localresultpreviewimagefile and (request := self.context.get("request")):
            return request.build_absolute_uri(staticfiles_storage.url(obj.localresultpreviewimagefile))

        return None

    def get_imagerequest_url(self, obj) -> str | None:
        if obj.imagerequest_task_id and (request := self.context.get("request")):
            return request.build_absolute_uri(reverse("task-detail", args=[obj.imagerequest_task_id]))

        return None

    # the finishtimestamp checks below are not redundant with the file existence checks: an
    # unfinished task cannot have produced a result yet, so testing the timestamp first skips a
    # filesystem stat for every queued task in the page
    # Each of the two checked for the one request type that produces the file: the lookups stat the
    # results directory, and a page of a hundred light-curve tasks stated it three hundred times for
    # files that no light-curve task has. The queue page reads the links on those rows only.
    def get_result_imagezip_url(self, obj) -> str | None:
        if obj.request_type != "IMGZIP" or not obj.finishtimestamp:
            return None

        if (imagezipfile := obj.localresultimagezipfile) and (request := self.context.get("request")):
            return request.build_absolute_uri(staticfiles_storage.url(imagezipfile))

        return None

    def get_result_imagestack_url(self, obj) -> str | None:
        if obj.request_type != "SSOSTACK" or not obj.finishtimestamp:
            return None

        if (imagestackfile := obj.localresultimagestackfile) and (request := self.context.get("request")):
            return request.build_absolute_uri(staticfiles_storage.url(imagestackfile))

        return None

    @property
    def min_queuepos_relative(self) -> int:
        """Return the queue offset, computed once per request rather than once per task.

        Task.min_queuepos_relative() is a global aggregate that does not depend on the task being
        serialised. The viewset has made it already for the entity-tag, and hands it over in the
        context as "min_queuepos_relative"; a serializer built without it makes the aggregate once.
        Under many=True this serializer instance is reused for every task in the page, so the memo
        turns N aggregate queries into one.
        """
        if self._min_queuepos_cache is None:
            given = self.context.get("min_queuepos_relative")
            self._min_queuepos_cache = Task.min_queuepos_relative() if given is None else given

        return self._min_queuepos_cache

    def get_queuepos(self, obj: Task) -> int | None:
        return obj.queuepos_from(self.min_queuepos_relative)

    @staticmethod
    def _rounded_seconds(value: float | None) -> float | None:
        """Round a second count for display, or pass through the None that means "not yet"."""
        return None if value is None else round(value, 1)

    def get_waittime(self, obj) -> float | None:
        """Seconds the task spent in the queue before it started."""
        return self._rounded_seconds(obj.waittime())

    def get_runtime(self, obj) -> float | None:
        """Seconds the task took to run."""
        return self._rounded_seconds(obj.runtime())

    # declared rather than left to ModelSerializer, which infers both as never null from the
    # model. to_representation empties them for a reader who is not the owner or staff, so the
    # published schema says that they can be null.
    user_id = serializers.IntegerField(read_only=True, allow_null=True)
    username = serializers.CharField(read_only=True, allow_null=True)

    queuepos = serializers.SerializerMethodField("get_queuepos")
    # declared rather than left to ModelSerializer, which would resolve these two model methods to
    # a plain ReadOnlyField and render their full float precision
    waittime = serializers.SerializerMethodField("get_waittime")
    runtime = serializers.SerializerMethodField("get_runtime")
    result_url = serializers.SerializerMethodField("get_result_url")
    parent_task_url = serializers.SerializerMethodField("get_parent_task_url")
    pdfplot_url = serializers.SerializerMethodField("get_pdfplot_url")
    previewimage_url = serializers.SerializerMethodField("get_previewimage_url")
    imagerequest_url = serializers.SerializerMethodField("get_imagerequest_url")
    result_imagezip_url = serializers.SerializerMethodField("get_result_imagezip_url")
    result_imagestack_url = serializers.SerializerMethodField("get_result_imagestack_url")

    def callback_resolve_budget_key(self) -> str | None:
        """Return the cache key of the budget of resolve timeouts of the caller, or None with no request.

        The key is the user id, or the client address for a caller with no account.
        """
        request = self.context.get("request")
        if request is None:
            return None

        user = getattr(request, "user", None)
        if user is not None and user.is_authenticated:
            return f"callback-resolve-timeouts-user-{user.pk}"

        return f"callback-resolve-timeouts-client-{client_key(request)}"

    def validate_callback_url(self, value):
        if value in (None, ""):
            return None

        # A name whose DNS server does not answer holds a web worker for the full resolve timeout.
        # After some timeouts, the caller gets an error at once, with no resolve.
        budgetkey = self.callback_resolve_budget_key()
        if (
            budgetkey is not None
            and count_in_window(budgetkey, CALLBACK_RESOLVE_TIMEOUT_WINDOW_SECONDS, increment=False)
            >= CALLBACK_RESOLVE_TIMEOUT_LIMIT
        ):
            msg = (
                "callback_url refused: the hostnames of too many callback URLs from this account did not "
                f"resolve in time. Wait {CALLBACK_RESOLVE_TIMEOUT_WINDOW_SECONDS // 60} minutes, then try again."
            )
            raise serializers.ValidationError({"callback_url": msg})

        try:
            # one submission validates this same URL for every row of a radeclist, and then again
            # for the whole list; views.create opens the scope that answers the repeats
            return validate_callback_url(value)
        except CallbackResolveTimeoutError as ex:
            if budgetkey is not None:
                count_in_window(budgetkey, CALLBACK_RESOLVE_TIMEOUT_WINDOW_SECONDS)
            raise serializers.ValidationError({"callback_url": str(ex)}) from ex
        except CallbackUrlError as ex:
            raise serializers.ValidationError({"callback_url": str(ex)}) from ex

    @staticmethod
    def validate_mpc_name(value, prefix="", field="mpc_name"):
        # rejects the characters that would break the shell command the runner builds, rather than
        # allowing a fixed alphabet: MPC designations contain punctuation this cannot predict
        #
        # mpc_name is nullable, and DRF calls validate_<field> even when the value is None
        if value is None:
            return value

        # MPC_NAME_WHITESPACE, not str.strip(): the model, both constraints and both migrations
        # use that set, and stripping more here would make the API call an em-space blank while
        # the database still called it a name. Task.save() does this too; doing it here as well is
        # what turns a whitespace-only name into a 400 rather than an unexplained 500.
        value = value.strip(MPC_NAME_WHITESPACE)
        if value == "":
            return value

        # The quotes and the semicolon would break the shell command. The runner gives the name
        # in single quotes as one argument to the remote script, and that script reads its
        # options as key=value arguments. Thus "=" and a leading "-" could set an option, and "$",
        # "`" and "\\" have a meaning if the script expands its arguments. A real designation
        # has none of these characters. A hyphen inside a name stays valid ("Hale-Bopp").
        badchars = "'\";=$`\\"
        if value.startswith("-") or any(c in badchars or not c.isprintable() for c in value):
            raise serializers.ValidationError(
                {
                    field: (
                        f"{prefix}Invalid mpc_name. The name must not start with a hyphen or contain quotes,"
                        " semicolons, the characters = $ ` \\, or control characters"
                    )
                }
            )

        return value

    # The ranges astrocalc applies on the radeclist path, so that a JSON submission cannot queue a
    # position the sky does not have and the runner run force.sh on it.
    @staticmethod
    def validate_ra(value, prefix="", field="ra"):
        if value is None or value == "":
            return value

        if not is_finite_float(value) or not 0.0 <= float(value) <= 360.0:
            raise serializers.ValidationError(
                {field: f"{prefix}ra must be a finite floating-point number of degrees between 0 and 360."}
            )

        return value

    @staticmethod
    def validate_dec(value, prefix="", field="dec"):
        if value is None or value == "":
            return value

        if not is_finite_float(value) or not -90.0 <= float(value) <= 90.0:
            raise serializers.ValidationError(
                {field: f"{prefix}dec must be a finite floating-point number of degrees between -90 and 90."}
            )

        return value

    # the same finite check as ra and dec: a NaN here reached the database, where mysqlclient
    # refuses it with a 500, and the runner's command line, as `pmra=nan`
    @staticmethod
    def validate_propermotion_ra(value):
        if value is None or value == "":
            return value

        if not is_finite_float(value):
            raise serializers.ValidationError(
                {"propermotion_ra": "propermotion_ra must be a finite floating-point number."}
            )

        return value

    @staticmethod
    def validate_propermotion_dec(value):
        if value is None or value == "":
            return value

        if not is_finite_float(value):
            raise serializers.ValidationError(
                {"propermotion_dec": "propermotion_dec must be a finite floating-point number."}
            )

        return value

    @staticmethod
    def validate_mjd_min(value):
        if value is None or value == "":
            return value

        if not is_finite_float(value):
            raise serializers.ValidationError(
                {"mjd_min": "mjd_min must be either None or a finite floating-point number."}
            )

        return value

    def validate_mjd_max(self, value):
        if value is None or value == "":
            return value

        if not is_finite_float(value):
            raise serializers.ValidationError(
                {"mjd_max": "mjd_max must be either None or a finite floating-point number."}
            )

        return value

    def submitted(self, attrs, field, default=None):
        """Return the value of a field, falling back to the stored task on an update.

        Without the fallback, an update is judged only on the fields it changes, so changing
        (say) just the comment of an existing task is rejected for having no target. On a PUT as
        much as on a PATCH: every field is optional, and update() writes only the fields sent, so
        the row after either is the stored row with those fields changed.
        """
        if field in attrs:
            return attrs[field]

        if self.instance is not None:
            return getattr(self.instance, field, default)

        return default

    # The fields that only the submitter and staff may read. Reading a task is public on purpose,
    # but the public part is the measurement. The callback carries no signature, so its URL is the
    # whole credential for whatever it points at. The user id and the username say who asked for
    # the measurement, and task ids are sequential, so a reader of these could walk every task and
    # collect every user's positions of interest.
    OWNER_ONLY_FIELDS = ("callback_url", "user_id", "username")

    @override
    def to_representation(self, instance: Task) -> dict[str, t.Any]:
        """Serialise a task, keeping the submitter's identity and callback URL to the submitter.

        Emptied rather than dropped, so that the shape of the response does not depend on who is
        asking. Staff read everything: is_owned_by counts a staff member as an owner.
        """
        data = super().to_representation(instance)

        if not instance.is_owned_by(getattr(self.context.get("request"), "user", None)):
            data.update(dict.fromkeys(self.OWNER_ONLY_FIELDS))

        return data

    @override
    def update(self, instance: Task, validated_data: dict[str, t.Any]) -> Task:
        """Apply a change to a task, writing only the columns it touched.

        A bare save() writes every column from the copy loaded at the start of the request, and the
        runner and the queue write the same row meanwhile: a PATCH that overlapped a finish
        reverted it, and the task was dispatched again. task_modified_datetime is named because it
        is auto_now, which Django refreshes only when update_fields lists it.
        """
        for attr, value in validated_data.items():
            setattr(instance, attr, value)

        instance.save(update_fields=[*validated_data, "task_modified_datetime"])

        return instance

    # The fields that the runner reads to make the measurement. The result file of a task belongs
    # to these values, so an update cannot change them. A task that the runner has claimed would
    # otherwise describe a different target or date range from its result. The owner can submit a
    # new task instead.
    EXECUTION_INPUT_FIELDS = (
        "mpc_name",
        "ra",
        "dec",
        "mjd_min",
        "mjd_max",
        "radec_epoch_year",
        "propermotion_ra",
        "propermotion_dec",
        "use_reduced",
        "request_type",
        "parent_task_id",
    )

    @staticmethod
    def _same_input(submitted: t.Any, stored: t.Any) -> bool:
        """Return whether a submitted input value is the value that the task already has."""
        # an empty string and None both mean "not given", e.g. a stored blank mpc_name
        if submitted == "":
            submitted = None
        if stored == "":
            stored = None
        if submitted is None or stored is None:
            return submitted is stored
        if isinstance(stored, bool) or isinstance(submitted, bool):
            return bool(submitted == stored)
        # numbers by value, because the stored epoch is a Decimal and JSON gives a float or a string
        if not isinstance(stored, str) and is_finite_float(submitted) and is_finite_float(stored):
            return float(submitted) == float(stored)
        return bool(submitted == stored)

    def refuse_input_changes(self, attrs) -> None:
        """Raise a ValidationError if an update changes an execution input of the task."""
        if self.instance is None:
            return

        changed = {
            field: "This field cannot change after the task is submitted. Submit a new task instead."
            for field in self.EXECUTION_INPUT_FIELDS
            if field in attrs and not self._same_input(attrs[field], getattr(self.instance, field, None))
        }
        if changed:
            raise serializers.ValidationError(changed)

    @override
    def validate(self, attrs):
        self.refuse_input_changes(attrs)

        mpc_name = self.submitted(attrs, "mpc_name")
        request_type = self.submitted(attrs, "request_type")

        # RA 0 and Dec 0 are valid coordinates, so test for "not given" rather than falsiness
        ra_missing = self.submitted(attrs, "ra") in (None, "")
        dec_missing = self.submitted(attrs, "dec") in (None, "")

        # Before the branch on the target: an IMGZIP task carries its parent's target, so these
        # rules hold for an mpc_name request as much as for an ra/dec one.
        # The stack request is offered to the accounts the settings name; the page's flag is only a
        # hint to the browser, so the rule is applied here. On a creation, and on an update that
        # turns another kind of task into one, or a PATCH of request_type would pass the gate.
        becomes_stack = request_type == "SSOSTACK" and (
            self.instance is None or self.instance.request_type != "SSOSTACK"
        )
        if becomes_stack and not stack_requests_allowed(self.context):
            msg = "Image stack requests are not enabled for this account."
            raise serializers.ValidationError(msg)

        # A task keeps its kind of image request. MAX_USER_IMGZIP_TASKS counts live IMGZIP rows at
        # creation, so a request changed to FP and back would not be counted against it.
        if self.instance is not None and (self.instance.request_type == "IMGZIP") != (request_type == "IMGZIP"):
            msg = "The request_type of an image request cannot be changed, and a task cannot become one."
            raise serializers.ValidationError({"request_type": msg})

        if request_type == "IMGZIP":
            # An image request is not created here, and the message says so: parent_task_id is a
            # ReadOnlyField that to_internal_value drops, so the old message asked for a field the
            # caller could never send. RequestImages carries what an image request needs.
            if self.instance is None:
                msg = (
                    "IMGZIP tasks cannot be created here. Ask for the images of a finished"
                    " forced photometry task by POSTing to /queue/<id>/requestimages/."
                )
                raise serializers.ValidationError(msg)

            # An existing one must keep its parent: the runner names the parent's data file as the
            # list of observations to fetch images for.
            parent_task_id = self.submitted(attrs, "parent_task_id")
            if not parent_task_id:
                msg = "An IMGZIP task must keep its parent_task_id set to an FP task."
                raise serializers.ValidationError(msg)

            try:
                Task.objects.all().get(id=parent_task_id, request_type="FP")
            except ObjectDoesNotExist, IndexError:
                msg = "An IMGZIP task must keep its parent_task_id set to an FP task id."
                raise serializers.ValidationError(msg) from None

        if mpc_name:  # it's an MPC object name
            if not ra_missing or not dec_missing:
                raise serializers.ValidationError({"mpc_name": "mpc_name was given but RA and Dec were not empty."})
            # Check the values and not the names of the fields. A client can send each field, with null
            # in it. The task runner also takes 0 as no proper motion.
            if request_type == "SSOSTACK" and (attrs.get("propermotion_ra") or attrs.get("propermotion_dec")):
                msg = "Proper motion cannot be used for SSO image stack requests."
                raise serializers.ValidationError(msg)
        elif request_type == "SSOSTACK":
            msg = "Image stacking only works on MPC objects."
            raise serializers.ValidationError(msg)
        else:
            # The target rules, which apply to an IMGZIP task as much as to any other: an image
            # request carries the parent's own coordinates (see Task.new_imagerequest) and the
            # runner dispatches on them, and task_target_is_mpcname_or_radec requires a target of
            # every row. Checking here is what makes a request that clears ra and dec a 400 rather
            # than an IntegrityError raised by the constraint.
            if ra_missing and dec_missing:
                msg = "Either an mpc_name or (ra, dec) must be specified."
                raise serializers.ValidationError({"non_field_errors": msg})
            if dec_missing:
                raise serializers.ValidationError({"dec": "ra was set but dec is missing."})
            if ra_missing:
                raise serializers.ValidationError({"ra": "dec was set but ra is missing."})

        if "mjd_min" in attrs and attrs["mjd_min"] is not None and not is_finite_float(attrs["mjd_min"]):
            raise serializers.ValidationError(
                {"mjd_min": "mjd_min must be either None or a finite floating-point number."}
            )

        mjd_max = self.submitted(attrs, "mjd_max")
        if mjd_max not in (None, ""):
            # a zero or negative upper bound cannot select any observation, and the task runner
            # treats a falsy mjd_max as "not given", which would silently widen the request to
            # the whole archive rather than narrowing it
            if float(mjd_max) <= 0:
                raise serializers.ValidationError({"mjd_max": "mjd_max must be a positive MJD."})

            # an explicit mjd_min of None means "no lower bound" and is saved as-is, so only
            # substitute the model default (30 days ago) when mjd_min was not given at all
            mjd_min = self.submitted(attrs, "mjd_min", default=get_mjd_min_default())
            if mjd_min not in (None, "") and not float(mjd_max) > float(mjd_min):
                raise serializers.ValidationError(
                    {"mjd_max": f"mjd_max must be greater than mjd_min ({mjd_min} was applied)."}
                )

        return attrs

    class Meta:  # ty: ignore[incompatible-attribute-override]
        model = Task

        fields = [
            "url",
            "id",
            "user_id",
            "username",
            "timestamp",
            "mpc_name",
            "ra",
            "dec",
            "mjd_min",
            "mjd_max",
            "radec_epoch_year",
            "propermotion_ra",
            "propermotion_dec",
            "use_reduced",
            "finished",
            "result_url",
            "comment",
            "send_email",
            "callback_url",
            "starttimestamp",
            "finishtimestamp",
            "error_msg",
            "previewimage_url",
            "parent_task_id",
            "parent_task_url",
            "request_type",
            "pdfplot_url",
            "queuepos",
            "imagerequest_task_id",
            "imagerequest_url",
            "imagerequest_finished",
            "result_imagestack_url",
            "result_imagezip_url",
            "userqueuedtasks_on_submit",
            "waittime",
            "runtime",
            "attempt_count",
        ]

        # The message does not contain the value, because a response cannot encode each string of a
        # JSON body. The default message of a choice field contains it.
        extra_kwargs = {
            "request_type": {
                "error_messages": {
                    "invalid_choice": f"request_type must be one of {', '.join(Task.RequestType.values)}."
                }
            }
        }

        read_only_fields = [
            "user_id",
            "username",
            "timestamp",
            "finished",
            "result_url",
            "starttimestamp",
            "finishtimestamp",
            "error_msg",
            "parent_task_url",
            "previewimage_url",
            "pdfplot_url",
            "queuepos",
            "imagerequest_task_id",
            "imagerequest_url",
            "imagerequest_finished",
            "result_imagestack_url",
            "result_imagezip_url",
            "userqueuedtasks_on_submit",
            "waittime",
            "runtime",
            "attempt_count",
        ]
