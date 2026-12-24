import datetime as dt
import shutil
import typing as t
from pathlib import Path
from typing import override

from django.conf import settings

# the project uses the default user model, and django-stubs types against the concrete class
from django.core.cache import caches
from django.db import models
from django.db import transaction
from django.db.models import Min
from django.db.models.functions import Replace
from django.db.models.functions import Trim
from django.db.models.lookups import Exact
from django.urls import get_script_prefix
from django.urls import reverse
from django.utils import timezone

from atlasserver.forcephot.misc import country_code_to_name
from atlasserver.forcephot.misc import datetime_to_mjd
from atlasserver.forcephot.misc import pdfplot_failed_cachekey
from atlasserver.forcephot.misc import resultplotdatajs_cachekey

if t.TYPE_CHECKING:
    from collections.abc import Collection

    from django.contrib.auth.models import User


def get_mjd_min_default() -> float:
    return round(datetime_to_mjd(dt.datetime.now(dt.UTC) - dt.timedelta(days=30)), 5)


# marks a memoised value that has not been computed yet. None is a meaningful result for every
# value memoised below, so it cannot double as the "not computed" marker.
UNSET: t.Final = object()

# The whitespace a name may be made of and still count as no target. SQL and Python must agree on
# it exactly -- TRIM() strips only spaces where str.strip() strips much more -- or the constraint
# accepts a name the runner reads as absent and dispatches by coordinates the constraint let be
# NULL. Not all of Unicode's whitespace: each character is another nested REPLACE in a stored
# constraint, and what matters is that both sides derive from this one constant.
MPC_NAME_WHITESPACE: t.Final = " \t\n\r\v\f\u00a0"


def _space_normalised(field: str) -> Trim:
    """Return the field with MPC_NAME_WHITESPACE collapsed to spaces and then trimmed."""
    expression: t.Any = field
    for character in MPC_NAME_WHITESPACE:
        if character != " ":
            expression = Replace(expression, models.Value(character), models.Value(" "))

    return Trim(expression)


# "the mpc_name column holds no target", for the check constraint below and for the callers that
# have to draw the same line in a query. Not a bare == "": a name of nothing but whitespace is not
# a target, but it is truthy, so it satisfied the plain test and then reached the runner, which
# interpolates it into ssforce.sh.
#
# Migration 0006 spells this out again rather than importing it: a migration has to keep working
# when the model moves on. The two must stay identical in deconstructed form, or makemigrations
# reads the difference as model drift and asks for another migration.
BLANK_MPC_NAME = models.Q(Exact(_space_normalised("mpc_name"), models.Value("")))


def jobfilename(taskid: int, suffix: str = "") -> str:
    """Return the name every file of a task carries: job, the zero-padded id, and the suffix.

    The one definition of the name, for the model, the task runner and the remote script alike.
    The runner also globs by it when it reclaims the files of a deleted task.
    """
    return f"job{taskid:05d}{suffix}"


class Task(models.Model):
    class RequestType(models.TextChoices):
        FP = "FP", "Forced Photometry Data"
        IMGZIP = "IMGZIP", "Image Zip"
        IMGSTACK = "SSOSTACK", "Solar System object image stack"

    timestamp = models.DateTimeField(default=timezone.now)
    starttimestamp = models.DateTimeField(null=True, blank=True, default=None)
    finishtimestamp = models.DateTimeField(null=True, blank=True, default=None)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE)

    # the task must specify either Minor Planet Center object name (overrides RA and Dec)
    # or RA and Dec in floating-point degrees
    mpc_name = models.CharField(
        null=True,
        blank=True,
        default=None,
        max_length=300,
        verbose_name="Minor Planet Center object name (overrides RA/Dec)",
    )

    ra = models.FloatField(null=True, blank=True, default=None, verbose_name="Right Ascension (degrees)")
    dec = models.FloatField(null=True, blank=True, default=None, verbose_name="Declination (degrees)")

    mjd_min = models.FloatField(null=True, blank=True, default=get_mjd_min_default, verbose_name="MJD min")
    mjd_max = models.FloatField(null=True, blank=True, default=None, verbose_name="MJD max")
    comment = models.CharField(default=None, null=True, blank=True, max_length=300)
    use_reduced = models.BooleanField("Use reduced images instead of difference images", default=False)
    # True after a slot of the task runner took the email of the batch of this task for itself;
    # see taskrunner.main.send_email_if_needed. Two tasks of one batch can finish in two slots at
    # the same time, and only one slot must send the email.
    email_sent = models.BooleanField(default=False, editable=False)
    send_email = models.BooleanField("Email me when completed", default=True)
    from_api = models.BooleanField(default=False)
    country_code = models.CharField(default=None, null=True, blank=True, max_length=2)
    region = models.CharField(default=None, null=True, blank=True, max_length=256)
    error_msg = models.CharField(
        null=True, blank=True, default=None, max_length=512, verbose_name="Error messages during execution"
    )
    is_archived = models.BooleanField(default=False)
    # optional completion callback for API clients, which are not sent result emails and would
    # otherwise have to poll. Validated on submission and again before the request is sent, see
    # atlasserver.forcephot.webhooks.
    callback_url = models.URLField(
        null=True,
        blank=True,
        default=None,
        max_length=500,
        verbose_name="Completion callback URL (API only)",
    )
    radec_epoch_year = models.DecimalField(
        null=True, blank=True, max_digits=7, decimal_places=1, verbose_name="Epoch year"
    )
    propermotion_ra = models.FloatField(null=True, blank=True, verbose_name="Proper motion RA (mas/yr)")
    propermotion_dec = models.FloatField(null=True, blank=True, verbose_name="Proper motion Dec (mas/yr)")
    # How many times the runner has started this task; zero until the first attempt. The timestamps
    # describe only the attempt that produced the result, so this is the one record that a task
    # needed more than one. See taskrunner.main.mark_started.
    attempt_count = models.IntegerField(default=0, verbose_name="Execution attempts")

    queuepos_relative = models.IntegerField(null=True, blank=True, default=None, verbose_name="Queue position")
    # After an attempt that did not finish the task, the task gets no queue position before this
    # time, and thus it cannot start; see forcephot.queue.retry_wait_seconds. The task runner
    # writes the time at the end of each attempt. The value is None for a task with no attempt,
    # for a task in a slot, and for a task whose attempt a stop of the task runner cut.
    retry_after = models.DateTimeField(null=True, blank=True, default=None, editable=False)
    # True from the start of an attempt until the task runner has the record of the end of that
    # attempt; see taskrunner.main.record_attempt_end. The field is in the database because the
    # task runner can stop while an attempt has a slot: the next task runner finds the attempt by
    # this field (taskrunner.main.open_attempts). The finish of a task does not change it.
    attempt_open = models.BooleanField(default=False, editable=False)
    userqueuedtasks_on_submit = models.IntegerField(
        null=True, blank=True, default=None, verbose_name="User queued tasks when submitted", editable=False
    )

    parent_task = models.ForeignKey(
        "self",
        related_name="imagerequest",
        # CASCADE rather than SET_NULL: an image request has no meaning without the task whose
        # results it was made from, so it goes when that goes
        on_delete=models.CASCADE,
        null=True,
        default=None,
        limit_choices_to={"request_type": "FP"},
    )

    request_type = models.CharField(max_length=8, choices=RequestType.choices, default=RequestType.FP)

    task_modified_datetime = models.DateTimeField(auto_now=True)

    id: int
    user_id: int
    parent_task_id: int | None
    # set by prefetch_imagerequests(), or by a caller that knows the answer; see live_imagerequests
    prefetched_imagerequests: list[Task]

    # per-instance memoisation slots, declared as class attributes so that no __init__ override is
    # needed. Model instances do not outlive a request, so a stale entry is not a concern.
    _localresultfile_cache: t.Any = UNSET
    _imagerequest_cache: t.Any = UNSET

    class Meta:
        constraints = [
            # Exactly one of the two forms: an MPC name with no coordinates, or both coordinates
            # with no name. The serializer applies the same rule, but was the only thing that did,
            # so the admin and the shell could create a task the runner would dispatch for nothing.
            # NULL rather than falsiness, because RA 0 / Dec 0 are real coordinates.
            models.CheckConstraint(
                condition=(
                    (models.Q(mpc_name__isnull=False) & ~BLANK_MPC_NAME & models.Q(ra__isnull=True, dec__isnull=True))
                    | (
                        (models.Q(mpc_name__isnull=True) | BLANK_MPC_NAME)
                        & models.Q(ra__isnull=False, dec__isnull=False)
                    )
                ),
                name="task_target_is_mpcname_or_radec",
            ),
            # And mpc_name is never whitespace alone: NULL, "" or a real name. save() normalises,
            # but bulk_create, bulk_update and update() do not go through it, so the guarantee has
            # to live here. It is what lets every reader test the field for truth rather than
            # re-deriving what counts as blank -- which five of them were doing.
            models.CheckConstraint(
                condition=models.Q(mpc_name__isnull=True) | models.Q(mpc_name="") | ~BLANK_MPC_NAME,
                name="task_mpc_name_not_blank",
            ),
        ]
        indexes = [
            # the task list: filter on (is_archived, user), order by (-timestamp, -id)
            models.Index(fields=["is_archived", "user", "-timestamp", "-id"], name="task_userlist_idx"),
            # the task runner's queue scan and the queuepos aggregate: unfinished and not archived,
            # ordered by queue position
            models.Index(fields=["finishtimestamp", "is_archived", "queuepos_relative"], name="task_queue_idx"),
            # Task._imagerequest_task(): the live image request belonging to a parent task
            models.Index(fields=["parent_task", "is_archived", "id"], name="task_imagereq_idx"),
            # the hourly maintenance sweeps, which select by type and finish time
            models.Index(fields=["request_type", "finishtimestamp"], name="task_maint_idx"),
            # the usage statistics views, which window on submission time
            models.Index(fields=["timestamp"], name="task_timestamp_idx"),
        ]

    def __str__(self) -> str:
        """Return a string representation of the task (as seen in the admin panel list of tasks)."""
        user = self.user
        targetstr = " " + self.describe_target()

        status = self.status()

        strtask = (
            f"Task {self.id:d}: {self.timestamp:%Y-%m-%d %H:%M:%S %Z} {user.username} ({user.email})"
            + (f" '{country_code_to_name(self.country_code)}'" if self.country_code else "")
            + f"{' API' if self.from_api else ''} {self.request_type}"
            + targetstr
            + f" {'redimg' if self.use_reduced else 'diffimg'} {status} {' archived' if self.is_archived else ''}"
        )

        # tested against the value rather than against the timestamps it is derived from, so the
        # condition cannot drift from the one inside waittime()/runtime()
        if (waittime := self.waittime()) is not None:
            strtask += f" waittime: {waittime:.0f}s"
        if (runtime := self.runtime()) is not None:
            strtask += f" runtime: {runtime:.0f}s"

        strtask += f" queuedtasks_on_submit: {self.userqueuedtasks_on_submit}"

        return strtask

    @override
    def save(self, *args: t.Any, **kwargs: t.Any) -> None:
        """Normalise mpc_name, then save as usual.

        Whitespace around a name is not part of it, and a name of nothing but whitespace is not a
        name -- the check constraint refuses to store one. Doing it here means readers can test the
        field for truth: it is falsy exactly when the task has no MPC target.

        MPC_NAME_WHITESPACE rather than str.strip(), so this and the constraint agree on the set.
        """
        if self.mpc_name is not None:
            self.mpc_name = self.mpc_name.strip(MPC_NAME_WHITESPACE)

        super().save(*args, **kwargs)

    def status(self) -> str:
        """Return the state of the task in one word: "finished", "running", or "queued".

        The start time does not tell if a task runs. A task keeps the start time of its last
        attempt while it waits for a new attempt; see taskrunner.main.record_attempt_end.

        The marker attempt_open tells that an attempt has no record of its end. A stop of the
        task runner leaves the marker on the tasks in its slots. Thus "running" is also the state
        of such a task until the next task runner makes the record; see
        taskrunner.main.open_attempts.
        """
        if self.finishtimestamp:
            return "finished"
        return "running" if self.attempt_open else "queued"

    def describe_target(self) -> str:
        """Return the target of this task as one short string, for logs and mail.

        One definition, so that the result email and the log describe an MPC task by its name and
        not by its empty coordinate columns.
        """
        if self.mpc_name:
            return f"MPC[{self.mpc_name}]"
        if self.ra is not None and self.dec is not None:
            return f"RA Dec: {self.ra:09.4f} {self.dec:09.4f}"

        # a task with no target at all could be created in the admin panel
        return "RA Dec: (none)"

    def public_url(self) -> str:
        """Return the absolute URL of this task's page, for the runner's mail and callback.

        The runner has no request to build a URL from: SITE_ORIGIN is the authority, and the script
        prefix comes from settings when no request has set one.
        """
        path = reverse("task-detail", args=[self.id])
        if get_script_prefix() == "/":
            path = settings.PATHPREFIX + path

        # development has no origin configured; a wrong host in a development mail is harmless
        return (settings.SITE_ORIGIN or "http://localhost:8000") + path

    def localresultfileprefix(self, use_parent: bool = False) -> str:
        """Return the relative path prefix for the job (no file extension)."""
        # the id column, so that a child answers without loading its parent row
        int_id = self.parent_task_id if use_parent and self.parent_task_id else self.id
        return f"results/{jobfilename(int_id)}"

    def localresultfile(self) -> str | None:
        """Return the relative path to the FP data file if the job is finished, and the file exists.

        The answer is memoised on the instance: serialising one task asks for it twice (once for
        the result URL and once for the PDF plot URL), and each miss costs a filesystem stat.
        """
        if self._localresultfile_cache is UNSET:
            resultfile = None
            if self.finishtimestamp:
                relpath = f"{self.localresultfileprefix()}.txt"
                if Path(settings.STATIC_ROOT, relpath).exists():
                    resultfile = relpath
            self._localresultfile_cache = resultfile

        return self._localresultfile_cache

    @property
    def localresultpreviewimagefile(self) -> str | None:
        """Return the relative path to the preview image if it exists, otherwise None.

        An image request shares its parent's preview. An archived parent is refused here, because
        the views filter on the id they were asked for, and a live request's id reached its image.
        """
        if self.finishtimestamp and not (self.parent_task is not None and self.parent_task.is_archived):
            imagefile = f"{self.localresultfileprefix(use_parent=True)}.jpg"
            if Path(settings.STATIC_ROOT, imagefile).exists():
                return imagefile

        return None

    @property
    def localresultimagezipfile(self) -> Path | None:
        """Return the relative path to this image request's zip if it exists, otherwise None.

        Named for this task; the parent's name is tried second, for a request from before that rule.
        """
        for prefix in (self.localresultfileprefix(), self.localresultfileprefix(use_parent=True)):
            imagezipfile = Path(f"{prefix}.zip")
            if Path(settings.STATIC_ROOT, imagezipfile).exists():
                return imagezipfile

        return None

    def inputfile(self) -> Path:
        """Return the private path of this image request's input: a copy of the parent's data file.

        Outside STATIC_ROOT, which the web server serves without Django. The runner reads this
        copy, so the parent's own file can go with the parent.
        """
        return Path(settings.TASK_INPUTS_DIR, jobfilename(self.id, ".txt"))

    def copy_parent_datafile(self) -> bool:
        """Copy the parent's data file to this image request's input path. Return whether it existed.

        Called once the row has an id. A parent with no data file cannot have images fetched for
        it; the runner reports that when it dispatches the request, so nothing is raised here.
        """
        if self.parent_task is None or not (source := self.parent_task.localresultfile()):
            return False

        target = self.inputfile()
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            shutil.copyfile(Path(settings.STATIC_ROOT, source), target)
        except FileNotFoundError:
            # gone between the existence check in localresultfile() and here; the caller holds
            # the parent's row lock, so only the maintenance sweep can do that
            return False

        return True

    @property
    def localresultimagestackfile(self) -> Path | None:
        """Return the full local path to the image stack FITS file if it exists, otherwise None."""
        imagstackfile = Path(f"{self.localresultfileprefix()}.fits")
        return imagstackfile if Path(settings.STATIC_ROOT, imagstackfile).exists() else None

    def live_imagerequests(self) -> list[Task]:
        """Return the image requests of this task that are not archived, oldest first.

        Answered from the prefetch when the caller made one (see prefetch_imagerequests), so a page
        or a maintenance batch costs one query for all of its tasks rather than one each. Memoised
        otherwise: one serialisation asks three times, and delete_result_files asks again.

        Ordered by id, so that every caller agrees on which request is the first one. A parent can
        carry more than one live image request, for example from a double-clicked button.
        """
        prefetched = getattr(self, "prefetched_imagerequests", None)
        if prefetched is not None:
            return list(prefetched)

        if self._imagerequest_cache is UNSET:
            self._imagerequest_cache = list(Task.live().filter(parent_task_id=self.id).order_by("id"))

        return self._imagerequest_cache

    def _imagerequest_task(self) -> Task | None:
        """Return the image request that this task reports, or None if it has none.

        A request that finished with an error has no images, and nothing runs for it. Thus it does
        not count here, and the user can request the images again. Its own row shows the error.
        """
        return next((child for child in self.live_imagerequests() if not (child.finished() and child.error_msg)), None)

    @property
    def imagerequest_task_id(self) -> int | None:
        """Return the image request task id associated with this forced photometry task, or None."""
        imagerequest = self._imagerequest_task()
        return imagerequest.id if imagerequest is not None else None

    @property
    def imagerequest_finished(self) -> bool | None:
        """Return whether this task's image request has finished, or None if it has none."""
        imagerequest = self._imagerequest_task()
        return bool(imagerequest.finishtimestamp) if imagerequest is not None else None

    @staticmethod
    def live() -> models.QuerySet[Task]:
        """Return the tasks that have not been archived: everything a reader may still be shown.

        delete() archives a finished task instead of removing it, so archived means the owner
        deleted it. One definition, so that no reader serves what the owner asked to have removed.
        """
        return Task.objects.filter(is_archived=False)

    @staticmethod
    def queued() -> models.QuerySet[Task]:
        """Return the tasks that are waiting or running: the unfinished tasks that a reader may be shown.

        One definition, because both ends of the range are read together -- Task.queuepos subtracts
        the minimum while forcephot.queue assigns from the maximum -- and the task runner scans the
        same set. Changing what counts as queued in one place only would give a submitted task a
        position measured against a differently scoped baseline.

        Only a task that waits has a queue position. A task in a slot of the task runner has none;
        see forcephot.queue.calculate_queue_positions.
        """
        return Task.live().filter(finishtimestamp__isnull=True)

    @staticmethod
    def min_queuepos_relative() -> int:
        """Return the lowest queue position currently assigned, or 0 if the queue is empty.

        The positions do not start at 0. A task loses its position at its start, and the queue
        order keeps the positions of the other tasks; see forcephot.queue.calculate_queue_positions.
        The position of a task minus this value is the number of tasks that are before it in the
        queue order.

        This does not depend on any particular task, so a caller serialising many tasks should call
        it once rather than once per task (see ForcePhotTaskSerializer.min_queuepos_relative).
        """
        minqueuepos = Task.queued().aggregate(Min("queuepos_relative"))["queuepos_relative__min"]

        return 0 if minqueuepos is None else int(minqueuepos)

    def queuepos_from(self, minqueuepos: int) -> int | None:
        """Return the position in the queue, counted from the given front of the global queue.

        None for a task that is not queued. The one definition of the position: the serializer
        passes the front it has aggregated once for the whole page, and queuepos below aggregates
        it for one task.
        """
        if self.finishtimestamp or self.queuepos_relative is None:
            return None

        # Not below zero. The caller reads the front and the row in two statements, and each
        # statement sees the newest commit. A renumbering between them makes the front larger
        # than the position of this row.
        return max(0, self.queuepos_relative - minqueuepos)

    @property
    def queuepos(self) -> int | None:
        return self.queuepos_from(Task.min_queuepos_relative())

    def is_owned_by(self, user: t.Any) -> bool:
        """Return whether this user may act on the task: its owner, or any staff member.

        One definition for the permission class, the image request view and the serializer. The
        user is Any because the type checkers disagree about where is_staff is declared.
        """
        return bool(
            user is not None
            and getattr(user, "is_authenticated", False)
            and (getattr(user, "is_staff", False) or self.user_id == user.pk)
        )

    def finished(self) -> bool:
        return bool(self.finishtimestamp)

    # None rather than a float sentinel for "not applicable yet", so a caller that forgets to check
    # gets a TypeError rather than a number that quietly propagates. It also crosses the API
    # boundary: NaN is not part of JSON, and the renderer emits it as a bare token that JSON.parse
    # rejects, so one unstarted task would fail a whole response.
    def waittime(self) -> float | None:
        """Return how long the task waited before starting, or None if it has not started."""
        if self.starttimestamp and self.timestamp:
            # Floored at zero, but only across the sub-second gap the runner's own rounding opens:
            # it writes starttimestamp truncated to the whole second while timestamp keeps its
            # microseconds, so a task dispatched the moment it arrives computes a small negative.
            # Anything below that is clock skew between the two hosts and is left visible rather
            # than flattened into a plausible-looking zero.
            waited = (self.starttimestamp - self.timestamp).total_seconds()
            return 0.0 if -1.0 < waited < 0.0 else waited

        return None

    def runtime(self) -> float | None:
        """Return how long the task took to run, or None if it has not finished running."""
        if self.finishtimestamp and self.starttimestamp:
            return (self.finishtimestamp - self.starttimestamp).total_seconds()

        return None

    @property
    def username(self) -> str:
        return self.user.username

    @staticmethod
    def prefetch_imagerequests() -> models.Prefetch[str, models.QuerySet[Task, Task]]:
        """Return the prefetch that lets live_imagerequests() answer without a query per task."""
        return models.Prefetch(
            "imagerequest",
            queryset=Task.live().order_by("id"),
            to_attr="prefetched_imagerequests",
        )

    def create_imagerequest(self, user: User, *, from_api: bool, **fields: t.Any) -> Task | None:
        """Save an image request for this task, with its own copy of the data file; None without one.

        The row is saved before the copy, because the copy is named for its id. A parent with no
        data file cannot have images fetched, so the caller's transaction decides whether the row
        stays. `fields` are set on the child before it is saved, such as the client location.
        """
        # here rather than at the top: queue imports this module
        from atlasserver.forcephot.queue import next_queuepos_relative

        child = self.new_imagerequest(user=user, from_api=from_api)
        for field, value in fields.items():
            setattr(child, field, value)
        child.queuepos_relative = next_queuepos_relative()
        child.save()

        return child if child.copy_parent_datafile() else None

    def new_imagerequest(self, user: User, *, from_api: bool) -> Task:
        """Return an unsaved IMGZIP task that retrieves the images behind this finished FP task.

        Here rather than in the view, so that the decision of which fields a child inherits sits
        next to the field declarations it reads. The fields are named one by one, and anything not
        named is left at the model default on purpose: a field that carried over by default, such
        as callback_url, would fire the parent submitter's webhook for a task they never created.
        """
        return Task(
            user=user,
            parent_task_id=self.id,
            request_type=Task.RequestType.IMGZIP,
            timestamp=dt.datetime.now(dt.UTC).replace(microsecond=0),
            # the images to fetch are the observations the parent reported, so the image request
            # describes the same target over the same window
            mpc_name=self.mpc_name,
            ra=self.ra,
            dec=self.dec,
            mjd_min=self.mjd_min,
            mjd_max=self.mjd_max,
            radec_epoch_year=self.radec_epoch_year,
            propermotion_ra=self.propermotion_ra,
            propermotion_dec=self.propermotion_dec,
            # decides which image directory the remote script reads, so it has to match
            use_reduced=self.use_reduced,
            comment=self.comment,
            # the origin of this request, not of the parent: the caller knows which authenticator
            # accepted the request. from_api selects the maintenance sweep that collects the row
            # (31 days for API tasks, 183 otherwise); send_email=False below already stops the
            # result email that from_api would otherwise suppress
            from_api=from_api,
            send_email=False,
            # the parent's location, kept when the caller cannot place the new request itself
            country_code=self.country_code,
            region=self.region,
        )

    def _unlink_results(self, extensions: t.Iterable[str]) -> None:
        """Remove these result files of this task, whether or not they are on disk."""
        for ext in extensions:
            Path(settings.STATIC_ROOT, self.localresultfileprefix() + ext).unlink(missing_ok=True)

    def delete_result_files(self, *, going: Collection[int] = ()) -> None:
        """Delete the result files of this task. Every file belongs to one task.

        An image request works from its own copy of the data file and writes a zip named for
        itself; a zip named for the parent, from before that rule, goes with the last live request
        served from it. `going` names the rows a maintenance batch removes together with this one:
        they are still live while the batch runs, so a rule about the live rows leaves them out.
        """
        if self.request_type == "IMGZIP":
            self._unlink_results([".zip"])
            self.inputfile().unlink(missing_ok=True)

            # A zip written under the parent's name, from before an image request had its own.
            # Reclaimed here once no other live image request of the parent is still served from
            # it -- a row without a zip of its own is. Otherwise it would stay at its static path
            # until the parent went. One query, and only while such a file exists; the parent row
            # itself is not loaded, so a maintenance batch stays at its fixed query count.
            legacyzip = Path(f"{self.localresultfileprefix(use_parent=True)}.zip")
            if self.parent_task_id is not None and Path(settings.STATIC_ROOT, legacyzip).exists():
                siblings = (
                    Task.live().filter(parent_task_id=self.parent_task_id).exclude(id=self.id).exclude(id__in=going)
                )
                still_served = any(
                    not Path(settings.STATIC_ROOT, f"{sibling.localresultfileprefix()}.zip").exists()
                    for sibling in siblings
                )
                if not still_served:
                    Path(settings.STATIC_ROOT, legacyzip).unlink(missing_ok=True)
        else:
            # An image request from before requests had their own copy of the data file reads the
            # parent's file when the runner dispatches it. One that is still to run gets its copy
            # now, before the file goes, so that the dispatch does not fail for want of a file the
            # parent had. Rows that go with this one need nothing. The requests come from the
            # prefetch in a maintenance batch and from one query otherwise.
            if self.request_type == "FP" and (source := self.localresultfile()):
                for child in self.live_imagerequests():
                    if child.id in going or child.finished() or child.inputfile().exists():
                        continue
                    target = child.inputfile()
                    target.parent.mkdir(parents=True, exist_ok=True)
                    shutil.copyfile(Path(settings.STATIC_ROOT, source), target)

            # The .jpg and the .txt go with the row too. localresultpreviewimagefile refuses an
            # archived parent, so nothing renders the preview once this row is archived, and each
            # image request holds its own copy of the data file. The web server serves results
            # from STATIC_URL without Django, so a file kept past its row would stay readable by
            # every link that was published before.
            self._unlink_results([".pdf", ".fits", ".jpg", ".txt", ".zip"])

    def forget_derived_cache(self) -> None:
        """Drop the cached plot data generated from this task's result file, and the record of a failed PDF render."""
        caches["taskderived"].delete_many([resultplotdatajs_cachekey(self.id), pdfplot_failed_cachekey(self.id)])

    # returns None rather than Model.delete's (count, per-type counts): a finished task is archived
    # instead of deleted, so there is no honest count to report for that branch
    def delete(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self, using: str | None = None, keep_parents: bool = False
    ) -> None:
        with transaction.atomic(using=using):
            # This row locked first, before any file goes. RequestImages holds the same lock on
            # a parent while it copies the parent's data file for a new image request, so that
            # copy is complete, or not started, by the time the file is reclaimed here.
            #
            # The lock also reads the marker of an attempt, its start time, and the finish time.
            # The instance can be older than the start of the attempt or the finish. A task that
            # finished after the read of the instance is archived below, as each finished task.
            openattempt: tuple[bool, dt.datetime | None] | None = None
            locked: tuple[bool, dt.datetime | None, dt.datetime | None] | None = None
            if self.pk is not None:
                locked = (
                    Task.objects.select_for_update()
                    .filter(pk=self.pk)
                    .values_list("attempt_open", "starttimestamp", "finishtimestamp")
                    .first()
                )
                if locked is not None:
                    openattempt = locked[:2]
                    if locked[2] is not None and not self.finished():
                        self.finishtimestamp = locked[2]
                        self._localresultfile_cache = UNSET

            # cleanup associated files when removing a task object from the database
            self.delete_result_files()

            # keep finished jobs in the database but mark them as archived and hide them from the
            # website
            if self.finished():
                self.is_archived = True
                # There is no row if the maintenance deleted it before the lock. The task is then
                # gone, as the caller wants, and a save raises an error.
                if locked is not None:
                    # only the one column changed, so there is no reason to rewrite every other one
                    self.save(update_fields=["is_archived", "task_modified_datetime"])
                self.forget_derived_cache()
            else:
                # The marker of the attempt goes with the row. A task runner that is stopped
                # cannot record the end of the attempt, and the next task runner finds no
                # marker. This row keeps the attempt for that task runner.
                if openattempt is not None and openattempt[0]:
                    DeletedTaskAttempt.objects.update_or_create(
                        taskid=self.pk, defaults={"user_id": self.user_id, "started": openattempt[1]}
                    )
                super().delete(using=using, keep_parents=keep_parents)


class DeletedTaskAttempt(models.Model):
    """An attempt whose task was deleted before the task runner recorded the end of the attempt.

    The marker Task.attempt_open goes away with the row of the task. While the task runner runs,
    its main loop records the end of the attempt with no row of the task; see
    taskrunner.main.record_attempt_end. A task runner that is stopped makes no record. The next
    task runner reads these rows at its start, and it records the usage of each attempt; see
    taskrunner.main.open_attempts.

    Task.delete writes the row in the transaction that deletes the task. The record of the end
    of the attempt deletes the row.
    """

    # the id that the task had. This is not a foreign key, because the row of the task is gone.
    taskid = models.BigIntegerField(primary_key=True)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="deletedtaskattempts")
    # the start of the attempt, as Task.starttimestamp had it
    started = models.DateTimeField(null=True)

    user_id: int

    def __str__(self) -> str:
        """Return a description for the admin and the shell."""
        return f"task {self.taskid} of user {self.user_id}, started {self.started}"


class UsageDay(models.Model):
    """The run time that the tasks of one user had in the slots of the task runner in one day.

    The queue order gives each user a fair share of the run time, and it reads the usage of a user
    from these rows; see forcephot.queue.calculate_queue_positions. The task runner adds to the
    row of the day at the end of each attempt (forcephot.queue.charge_usage).

    A table of its own, and not a sum of the rows of Task, for two reasons. The first reason is that
    a row of Task goes away. A user can delete a task that waits or runs. The maintenance of the
    task runner deletes old rows, the rows of API tasks first. The second reason is that a row of
    Task holds only the last attempt.
    A sum of the rows of Task is thus too low for the users with the most tasks.

    One row for each day, and not one row for each attempt: the queue order reads all the rows at
    each renumbering.
    """

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="usagedays")
    # the day in UTC in which the attempts ended
    day = models.DateField()
    # the sum of the run times of the attempts, in seconds
    seconds = models.FloatField(default=0.0)
    # the number of the attempts
    tasks = models.IntegerField(default=0)

    user_id: int

    class Meta:
        constraints = [models.UniqueConstraint(fields=["user", "day"], name="usageday_user_day_unique")]
        indexes = [models.Index(fields=["day"], name="usageday_day_idx")]

    def __str__(self) -> str:
        """Return a description for the admin and the shell."""
        return f"{self.user_id} {self.day}: {self.seconds:.0f} s in {self.tasks} attempts"


class PendingEmailVerification(models.Model):
    """Marks an account that registered and has not yet proved its address.

    This exists because "inactive" alone cannot say why. Unchecking is_active is equally how an
    administrator disables an account -- Django's own help text recommends it in place of deleting
    -- so a resend path that treats every inactive account as unverified hands a disabled one a way
    back in. A null last_login cannot answer it either: an account can be disabled before it ever
    logs in, or only ever use an API token.

    A table this project owns, rather than a column on auth_user: the user model is
    django.contrib.auth's and adding to it means either a custom user model or a sidecar column
    Django cannot query through. A row here is created with the account and deleted the moment the
    address is confirmed, so its presence is the whole state -- and existing accounts have no row,
    which is correct, because none of them came from the verification flow.
    """

    user = models.OneToOneField(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="pending_verification")
    created = models.DateTimeField(default=timezone.now)

    def __str__(self) -> str:
        """Return a description for the admin changelist."""
        return f"awaiting verification since {self.created:%Y-%m-%d}: {self.user}"
