import ast
import base64
import contextlib
import datetime as dt
import fcntl
import hashlib
import importlib
import io
import ipaddress
import itertools
import json
import os
import re
import shutil
import signal
import smtplib
import socket
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import typing as t
import unittest
import urllib.error
import urllib.parse
from multiprocessing import Process
from pathlib import Path
from unittest import mock
from unittest import skipUnless

import psutil
import pycountry
from django.apps import apps as django_apps
from django.conf import settings
from django.contrib import admin

# the project uses the default user model, and the concrete class is needed for typing
from django.contrib.admin.models import CHANGE
from django.contrib.admin.models import LogEntry
from django.contrib.auth.hashers import PBKDF2PasswordHasher
from django.contrib.auth.models import Group
from django.contrib.auth.models import Permission
from django.contrib.auth.models import User
from django.core import mail as django_mail
from django.core.cache import caches
from django.core.cache.backends.filebased import FileBasedCache
from django.core.cache.backends.locmem import LocMemCache
from django.db import connection
from django.db import IntegrityError
from django.db import models
from django.db import OperationalError
from django.db.migrations import RunPython
from django.test import Client
from django.test import modify_settings
from django.test import override_settings
from django.test import RequestFactory
from django.test import SimpleTestCase
from django.test import TestCase
from django.test import TransactionTestCase
from django.test.client import MULTIPART_CONTENT
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.urls import reverse
from django.utils import formats
from django.utils import timezone
from rest_framework.authtoken.models import Token
from rest_framework.request import Request
from rest_framework.serializers import ValidationError

from atlasserver import atlastaskrunner
from atlasserver import errorreports
from atlasserver.errorreports import ErrorMailHandler
from atlasserver.forcephot import admin as forcephotadmin
from atlasserver.forcephot import locks
from atlasserver.forcephot import misc
from atlasserver.forcephot import netaddr
from atlasserver.forcephot import queue as taskqueue
from atlasserver.forcephot import throttles
from atlasserver.forcephot import verification
from atlasserver.forcephot import views
from atlasserver.forcephot import webhooks
from atlasserver.forcephot.admin import LAST_TASKS_COUNT
from atlasserver.forcephot.admin import LONG_TEXT_STYLE
from atlasserver.forcephot.admin import TASK_LOCATIONS_COUNT
from atlasserver.forcephot.context_processors import queued_task_count
from atlasserver.forcephot.misc import splitradeclist
from atlasserver.forcephot.models import DeletedTaskAttempt
from atlasserver.forcephot.models import PendingEmailVerification
from atlasserver.forcephot.models import Task
from atlasserver.forcephot.models import UsageDay
from atlasserver.forcephot.queue import calculate_queue_positions
from atlasserver.forcephot.serializers import ForcePhotTaskSerializer
from atlasserver.forcephot.serializers import is_finite_float
from atlasserver.forcephot.throttles import ForcedPhotRateThrottle
from atlasserver.forcephot.views import _usage_arm_ticks
from atlasserver.forcephot.views import geoip_reader
from atlasserver.forcephot.views import geoip_reader_forget
from atlasserver.forcephot.webhooks import CallbackUrlError
from atlasserver.forcephot.webhooks import send_task_callback
from atlasserver.forcephot.webhooks import validate_callback_url
from atlasserver.taskrunner import main as taskrunner_main
from atlasserver.taskrunner import status as runnerstatus


class TaskQueueTests(TestCase):
    def setUp(self) -> None:
        self.users = [
            User.objects.create_user(username=f"user{i}", email=f"user{i}@example.com", password=None) for i in range(3)
        ]

    def test_queue_positions_are_round_robin(self) -> None:
        for user in self.users:
            for _ in range(3):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        calculate_queue_positions()

        queued = list(Task.objects.filter(finishtimestamp__isnull=True).order_by("queuepos_relative"))
        positions = [task.queuepos_relative for task in queued]
        assert positions == list(range(9)), positions

        # each pass of three consecutive positions must contain exactly one task per user
        userids = {user.pk for user in self.users}
        for passtasks in itertools.batched(queued, 3, strict=True):
            assert {task.user_id for task in passtasks} == userids


class HighPriorityQueueTests(TestCase):
    """The tasks of the members of the high priority group have the first queue positions."""

    def setUp(self) -> None:
        self.public_low, self.member, self.public_high = (
            FairShareQueueTests.old_user(name) for name in ("publiclow", "member", "publichigh")
        )
        # get_or_create: the flush of a TransactionTestCase deletes the row that the migration made
        self.group = Group.objects.get_or_create(name=taskqueue.HIGH_PRIORITY_GROUP)[0]
        self.member.groups.add(self.group)

    def queue_order(self) -> list[int]:
        """Renumber the queue, and return the user ids of the tasks that wait, in queue order."""
        calculate_queue_positions()
        return [
            task.user_id for task in Task.queued().filter(queuepos_relative__isnull=False).order_by("queuepos_relative")
        ]

    def test_the_tasks_of_a_member_are_before_the_tasks_of_the_other_users(self) -> None:
        for user in (self.public_low, self.public_high, self.member):
            for _ in range(2):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        order = self.queue_order()

        public = [self.public_low.pk, self.public_high.pk]
        assert order == [self.member.pk, self.member.pk, *public, *public], order
        positions = list(Task.queued().order_by("queuepos_relative").values_list("queuepos_relative", flat=True))
        assert positions == list(range(6)), positions

    def test_two_members_take_turns(self) -> None:
        member2 = User.objects.create_user(username="member2", email="member2@example.com", password=None)
        member2.groups.add(self.group)
        for user in (self.member, member2, self.public_low):
            for _ in range(2):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        order = self.queue_order()

        members = [self.member.pk, member2.pk]
        assert order == [*members, *members, self.public_low.pk, self.public_low.pk], order

    def test_a_member_with_much_usage_is_before_the_other_users(self) -> None:
        member2 = FairShareQueueTests.old_user("member2")
        member2.groups.add(self.group)
        FairShareQueueTests.add_usage(self.member, hours=100)
        for user in (self.member, self.public_low, member2):
            for _ in range(2):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        order = self.queue_order()

        # the member with less usage is before the member with more usage
        assert order == [member2.pk] * 2 + [self.member.pk] * 2 + [self.public_low.pk] * 2, order

    def test_a_user_who_leaves_the_group_has_no_priority(self) -> None:
        for user in (self.public_low, self.member, self.public_high):
            Task.objects.create(user=user, ra=10.0, dec=20.0)
        assert self.queue_order()[0] == self.member.pk

        self.member.groups.remove(self.group)

        assert self.queue_order() == [self.public_low.pk, self.member.pk, self.public_high.pk]

    def test_no_user_has_priority_when_the_group_does_not_exist(self) -> None:
        for user in (self.public_low, self.member, self.public_high):
            Task.objects.create(user=user, ra=10.0, dec=20.0)
        self.group.delete()

        assert taskqueue.priority_userids() == set()
        assert self.queue_order() == [self.public_low.pk, self.member.pk, self.public_high.pk]

    def test_the_task_runner_starts_the_task_of_a_member_first(self) -> None:
        publictask = Task.objects.create(user=self.public_low, ra=10.0, dec=20.0, queuepos_relative=0)
        membertask = Task.objects.create(user=self.member, ra=10.0, dec=20.0, queuepos_relative=1)
        assert taskrunner_main.next_task([], []) == publictask, "the position at submission is the end of the queue"

        calculate_queue_positions()

        assert taskrunner_main.next_task([], []) == membertask

    def test_a_member_with_the_maximum_number_of_slots_waits_for_the_other_users(self) -> None:
        publictask = Task.objects.create(user=self.public_low, ra=10.0, dec=20.0)
        membertasks = [Task.objects.create(user=self.member, ra=10.0, dec=20.0) for _ in range(4)]
        calculate_queue_positions()

        with mock.patch.object(runnerstatus, "MAX_USER_SLOTS", 2):
            inslots = [membertasks[0].pk]
            assert taskrunner_main.next_task(inslots, [self.member.pk]) == membertasks[1]
            inslots = [membertasks[0].pk, membertasks[1].pk]
            assert taskrunner_main.next_task(inslots, [self.member.pk] * 2) == publictask
            # no other task waits, and thus the member gets a slot above the maximum
            running = [self.member.pk] * 2 + [self.public_low.pk]
            assert taskrunner_main.next_task([*inslots, publictask.pk], running) == membertasks[2]

    def queuepositions(self, user: User) -> dict[str, t.Any]:
        self.client.force_login(user)
        return self.client.get(reverse("queuepositions")).json()

    def test_the_queue_positions_count_the_tasks_of_the_members(self) -> None:
        for _ in range(5):
            Task.objects.create(user=self.member, ra=10.0, dec=20.0)
        Task.objects.create(user=self.public_low, ra=10.0, dec=20.0)
        publictask = Task.objects.create(user=self.public_high, ra=10.0, dec=20.0)
        calculate_queue_positions()

        answer = self.queuepositions(self.public_high)

        # the 5 tasks of the member and the task of public_low start before this task
        assert answer["queuepositions"] == {str(publictask.pk): 6}, answer
        # the position is the full answer: it has no start of a tier that a reader must subtract
        assert "tierstart" not in answer
        assert "prioritytier" not in answer

    def test_the_status_file_gives_the_maximum_number_of_slots_of_one_user(self) -> None:
        Task.objects.create(user=self.member, ra=10.0, dec=20.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(procs_taskids={}, numslots=runnerstatus.NUMSLOTS)
                status = json.loads(statuspath.read_text(encoding="utf-8"))
                assert status["max_user_slots"] == runnerstatus.MAX_USER_SLOTS, status
                answer = self.client.get(reverse("taskrunnerstatus")).json()
                assert answer["max_user_slots"] == runnerstatus.MAX_USER_SLOTS


class FairShareQueueTests(TestCase):
    """The queue order gives each user a fair share of the run time: the user with the least usage is first."""

    # the expected run time of a task in these tests, which have too few finished tasks for a mean
    COST = taskqueue.DEFAULT_TASK_SECONDS

    def setUp(self) -> None:
        # the user with the most usage has the lowest id and submits first, and thus the ids and
        # the submission times do not give the order that the tests expect
        self.heavy, self.light, self.light2 = (self.old_user(name) for name in ("heavy", "light", "light2"))

    @staticmethod
    def old_user(name: str) -> User:
        """Create a user whose account is not a new account for the queue order."""
        joined = timezone.now() - dt.timedelta(days=taskqueue.NEW_ACCOUNT_DAYS + 30)
        return User.objects.create_user(username=name, email=f"{name}@example.com", password=None, date_joined=joined)

    @staticmethod
    def add_usage(user: User, hours: float, *, days_ago: float = 0.0) -> None:
        """Add one attempt of the user that ran for this number of hours and ended this number of days ago."""
        taskqueue.charge_usage(user.pk, hours * 3600, when=timezone.now() - dt.timedelta(days=days_ago))

    @staticmethod
    def add_queued(user: User, count: int) -> list[Task]:
        return [Task.objects.create(user=user, ra=10.0, dec=20.0) for _ in range(count)]

    @staticmethod
    def waiting() -> list[Task]:
        """Return the tasks that have a queue position, in queue order."""
        return list(Task.queued().filter(queuepos_relative__isnull=False).order_by("queuepos_relative"))

    def queue_order(self, **kwargs: t.Any) -> list[int]:
        """Renumber the queue, and return the user ids of the tasks that wait, in queue order."""
        calculate_queue_positions(**kwargs)
        return [task.user_id for task in self.waiting()]

    def test_each_attempt_adds_to_the_usage_record_of_its_day(self) -> None:
        now = timezone.now()
        taskqueue.charge_usage(self.heavy.pk, 1800, when=now)
        taskqueue.charge_usage(self.heavy.pk, 3600, when=now)
        taskqueue.charge_usage(self.heavy.pk, 600, when=now - dt.timedelta(days=1))
        taskqueue.charge_usage(self.light.pk, 900, when=now)
        # a queued task and a task in a slot have no usage record
        self.add_queued(self.light2, 1)
        Task.objects.create(user=self.light2, ra=10.0, dec=20.0, starttimestamp=now)

        records = sorted(UsageDay.objects.values_list("user_id", "day", "seconds", "tasks"))

        today = now.astimezone(dt.UTC).date()
        assert records == [
            (self.heavy.pk, today - dt.timedelta(days=1), 600.0, 1),
            (self.heavy.pk, today, 5400.0, 2),
            (self.light.pk, today, 900.0, 1),
        ], records
        usage = taskqueue.usage_by_user()
        assert set(usage) == {self.heavy.pk, self.light.pk}, usage
        assert taskqueue.user_usage_seconds(self.light.pk) == 900.0
        assert taskqueue.user_usage_seconds(self.light2.pk) == 0.0

    def test_older_run_time_counts_less(self) -> None:
        halflife = taskqueue.USAGE_HALF_LIFE_DAYS
        self.add_usage(self.heavy, hours=1, days_ago=halflife)
        self.add_usage(self.light, hours=1, days_ago=2 * halflife)
        self.add_usage(self.light2, hours=1)
        # the usage does not include a record that is older than the records that the maintenance keeps
        self.add_usage(self.light2, hours=100, days_ago=taskqueue.USAGE_RETENTION_DAYS + 1)

        usage = taskqueue.usage_by_user()

        assert abs(usage[self.heavy.pk].seconds - 1800) < 1e-6, usage
        assert abs(usage[self.heavy.pk].tasks - 0.5) < 1e-9, usage
        assert abs(usage[self.light.pk].seconds - 900) < 1e-6, usage
        assert abs(usage[self.light2.pk].seconds - 3600) < 1e-6, usage

    def test_the_usage_of_a_day_has_one_weight_for_the_full_day(self) -> None:
        self.add_usage(self.heavy, hours=1, days_ago=1)
        midnight = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(0), tzinfo=dt.UTC)
        weight = 0.5 ** (1 / taskqueue.USAGE_HALF_LIFE_DAYS)

        # one usage record made 1 day before each of these times: the weight is the same at the
        # start and at the end of a day
        for hours in (0, 12, 23.9):
            UsageDay.objects.all().delete()
            now = midnight + dt.timedelta(hours=hours)
            taskqueue.charge_usage(self.heavy.pk, 3600, when=now - dt.timedelta(days=1))
            with mock.patch.object(taskqueue, "utcnow", return_value=now):
                assert abs(taskqueue.user_usage_seconds(self.heavy.pk) - 3600 * weight) < 1e-6, hours

    def test_the_maintenance_deletes_the_usage_records_that_the_usage_does_not_include(self) -> None:
        self.add_usage(self.heavy, hours=1, days_ago=taskqueue.USAGE_RETENTION_DAYS - 1)
        self.add_usage(self.heavy, hours=1, days_ago=taskqueue.USAGE_RETENTION_DAYS + 1)
        self.add_usage(self.light, hours=1, days_ago=taskqueue.USAGE_RETENTION_DAYS + 20)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(taskrunner_main, "log_general") as log,
            mock.patch.object(taskrunner_main, "remove_old_remote_files"),
        ):
            taskrunner_main.do_maintenance()

        assert list(UsageDay.objects.values_list("user_id", flat=True)) == [self.heavy.pk]
        assert any("Removed 2 usage records" in str(call) for call in log.call_args_list), log.call_args_list

    def test_a_task_of_an_inactive_account_has_no_position_and_cannot_start(self) -> None:
        self.add_usage(self.heavy, hours=5)
        first = self.add_queued(self.light, 2)
        second = self.add_queued(self.heavy, 2)
        calculate_queue_positions()
        assert taskrunner_main.next_task([], []) == first[0]

        User.objects.filter(pk=self.light.pk).update(is_active=False)
        calculate_queue_positions()

        assert [task.pk for task in self.waiting()] == [task.pk for task in second]
        assert taskrunner_main.next_task([], []) == second[0]
        # also when the other user has the maximum number of slots: no other task can start
        slots = [self.heavy.pk] * runnerstatus.MAX_USER_SLOTS
        assert taskrunner_main.next_task([], slots) == second[0]

        # an account that is active again gets its positions at the next renumbering
        User.objects.filter(pk=self.light.pk).update(is_active=True)
        calculate_queue_positions()
        assert taskrunner_main.next_task([], []) == first[0]

    def test_the_maintenance_deletes_the_unfinished_tasks_of_an_inactive_account(self) -> None:
        waiting = self.add_queued(self.light, 2)
        inslot = self.add_queued(self.light, 1)[0]
        finished = Task.objects.create(
            user=self.light, ra=10.0, dec=20.0, starttimestamp=timezone.now(), finishtimestamp=timezone.now()
        )
        other = self.add_queued(self.heavy, 1)[0]
        calculate_queue_positions()
        messages: list[str] = []
        beats: list[int] = []
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(taskrunner_main, "log_general"),
        ):
            taskrunner_main.mark_started(inslot)
            # each account is active: the maintenance deletes no task
            assert taskrunner_main.remove_tasks_of_inactive_users(logfunc=messages.append) == 0
            assert not messages

            User.objects.filter(pk=self.light.pk).update(is_active=False)
            generation = taskqueue.recalc_generation()
            removed = taskrunner_main.remove_tasks_of_inactive_users(
                logfunc=messages.append, heartbeat=lambda: beats.append(1)
            )

        assert removed == 3, removed
        left = set(Task.objects.values_list("pk", flat=True))
        assert left == {finished.pk, other.pk}, (left, [task.pk for task in waiting])
        assert not Task.objects.get(pk=finished.pk).is_archived, "a finished task of the account stays as it is"
        assert User.objects.filter(pk=self.light.pk).exists(), "the account stays"
        assert taskqueue.recalc_generation() != generation, "the queue needs new positions"
        assert messages == [
            "Unfinished tasks of inactive accounts: 3. The maintenance deletes them now.",
            "  The maintenance deleted 3 of them.",
        ], messages

    def test_the_maintenance_keeps_the_tasks_of_an_account_that_is_active_again(self) -> None:
        tasks = self.add_queued(self.light, 3)
        User.objects.filter(pk=self.light.pk).update(is_active=False)
        delete = Task.delete

        def delete_and_make_active(task: Task, *args: t.Any, **kwargs: t.Any) -> None:
            # an administrator makes the account active after the maintenance read the task ids
            delete(task, *args, **kwargs)
            User.objects.filter(pk=self.light.pk).update(is_active=True)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(Task, "delete", autospec=True, side_effect=delete_and_make_active),
        ):
            removed = taskrunner_main.remove_tasks_of_inactive_users(logfunc=lambda _msg: None)

        assert removed == 1, removed
        assert set(Task.objects.values_list("pk", flat=True)) == {tasks[1].pk, tasks[2].pk}

    def test_the_maintenance_continues_after_a_task_whose_files_cannot_be_deleted(self) -> None:
        tasks = self.add_queued(self.light, 3)
        User.objects.filter(pk=self.light.pk).update(is_active=False)
        real = Task.delete_result_files

        def delete_files(task: Task, **kwargs: t.Any) -> None:
            if task.pk == tasks[0].pk:
                raise PermissionError(13, "Permission denied")
            real(task, **kwargs)

        messages: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(Task, "delete_result_files", autospec=True, side_effect=delete_files),
        ):
            removed = taskrunner_main.remove_tasks_of_inactive_users(logfunc=messages.append)

        assert removed == 2, removed
        assert set(Task.objects.values_list("pk", flat=True)) == {tasks[0].pk}
        assert any(f"files of task {tasks[0].pk}" in line for line in messages), messages

    def test_a_slot_process_sends_no_notification_for_a_task_whose_row_is_gone(self) -> None:
        task = self.add_queued(self.light, 1)[0]
        copy = Task.objects.get(pk=task.pk)

        def runtask(task: Task, logfunc: t.Any, slotid: int | None = None) -> tuple[None, str]:
            return None, "No data returned"

        def exists_then_goes(taskid: int) -> bool:
            # the maintenance deletes the row between this check and the write of the finish
            Task.objects.filter(pk=taskid).delete()
            return True

        with (
            mock.patch.object(taskrunner_main, "runtask", side_effect=runtask),
            mock.patch.object(taskrunner_main, "task_exists", side_effect=exists_then_goes),
            mock.patch.object(taskrunner_main, "log_general") as log,
            mock.patch.object(taskrunner_main, "notify_finished") as notify,
            mock.patch.object(taskrunner_main, "remove_task_resultfiles") as removefiles,
        ):
            taskrunner_main.do_task(copy, slotid=0)

        notify.assert_not_called()
        removefiles.assert_called_once()
        assert any("Task was deleted at the end of its execution" in str(call) for call in log.call_args_list)

    def test_the_finish_of_a_task_tells_if_the_task_has_a_row(self) -> None:
        task, gone = self.add_queued(self.light, 2)
        Task.objects.filter(pk=gone.pk).delete()

        assert taskrunner_main.mark_finished(task, error_msg=None) is True
        assert taskrunner_main.mark_finished(gone, error_msg=None) is False

    def test_the_hourly_maintenance_removes_the_tasks_of_inactive_accounts(self) -> None:
        self.add_queued(self.light, 1)
        kept = self.add_queued(self.heavy, 1)[0]
        User.objects.filter(pk=self.light.pk).update(is_active=False)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "remove_old_remote_files"),
        ):
            taskrunner_main.do_maintenance()

        assert list(Task.objects.values_list("pk", flat=True)) == [kept.pk]

    def test_a_usage_record_for_a_deleted_account_is_not_an_error(self) -> None:
        missing = self.light2.pk
        self.light2.delete()

        taskqueue.charge_usage(missing, 600)

        assert not UsageDay.objects.filter(user_id=missing).exists()

    def test_the_end_of_each_attempt_is_in_the_usage_records(self) -> None:
        finished, failed, cancelled = self.add_queued(self.light, 3)
        with mock.patch.object(taskrunner_main, "log_general"):
            for task in (finished, failed, cancelled):
                taskrunner_main.mark_started(task)
            taskrunner_main.mark_finished(finished, error_msg="No data returned")
        # the user deletes the third task while it runs
        Task.objects.filter(pk=cancelled.pk).delete()

        # the main loop records the end of each attempt when the process of its slot ends
        for task, seconds in ((finished, 100.0), (failed, 20.0), (cancelled, 3.0)):
            taskrunner_main.record_attempt_end(task.pk, self.light.pk, seconds)

        usage = UsageDay.objects.get(user=self.light)
        assert (usage.seconds, usage.tasks) == (123.0, 3)
        # only the task that is not finished waits for a new attempt
        assert Task.objects.get(pk=finished.pk).retry_after is None
        retry_after = Task.objects.get(pk=failed.pk).retry_after
        assert retry_after is not None
        assert retry_after > timezone.now()

        # the usage stays when the rows of the tasks go
        Task.objects.filter(user=self.light).delete()
        assert taskqueue.usage_by_user()[self.light.pk].tasks == 3

    def test_a_slot_process_does_not_write_the_usage(self) -> None:
        # one writer for the usage: a slot process that also writes it gives an attempt two records
        task = self.add_queued(self.light, 1)[0]

        with (
            mock.patch.object(taskrunner_main, "runtask", return_value=(None, "No data returned")),
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "notify_finished"),
        ):
            # the start of the attempt, as start_in_slot records it before the slot runs do_task
            started = Task.objects.get(pk=task.pk)
            taskrunner_main.mark_started(started)
            taskrunner_main.do_task(started, slotid=0)

        finished = Task.objects.get(pk=task.pk)
        assert finished.finishtimestamp is not None
        assert not UsageDay.objects.exists()
        # the finish of the task leaves the marker of the attempt for the record of the main loop
        assert finished.attempt_open

    def test_a_record_that_fails_stays_for_a_new_try_and_is_made_one_time(self) -> None:
        failed = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(failed)
        ended = [taskrunner_main.EndedAttempt(taskid=failed.pk, userid=self.light.pk, seconds=100.0)]
        messages: list[str] = []

        # the write of the time for the next attempt fails after the write of the usage
        with mock.patch.object(taskqueue, "retry_wait_seconds", side_effect=RuntimeError("the database is away")):
            pending = taskrunner_main.record_ended_attempts(ended, logfunc=messages.append)

        assert pending == ended
        assert messages == ["ERROR: could not record the end of 1 attempts: the database is away"]
        assert not UsageDay.objects.exists(), "the usage has the run time, and the task has no time for its attempt"
        assert Task.objects.get(pk=failed.pk).retry_after is None

        # The main loop gives the task no position while the record is not there.
        calculate_queue_positions(running_taskids={failed.pk})
        assert self.waiting() == []

        # the database is back: the record is made, and a second call has no attempt to record
        pending = taskrunner_main.record_ended_attempts(pending, logfunc=messages.append)
        assert pending == []
        assert taskrunner_main.record_ended_attempts(pending, logfunc=messages.append) == []
        usage = UsageDay.objects.get(user=self.light)
        assert (usage.seconds, usage.tasks) == (100.0, 1)
        assert Task.objects.get(pk=failed.pk).retry_after is not None

    def test_a_second_record_of_one_attempt_adds_no_usage(self) -> None:
        task = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
        assert Task.objects.get(pk=task.pk).attempt_open

        assert taskrunner_main.record_attempt_end(task.pk, self.light.pk, 100.0)
        # for example, the database made the first record, and its answer did not arrive
        assert not taskrunner_main.record_attempt_end(task.pk, self.light.pk, 100.0)

        usage = UsageDay.objects.get(user=self.light)
        assert (usage.seconds, usage.tasks) == (100.0, 1)
        assert not Task.objects.get(pk=task.pk).attempt_open

    def test_a_new_task_runner_records_the_attempts_that_a_stopped_task_runner_left(self) -> None:
        finished, stopped, recorded, waits = self.add_queued(self.light, 4)
        now = timezone.now()
        started = now - dt.timedelta(seconds=300)
        with mock.patch.object(taskrunner_main, "log_general"):
            for task in (finished, stopped, recorded):
                taskrunner_main.mark_started(task)
            # the slot process of this task finished after the main loop stopped
            taskrunner_main.mark_finished(finished, error_msg=None)
        Task.objects.filter(pk__in=[finished.pk, stopped.pk]).update(starttimestamp=started)
        Task.objects.filter(pk=finished.pk).update(finishtimestamp=started + dt.timedelta(seconds=200))
        # the main loop recorded this attempt before it stopped
        taskrunner_main.record_attempt_end(recorded.pk, self.light.pk, 5.0)
        retry_after = Task.objects.get(pk=recorded.pk).retry_after
        messages: list[str] = []

        with tempfile.TemporaryDirectory() as tmpdir:
            # the old main loop wrote its status for the last time 60 seconds ago
            statuspath = Path(tmpdir, "taskrunner_status.json")
            lastwrite = (now - dt.timedelta(seconds=60)).isoformat()
            statuspath.write_text(json.dumps({"written": lastwrite}), encoding="utf-8")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                left = taskrunner_main.open_attempts(logfunc=messages.append)
                assert sorted(attempt.taskid for attempt in left) == sorted([finished.pk, stopped.pk])
                assert taskrunner_main.record_ended_attempts(left, logfunc=messages.append) == []
                # a second start of a task runner finds no attempt
                assert taskrunner_main.open_attempts(logfunc=messages.append) == []

        assert messages == ["A task runner left 2 attempts with no record of their end"]
        # 200 seconds to the finish, 240 seconds to the last status, and the 5 seconds from before.
        # A record is on the day of the end of its attempt, and thus the records can be on two days.
        records = list(UsageDay.objects.filter(user=self.light))
        assert sum(record.tasks for record in records) == 3
        assert abs(sum(record.seconds for record in records) - 445.0) < 2.0, records
        assert not Task.objects.filter(attempt_open=True).exists()
        # The task runner stopped the attempt, and the attempt did not fail: the task has no wait.
        assert Task.objects.get(pk=stopped.pk).retry_after is None
        assert Task.objects.get(pk=recorded.pk).retry_after == retry_after
        calculate_queue_positions(running_taskids=set())
        assert sorted(task.pk for task in self.waiting()) == sorted([stopped.pk, waits.pk])

    def test_a_new_task_runner_records_the_attempt_of_a_task_deleted_while_no_task_runner_ran(self) -> None:
        (task,) = self.add_queued(self.light, 1)
        now = timezone.now()
        started = now - dt.timedelta(seconds=300)
        # this instance is from before the start of the attempt, as the instance of a request can be
        older = Task.objects.get(pk=task.pk)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
        Task.objects.filter(pk=task.pk).update(starttimestamp=started)
        taskid = task.pk
        # the task runner stopped, and the user deletes the task before the next task runner starts
        assert not older.attempt_open
        older.delete()
        assert not Task.objects.filter(pk=taskid).exists()
        messages: list[str] = []

        with tempfile.TemporaryDirectory() as tmpdir:
            # the old main loop wrote its status for the last time 60 seconds ago
            statuspath = Path(tmpdir, "taskrunner_status.json")
            lastwrite = (now - dt.timedelta(seconds=60)).isoformat()
            statuspath.write_text(json.dumps({"written": lastwrite}), encoding="utf-8")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                left = taskrunner_main.open_attempts(logfunc=messages.append)
                assert [(attempt.taskid, attempt.userid, attempt.failed) for attempt in left] == [
                    (taskid, self.light.pk, False)
                ]
                assert taskrunner_main.record_ended_attempts(left, logfunc=messages.append) == []
                # a second start of a task runner finds no attempt
                assert taskrunner_main.open_attempts(logfunc=messages.append) == []

        # 240 seconds from the start to the last status
        records = list(UsageDay.objects.filter(user=self.light))
        assert sum(record.tasks for record in records) == 1
        assert abs(sum(record.seconds for record in records) - 240.0) < 2.0, records
        assert not DeletedTaskAttempt.objects.exists()

    def test_a_task_deleted_while_the_task_runner_runs_gets_one_record(self) -> None:
        (task,) = self.add_queued(self.light, 1)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
        taskid = task.pk
        Task.objects.get(pk=taskid).delete()
        assert list(DeletedTaskAttempt.objects.values_list("taskid", "user_id")) == [(taskid, self.light.pk)]

        # the main loop records the end of the attempt when the slot process ends
        assert taskrunner_main.record_attempt_end(taskid, self.light.pk, 100.0)
        assert not DeletedTaskAttempt.objects.exists()
        # the next task runner finds no attempt, and thus it adds no second record
        with mock.patch.object(runnerstatus, "read_status", side_effect=OSError):
            assert taskrunner_main.open_attempts(logfunc=lambda _msg: None) == []
        records = list(UsageDay.objects.filter(user=self.light))
        assert sum(record.tasks for record in records) == 1
        assert abs(sum(record.seconds for record in records) - 100.0) < 1e-6, records

    def test_a_delete_with_an_old_instance_archives_a_task_that_finished(self) -> None:
        # the statistics count the finished tasks, also the tasks that a user deleted
        (task,) = self.add_queued(self.light, 1)
        old = Task.objects.get(pk=task.pk)
        taskrunner_main.mark_finished(task, error_msg=None)

        old.delete()

        row = Task.objects.get(pk=task.pk)
        assert row.is_archived
        assert row.finishtimestamp == task.finishtimestamp

    def test_a_deleted_task_with_no_attempt_leaves_no_row(self) -> None:
        queued, finished = self.add_queued(self.light, 2)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(finished)
            taskrunner_main.mark_finished(finished, error_msg=None)
        # a queued task has no attempt, and a finished task keeps its row and its marker
        queued.delete()
        Task.objects.get(pk=finished.pk).delete()
        assert not DeletedTaskAttempt.objects.exists()
        assert Task.objects.get(pk=finished.pk).attempt_open

    def test_an_attempt_with_no_end_gets_no_run_time_when_there_is_no_status_file(self) -> None:
        stopped = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(stopped)
        Task.objects.filter(pk=stopped.pk).update(starttimestamp=timezone.now() - dt.timedelta(hours=3))
        messages: list[str] = []

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            left = taskrunner_main.open_attempts(logfunc=messages.append)

        assert len(messages) == 2, messages
        assert messages[0].startswith("There is no status file of a task runner."), messages
        assert [(attempt.taskid, attempt.seconds, attempt.failed) for attempt in left] == [(stopped.pk, 0.0, False)]
        assert taskrunner_main.record_ended_attempts(left, logfunc=messages.append) == []
        usage = UsageDay.objects.get(user=self.light)
        assert (usage.seconds, usage.tasks) == (0.0, 1)

    def test_an_open_attempt_whose_record_fails_stays_for_a_new_try(self) -> None:
        first, second = self.add_queued(self.light, 2)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(first)
            taskrunner_main.mark_started(second)
        messages: list[str] = []
        record = taskrunner_main.record_attempt_end

        def fails_for_first(taskid: int, *args: t.Any, **kwargs: t.Any) -> bool:
            if taskid == first.pk:
                msg = "the database is away"
                raise RuntimeError(msg)
            return record(taskid, *args, **kwargs)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            left = taskrunner_main.open_attempts(logfunc=messages.append)
        with mock.patch.object(taskrunner_main, "record_attempt_end", fails_for_first):
            pending = taskrunner_main.record_ended_attempts(left, logfunc=messages.append)

        assert [attempt.taskid for attempt in pending] == [first.pk]
        assert messages[-1] == "ERROR: could not record the end of 1 attempts: the database is away", messages
        assert list(Task.objects.filter(attempt_open=True).values_list("pk", flat=True)) == [first.pk]
        # The main loop gives a task no position while the record of its attempt is not there.
        calculate_queue_positions(running_taskids={attempt.taskid for attempt in pending})
        assert [task.pk for task in self.waiting()] == [second.pk]

        # the database is back: the main loop makes the record, and the task gets a position
        assert taskrunner_main.record_ended_attempts(pending, logfunc=messages.append) == []
        usage = UsageDay.objects.get(user=self.light)
        assert usage.tasks == 2
        calculate_queue_positions(running_taskids=set())
        assert sorted(task.pk for task in self.waiting()) == sorted([first.pk, second.pk])
        assert Task.objects.get(pk=first.pk).retry_after is None

    def test_the_task_runner_waits_for_the_read_of_the_open_attempts(self) -> None:
        stopped = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(stopped)
        messages: list[str] = []
        waits: list[float] = []
        read = taskrunner_main.open_attempts
        calls = 0

        def fails_two_times(logfunc: t.Any) -> list[taskrunner_main.EndedAttempt]:
            nonlocal calls
            calls += 1
            if calls <= 2:
                msg = "the database is away"
                raise RuntimeError(msg)
            return read(logfunc=logfunc)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
            mock.patch.object(taskrunner_main, "open_attempts", fails_two_times),
            mock.patch.object(taskrunner_main, "close_old_connections"),
        ):
            left = taskrunner_main.open_attempts_when_readable(logfunc=messages.append, sleep=waits.append)

        assert [attempt.taskid for attempt in left] == [stopped.pk]
        assert waits == [taskqueue.RECALC_MAX_INTERVAL_SECONDS] * 2
        error = "ERROR: could not read the attempts that a task runner left with no record: the database is away"
        assert messages[:2] == [error, error], messages

    def test_the_run_time_of_an_attempt_ends_at_the_end_of_its_slot_process(self) -> None:
        class Shared:
            def __init__(self, value: float) -> None:
                self.value = value

        def clock(endedwall: float) -> taskrunner_main.SlotClock:
            # the attempt started 600 seconds ago, and the main loop finds its end only now
            return taskrunner_main.SlotClock(
                started=time.perf_counter() - 600.0, startedwall=time.time() - 600.0, endedwall=Shared(endedwall)
            )

        # the slot process ended after 100 seconds, while the maintenance had the main loop
        assert abs(clock(time.time() - 500.0).seconds() - 100.0) < 1.0
        # the system stopped the process, and the process wrote no end
        assert abs(clock(0.0).seconds() - 600.0) < 1.0
        # a change of the wall clock gives an end after now, or an end before the start
        assert abs(clock(time.time() + 3600.0).seconds() - 600.0) < 1.0
        assert clock(time.time() - 3600.0).seconds() == 0.0

        # the end of the attempt is its start plus its run time, and not the time of this read
        end = clock(time.time() - 500.0).end(100.0)
        assert abs((timezone.now() - end).total_seconds() - 500.0) < 1.0

    def test_the_usage_record_of_an_attempt_is_on_the_day_of_its_end(self) -> None:
        task = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
        # the main loop makes the record one day after the end, for example after an error of the database
        ended = timezone.now() - dt.timedelta(days=1)
        attempts = [taskrunner_main.EndedAttempt(taskid=task.pk, userid=self.light.pk, seconds=100.0, when=ended)]

        assert taskrunner_main.record_ended_attempts(attempts, logfunc=mock.Mock()) == []

        assert UsageDay.objects.get(user=self.light).day == ended.astimezone(dt.UTC).date()
        # The wait for the next attempt is from the end of the attempt also. That wait is over,
        # and the task gets a position at the next renumbering.
        wait = dt.timedelta(seconds=taskqueue.retry_wait_seconds(1))
        assert Task.objects.get(pk=task.pk).retry_after == ended + wait
        calculate_queue_positions(running_taskids=set())
        assert [waiting.pk for waiting in self.waiting()] == [task.pk]

    def test_a_slot_process_gives_the_time_of_its_end_also_after_an_exception(self) -> None:
        class Shared:
            value = 0.0

        task = self.add_queued(self.light, 1)[0]
        before = time.time()
        raised = False
        try:
            with mock.patch.object(taskrunner_main, "do_task", side_effect=RuntimeError("no connection")):
                taskrunner_main.run_slot(task, slotid=0, endedwall=Shared)
        except RuntimeError:
            raised = True

        assert raised
        assert before <= Shared.value <= time.time()

    def test_the_wait_for_the_database_is_not_run_time(self) -> None:
        class Shared:
            value = 0.0

        task = self.add_queued(self.light, 1)[0]
        real = taskrunner_main.mark_finished
        finishes: list[tuple[float, dt.datetime]] = []

        def finish(task: Task, error_msg: str | None, ended: dt.datetime) -> bool:
            finishes.append((Shared.value, ended))
            # the database was away for one hour after the attempt
            return real(task, error_msg, ended=ended - dt.timedelta(hours=1))

        with (
            mock.patch.object(taskrunner_main, "runtask", return_value=(None, "No data returned")),
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "notify_finished"),
            mock.patch.object(taskrunner_main, "mark_finished", side_effect=finish),
        ):
            taskrunner_main.run_slot(task, slotid=0, endedwall=Shared)

        assert len(finishes) == 1, finishes
        endedwall, ended = finishes[0]
        assert endedwall == ended.timestamp(), "the slot has no end time before the write to the database"
        assert Shared.value == endedwall, "the end of the slot process replaced the end of the attempt"
        task.refresh_from_db()
        assert task.finishtimestamp == (ended - dt.timedelta(hours=1)).replace(microsecond=0)
        # the ETag of the task list needs the time of the write
        assert task.task_modified_datetime is not None
        assert task.task_modified_datetime >= ended

    def test_a_slot_waits_after_a_failed_ssh_connection_and_after_its_end_time(self) -> None:
        # sc01 refused the sessions after a restart, and one slot then failed 20 tasks in 40
        # seconds. The wait keeps the slot busy, and the usage stops at the end time.
        class Shared:
            value = 0.0

        task = self.add_queued(self.light, 1)[0]
        endtimes: list[float] = []

        def failed_connection(*args: object, **kwargs: object) -> None:
            taskrunner_main.connection_failed = True

        def pause() -> None:
            endtimes.append(Shared.value)

        with (
            mock.patch.object(taskrunner_main, "do_task", side_effect=failed_connection),
            mock.patch.object(taskrunner_main, "pause_after_connection_failure", side_effect=pause) as paused,
        ):
            taskrunner_main.run_slot(task, slotid=0, endedwall=Shared)
            assert paused.call_count == 1
            assert endtimes[0] > 0.0

            # the next attempt in the same process starts with no failure
            with mock.patch.object(taskrunner_main, "do_task"):
                taskrunner_main.run_slot(task, slotid=0, endedwall=Shared)
            assert paused.call_count == 1

    def test_the_pause_after_a_failed_connection_ends_at_a_stop(self) -> None:
        sleeps: list[float] = []
        with mock.patch.object(taskrunner_main, "attempt_must_stop", side_effect=[False, False, True]):
            taskrunner_main.pause_after_connection_failure(sleep=sleeps.append)

        assert sleeps == [1.0, 1.0]

        sleeps.clear()
        with (
            mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=False),
            mock.patch.object(taskrunner_main, "SSH_FAILURE_PAUSE_SECONDS", 0.0),
        ):
            taskrunner_main.pause_after_connection_failure(sleep=sleeps.append)

        assert sleeps == []

    def test_the_expected_run_time_of_a_task_is_the_mean_of_the_user_or_of_all_users(self) -> None:
        usage = {1: taskqueue.Usage(5000.0, 5), 2: taskqueue.Usage(100.0, 1)}

        expected = taskqueue.expected_task_seconds(usage)

        assert expected(1) == 1000.0
        # too few tasks for a mean of the user, and no finished task: the mean of all users
        assert expected(2) == expected(3) == 5100.0 / 6
        assert taskqueue.expected_task_seconds({})(1) == taskqueue.DEFAULT_TASK_SECONDS
        assert taskqueue.expected_task_seconds({1: taskqueue.Usage(0.0, 9)})(1) == 1.0

    def test_the_tasks_of_the_user_with_the_least_usage_are_first(self) -> None:
        self.add_usage(self.heavy, hours=1)
        for user in (self.heavy, self.light):
            self.add_queued(user, 2)

        assert self.queue_order() == [self.light.pk, self.light.pk, self.heavy.pk, self.heavy.pk]
        assert [task.queuepos_relative for task in self.waiting()] == [0, 1, 2, 3]

    def test_a_user_with_less_usage_gets_tasks_until_the_usage_is_equal_and_then_the_users_take_turns(self) -> None:
        # the usage of heavy is between the first and the second expected run time of a task
        self.add_usage(self.heavy, hours=1.5 * self.COST / 3600)
        self.add_queued(self.heavy, 2)
        self.add_queued(self.light, 4)

        order = self.queue_order()

        # the keys: light 0, 1, 2, 3 and heavy 1.5, 2.5, in units of the expected run time
        light, heavy = self.light.pk, self.heavy.pk
        assert order == [light, light, heavy, light, heavy, light], order

    def test_users_with_equal_usage_take_turns_in_the_order_of_submission(self) -> None:
        for user in (self.light2, self.heavy, self.light):
            self.add_queued(user, 2)

        order = self.queue_order()

        users = [self.light2.pk, self.heavy.pk, self.light.pk]
        assert order == users * 2, order

    def test_the_usage_from_the_caller_replaces_the_usage_query(self) -> None:
        self.add_usage(self.heavy, hours=1)
        for user in (self.heavy, self.light):
            self.add_queued(user, 1)

        with mock.patch.object(taskqueue, "usage_by_user", wraps=taskqueue.usage_by_user) as usage_by_user:
            order = self.queue_order(usage={self.light.pk: taskqueue.Usage(7200.0, 1.0)})
            assert not usage_by_user.called
            assert order == [self.heavy.pk, self.light.pk], order

            assert self.queue_order() == [self.light.pk, self.heavy.pk]
            assert usage_by_user.call_count == 1

    def test_a_start_does_not_change_the_order_of_the_tasks_that_wait(self) -> None:
        self.add_usage(self.heavy, hours=0.2)
        self.add_usage(self.light2, hours=0.05)
        for user in (self.heavy, self.light, self.light2):
            self.add_queued(user, 4)
        calculate_queue_positions()
        before = [task.pk for task in self.waiting()]

        for _ in range(5):
            first = self.waiting()[0]
            assert first.pk == before[0]
            with mock.patch.object(taskrunner_main, "log_general"):
                taskrunner_main.mark_started(first)
            before = before[1:]

            # with no renumbering, the task in the slot has no position and the others keep theirs
            assert (first.queuepos_relative, Task.objects.get(pk=first.pk).queuepos_relative) == (None, None)
            assert [task.pk for task in self.waiting()] == before
            assert self.waiting()[0].queuepos == 0, "the positions are relative to the first task that waits"

            # a renumbering gives the same order, and it writes no row
            modified = dict(Task.queued().values_list("pk", "task_modified_datetime"))
            calculate_queue_positions()
            assert [task.pk for task in self.waiting()] == before
            assert dict(Task.queued().values_list("pk", "task_modified_datetime")) == modified

    def test_a_task_waits_before_a_new_attempt_and_a_failed_attempt_adds_only_its_run_time(self) -> None:
        failing = self.add_queued(self.heavy, 1)[0]
        other = self.add_queued(self.light, 2)
        calculate_queue_positions()
        assert self.waiting()[0] == failing, "the first submission is first when the usage is equal"

        # two attempts fail: the task has started, it has not finished, and it is in no slot
        for _ in range(2):
            with mock.patch.object(taskrunner_main, "log_general"):
                taskrunner_main.mark_started(failing)
                taskrunner_main.record_attempt_end(failing.pk, failing.user_id, 5.0)
        assert taskrunner_main.next_task([], []) == other[0], "a task with no position cannot start"

        # the wait after the second failed attempt is 60 seconds, and the task has no position in it
        calculate_queue_positions(running_taskids=set())
        assert [task.pk for task in self.waiting()] == [other[0].pk, other[1].pk]
        with mock.patch.object(taskqueue, "utcnow", return_value=timezone.now() + dt.timedelta(seconds=55)):
            calculate_queue_positions(running_taskids=set())
        assert [task.pk for task in self.waiting()] == [other[0].pk, other[1].pk]

        later = timezone.now() + dt.timedelta(seconds=61)
        with mock.patch.object(taskqueue, "utcnow", return_value=later):
            calculate_queue_positions(running_taskids=set())

        # The two failed attempts ran for 5 seconds each, and that is all their cost: the task
        # is after the first task of light, which has no usage, and before the second.
        assert taskqueue.usage_by_user()[self.heavy.pk].seconds == 10.0
        assert [task.pk for task in self.waiting()] == [other[0].pk, failing.pk, other[1].pk]

    def test_the_wait_before_a_new_attempt_starts_at_the_end_of_the_failed_attempt(self) -> None:
        # an attempt that ran for 4 hours before it failed: a wait from its start is over at its end
        task = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
            Task.objects.filter(pk=task.pk).update(starttimestamp=timezone.now() - dt.timedelta(hours=4))
            before = timezone.now()
            taskrunner_main.record_attempt_end(task.pk, task.user_id, 4 * 3600.0)

        task.refresh_from_db()
        assert task.retry_after is not None
        wait = (task.retry_after - before).total_seconds()
        assert 30 <= wait < 35, wait
        calculate_queue_positions(running_taskids=set())
        assert self.waiting() == []

    def test_a_start_removes_the_time_for_a_new_attempt(self) -> None:
        task = self.add_queued(self.light, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(task)
            taskrunner_main.record_attempt_end(task.pk, task.user_id, 5.0)
            assert Task.objects.get(pk=task.pk).retry_after is not None
            taskrunner_main.mark_started(task)

        assert Task.objects.get(pk=task.pk).retry_after is None

    def test_the_wait_before_a_new_attempt_is_two_times_longer_after_each_failure(self) -> None:
        waits = [taskqueue.retry_wait_seconds(attempts) for attempts in (1, 2, 3, 4, 5, 6, 500)]

        assert waits == [30.0, 60.0, 120.0, 240.0, 480.0, 600.0, 600.0], waits

    def test_the_start_is_recorded_before_the_process_of_the_slot_starts(self) -> None:
        task = self.add_queued(self.light, 2)[0]
        calculate_queue_positions()
        seen: dict[str, t.Any] = {}

        class FakeProcess:
            def __init__(self, target: t.Any, kwargs: dict[str, t.Any]) -> None:
                seen["target"], seen["kwargs"] = target, kwargs

            @staticmethod
            def start() -> None:
                # the row at the time at which the main loop can renumber the queue
                seen["row"] = Task.objects.values("attempt_count", "queuepos_relative", "starttimestamp").get(
                    pk=task.pk
                )

        with mock.patch.object(taskrunner_main.mp, "Process", FakeProcess):
            taskrunner_main.start_in_slot(task, slotid=3)

        assert seen["target"] is taskrunner_main.run_slot
        assert seen["kwargs"]["slotid"] == 3
        assert (seen["row"]["attempt_count"], seen["row"]["queuepos_relative"]) == (1, None), seen["row"]
        assert seen["row"]["starttimestamp"] is not None

        # the process of the slot does not record the start a second time
        with (
            mock.patch.object(taskrunner_main, "runtask", return_value=(None, "no data")),
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "notify_finished"),
        ):
            taskrunner_main.run_slot(**seen["kwargs"])
        task.refresh_from_db()
        assert (task.attempt_count, task.error_msg) == (1, "no data")

    def test_a_slot_process_that_does_not_start_leaves_no_record_of_a_start(self) -> None:
        task = self.add_queued(self.light, 2)[0]
        calculate_queue_positions()
        task.refresh_from_db()
        position = task.queuepos_relative

        class NoProcess:
            def __init__(self, target: t.Any, kwargs: dict[str, t.Any]) -> None:
                pass

            @staticmethod
            def start() -> None:
                msg = "the system cannot make a process"
                raise OSError(msg)

        raised = False
        try:
            with mock.patch.object(taskrunner_main.mp, "Process", NoProcess):
                taskrunner_main.start_in_slot(task, slotid=3)
        except OSError:
            raised = True

        assert raised, "the main loop must get the error"
        # no attempt ran: the task has its position, and it can start at the next pass
        row = Task.objects.values("attempt_count", "queuepos_relative", "starttimestamp", "attempt_open").get(
            pk=task.pk
        )
        assert row == {
            "attempt_count": 0,
            "queuepos_relative": position,
            "starttimestamp": None,
            "attempt_open": False,
        }, row
        assert (task.attempt_count, task.queuepos_relative, task.starttimestamp) == (0, position, None)
        assert taskrunner_main.next_task([], []) == task

    def test_a_second_start_in_the_same_second_changes_the_etag_of_the_task_list(self) -> None:
        first, second = self.add_queued(self.light, 2)
        calculate_queue_positions()
        self.client.force_login(self.light)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(first)
            listed = self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json")
            assert listed.status_code == 200
            taskrunner_main.mark_started(second)
        # the start time is a whole second, and the two tasks start in one second
        Task.objects.filter(pk=second.pk).update(starttimestamp=Task.objects.get(pk=first.pk).starttimestamp)

        again = self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json", HTTP_IF_NONE_MATCH=listed["ETag"])

        assert again.status_code == 200, "a 304 leaves the second task as a task that waits on the queue page"
        started = {row["id"]: row["queuepos"] for row in again.json()["results"]}
        assert started == {first.pk: None, second.pk: None}, started

    def test_the_tasks_get_positions_again_after_a_restart_of_the_task_runner(self) -> None:
        tasks = self.add_queued(self.light, 3)
        calculate_queue_positions()
        with mock.patch.object(taskrunner_main, "log_general"):
            for task in tasks[:2]:
                taskrunner_main.mark_started(task)
        # the task runner stopped before the end of the two attempts, and thus no end is recorded
        assert taskrunner_main.next_task([], []) == tasks[2]

        # the new task runner has no task in a slot
        calculate_queue_positions(running_taskids=set())

        assert sorted(task.pk for task in self.waiting()) == sorted(task.pk for task in tasks)
        assert taskrunner_main.next_task([], []) in tasks[:2]

    def test_the_wait_of_a_task_decreases_its_key(self) -> None:
        # heavy has 1 hour more usage than light. A wait of 5 hours is 1.25 hours of usage with
        # the credit of 0.25, and a wait of 3 hours is 0.75 hours.
        assert taskqueue.WAIT_CREDIT == 0.25
        self.add_usage(self.heavy, hours=1)
        now = timezone.now()
        longwait = Task.objects.create(user=self.heavy, ra=10.0, dec=20.0, timestamp=now - dt.timedelta(hours=5))
        shortwait = Task.objects.create(user=self.heavy, ra=10.0, dec=20.0, timestamp=now - dt.timedelta(hours=3))
        new = Task.objects.create(user=self.light, ra=10.0, dec=20.0, timestamp=now)

        calculate_queue_positions()

        # the second task of heavy also has one expected run time of a task in its key
        assert [task.pk for task in self.waiting()] == [longwait.pk, new.pk, shortwait.pk]

    def test_a_client_cannot_set_the_submission_time_of_a_task(self) -> None:
        # the wait of a task is in its key, and thus an old submission time is a better place
        self.client.force_login(self.light)
        past = "2020-01-01T00:00:00Z"

        created = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 10.0, "dec": 20.0, "timestamp": past}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert created.status_code == 201, created.content
        task = Task.objects.get(user=self.light)
        assert timezone.now() - task.timestamp < dt.timedelta(minutes=1), task.timestamp

        url = reverse("task-detail", args=[task.pk])
        body = json.dumps({"timestamp": past})
        self.client.patch(url, data=body, content_type="application/json", HTTP_ACCEPT="application/json")
        self.client.put(url, data=body, content_type="application/json", HTTP_ACCEPT="application/json")
        task.refresh_from_db()
        assert timezone.now() - task.timestamp < dt.timedelta(minutes=1), task.timestamp

    def test_a_task_does_not_wait_without_a_limit(self) -> None:
        # heavy has much more usage than each new user. A task of heavy that waits is before the
        # tasks that the other users submit after a sufficient time.
        self.add_usage(self.heavy, hours=100)
        old = Task.objects.create(user=self.heavy, ra=10.0, dec=20.0, timestamp=timezone.now() - dt.timedelta(days=30))
        limit = dt.timedelta(hours=100 / taskqueue.WAIT_CREDIT)
        before = Task.objects.create(user=self.light, ra=10.0, dec=20.0, timestamp=old.timestamp + limit * 0.99)
        after = Task.objects.create(user=self.light2, ra=10.0, dec=20.0, timestamp=old.timestamp + limit * 1.01)

        calculate_queue_positions()

        assert [task.pk for task in self.waiting()] == [before.pk, old.pk, after.pk]

    def test_a_new_account_starts_with_the_median_usage(self) -> None:
        new = User.objects.create_user(username="newaccount", email="new@example.com", password=None)
        idle = self.old_user("idle")
        for user, hours in ((self.heavy, 5), (self.light, 1), (self.light2, 3)):
            self.add_usage(user, hours=hours)
        assert taskqueue.new_account_userids() == {new.pk}
        assert taskqueue.new_account_usage(taskqueue.usage_by_user()) == 3 * 3600
        for user in (self.heavy, new, self.light2, self.light, idle):
            self.add_queued(user, 1)

        order = self.queue_order()

        # The new account has the place of light2, whose usage is the median, and it submitted
        # before light2. An account that is not new and has no usage is first.
        assert order == [idle.pk, self.light.pk, new.pk, self.light2.pk, self.heavy.pk], order

    def test_a_new_account_with_more_usage_than_the_median_keeps_its_usage(self) -> None:
        new = User.objects.create_user(username="newaccount", email="new@example.com", password=None)
        for user, hours in ((new, 9), (self.light, 1), (self.light2, 3)):
            self.add_usage(user, hours=hours)
        for user in (new, self.light2, self.light):
            self.add_queued(user, 1)

        assert self.queue_order() == [self.light.pk, self.light2.pk, new.pk]

    def test_a_user_gets_a_slot_above_the_maximum_only_when_no_other_task_can_start(self) -> None:
        own = self.add_queued(self.light, 4)
        other = self.add_queued(self.light2, 1)[0]
        calculate_queue_positions()

        with mock.patch.object(runnerstatus, "MAX_USER_SLOTS", 2):
            inslots = [own[0].pk, own[1].pk]
            # light has the maximum, and the task of light2 waits: light2 gets the slot
            assert taskrunner_main.next_task(inslots, [self.light.pk] * 2) == other
            # each task that waits is a task of light: a slot does not stay idle
            inslots.append(other.pk)
            assert taskrunner_main.next_task(inslots, [self.light.pk] * 2 + [self.light2.pk]) == own[2]

    def test_the_task_runner_keeps_its_usage_when_the_query_fails(self) -> None:
        self.add_usage(self.heavy, hours=1)
        messages: list[str] = []

        usage = taskrunner_main.current_usage({}, logfunc=messages.append)

        assert set(usage) == {self.heavy.pk}
        assert not messages

        with mock.patch.object(taskqueue, "usage_by_user", side_effect=RuntimeError("the database is away")):
            kept = taskrunner_main.current_usage(usage, logfunc=messages.append)

        assert kept is usage
        assert messages == ["ERROR: could not update the usage of the users: the database is away"], messages

    def queuepositions(self, user: User, **params: str) -> dict[str, t.Any]:
        self.client.force_login(user)
        return self.client.get(reverse("queuepositions"), params).json()

    def test_the_queue_positions_count_only_the_tasks_that_wait(self) -> None:
        self.add_usage(self.light, hours=2.5)
        tasks = self.add_queued(self.light, 3)
        othertask = self.add_queued(self.light2, 1)[0]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(tasks[0])
        calculate_queue_positions()

        answer = self.queuepositions(self.light)

        # light2 has less usage than light, and thus its task is the first task that waits
        assert answer["queuepositions"] == {str(tasks[1].pk): 1, str(tasks[2].pk): 2}, answer
        assert "usagehours" not in answer, "the poll of the queue page must not read the usage"
        withusage = self.queuepositions(self.light, usage="1")
        assert withusage["usagehours"] == 2.5, "a script with a token reads its usage here"
        assert withusage["queuepositions"] == answer["queuepositions"]
        assert set(answer["queuedtypes"]) == set(answer["queuepositions"])
        assert answer["queuedcount"] == 3, "the count has the task in the slot"
        assert answer["startedids"] == [tasks[0].pk], answer

        with CaptureQueriesContext(connection) as queries:
            self.queuepositions(self.light)
        assert not [q["sql"] for q in queries if "usageday" in q["sql"].lower()], "the poll read the usage records"

        # a task whose attempt failed has started and has no position while it waits for a new attempt
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(tasks[1])
            taskrunner_main.record_attempt_end(tasks[1].pk, tasks[1].user_id, 5.0)
        calculate_queue_positions(running_taskids={tasks[0].pk})
        answer = self.queuepositions(self.light)
        assert sorted(answer["startedids"]) == [tasks[0].pk, tasks[1].pk], answer
        assert answer["startedtypes"] == {str(tasks[0].pk): "FP", str(tasks[1].pk): "FP"}, answer
        assert list(answer["queuepositions"]) == [str(tasks[2].pk)], answer
        assert self.queuepositions(self.light2)["queuepositions"] == {str(othertask.pk): 0}


class FairShareDispatchTests(TestCase):
    """A simulation of the loop of the task runner with the real order and the real dispatch."""

    def setUp(self) -> None:
        self.users = [FairShareQueueTests.old_user(name) for name in ("anna", "ben", "cara", "dev")]
        # The simulation starts at the start of today, and it is shorter than a day. Each of its
        # usage records is thus the record of one day, with one weight.
        self.clock = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(0), tzinfo=dt.UTC)
        # the time of the simulation, in seconds after the clock
        self.seconds = 0.0
        # (start time in seconds, user id) for each start
        self.starts: list[tuple[float, int]] = []
        # the fraction of the queued rows that each renumbering wrote: after a finish, and after
        # a start
        self.fractionwritten: list[float] = []
        self.fractionwritten_start: list[float] = []
        self.always_fail: set[int] = set()

    @staticmethod
    def waiting_ids() -> list[int]:
        return list(
            Task.queued()
            .filter(queuepos_relative__isnull=False)
            .order_by("queuepos_relative")
            .values_list("pk", flat=True)
        )

    @staticmethod
    def renumber(slots: dict[int, tuple[float, Task]]) -> float:
        """Renumber the queue, and return the fraction of the queued rows that the renumbering wrote."""
        before = dict(Task.queued().values_list("pk", "queuepos_relative"))
        calculate_queue_positions(running_taskids=set(slots))
        after = dict(Task.queued().values_list("pk", "queuepos_relative"))
        written = sum(1 for taskid, position in after.items() if before[taskid] != position)
        return written / len(after) if after else 0.0

    def simulate(
        self, numslots: int, maxuserslots: int, runtime: t.Callable[[Task], float], *, maxstarts: int = 10000
    ) -> None:
        """Run the queue until it is empty, or until the number of starts is `maxstarts`.

        Each pass renumbers the queue and fills the free slots from next_task, as the main loop of
        the task runner does. Then the clock goes to the first finish. `runtime` gives the run
        time of a task in seconds.
        """
        # the id of each task in a slot, with its finish time in seconds and the task
        slots: dict[int, tuple[float, Task]] = {}
        idlepasses = 0
        with (
            mock.patch.object(runnerstatus, "MAX_USER_SLOTS", maxuserslots),
            mock.patch.object(taskrunner_main, "log_general"),
            # the queue order reads the time for the usage of a day and for the wait before a new attempt
            mock.patch.object(taskqueue, "utcnow", side_effect=lambda: self.clock + dt.timedelta(seconds=self.seconds)),
        ):
            firstpass = True
            while len(self.starts) < maxstarts:
                fraction = self.renumber(slots)
                if not firstpass:
                    self.fractionwritten.append(fraction)
                firstpass = False
                while len(slots) < numslots and len(self.starts) < maxstarts:
                    waiting = self.waiting_ids()
                    task = taskrunner_main.next_task(list(slots), [tsk.user_id for _, tsk in slots.values()])
                    if task is None:
                        break
                    taskrunner_main.mark_started(task)
                    Task.objects.filter(pk=task.pk).update(
                        starttimestamp=self.clock + dt.timedelta(seconds=self.seconds)
                    )
                    slots[task.pk] = (self.seconds + runtime(task), task)
                    self.starts.append((self.seconds, task.user_id))

                    # A start does not change the order of the tasks that wait, with a renumbering
                    # and with no renumbering. The renumbering writes rows only if the task was
                    # not the first: the user of the first task had the maximum number of slots.
                    waiting.remove(task.pk)
                    assert self.waiting_ids() == waiting
                    self.fractionwritten_start.append(self.renumber(slots))
                    assert self.waiting_ids() == waiting, "a renumbering after a start changed the order"

                if not slots:
                    if not Task.queued().exists():
                        return
                    # Each task that is not finished waits for a new attempt. The task runner
                    # renumbers the queue again after its longest interval.
                    idlepasses += 1
                    assert idlepasses < 1000, "no task of the queue can start"
                    self.seconds += taskqueue.RECALC_MAX_INTERVAL_SECONDS
                    continue

                taskid = min(slots, key=lambda key: slots[key][0])
                started = Task.objects.get(pk=taskid).starttimestamp
                assert started is not None
                self.seconds, task = slots.pop(taskid)
                # the end of the attempt, as do_task records it
                ended = self.clock + dt.timedelta(seconds=self.seconds)
                taskqueue.charge_usage(task.user_id, (ended - started).total_seconds(), when=ended)
                if task.user_id not in self.always_fail:
                    Task.objects.filter(pk=taskid).update(finishtimestamp=ended)
                else:
                    attempts = Task.objects.get(pk=taskid).attempt_count
                    wait = dt.timedelta(seconds=taskqueue.retry_wait_seconds(attempts))
                    Task.objects.filter(pk=taskid).update(retry_after=ended + wait)

    def started_by(self, user: User, *, first: int | None = None) -> int:
        return sum(1 for _, userid in self.starts[:first] if userid == user.pk)

    def test_users_with_equal_usage_get_equal_numbers_of_slots(self) -> None:
        anna, ben, cara = self.users[:3]
        for user in (anna, ben, cara):
            for _ in range(12):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        self.simulate(numslots=6, maxuserslots=6, runtime=lambda _task: 600.0)

        assert len(self.starts) == 36
        # each group of three starts has one start of each user
        for group in itertools.batched(self.starts, 3, strict=True):
            assert {userid for _, userid in group} == {anna.pk, ben.pk, cara.pk}, self.starts
        assert [self.started_by(user, first=6) for user in (anna, ben, cara)] == [2, 2, 2]

    def test_a_batch_of_a_user_with_no_usage_gets_the_maximum_number_of_slots_and_no_more(self) -> None:
        anna, ben = self.users[:2]
        FairShareQueueTests.add_usage(ben, hours=10)
        for user in (ben, anna):
            for _ in range(20):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        self.simulate(numslots=6, maxuserslots=4, runtime=lambda _task: 600.0, maxstarts=18)

        # anna has no usage and gets 4 of the 6 slots. ben gets the 2 slots that anna cannot use.
        assert (self.started_by(anna, first=6), self.started_by(ben, first=6)) == (4, 2), self.starts
        assert (self.started_by(anna), self.started_by(ben)) == (12, 6), self.starts

    def test_one_user_uses_all_the_slots_when_no_other_user_has_a_task(self) -> None:
        anna = self.users[0]
        for _ in range(12):
            Task.objects.create(user=anna, ra=10.0, dec=20.0)

        self.simulate(numslots=6, maxuserslots=2, runtime=lambda _task: 600.0)

        # the maximum is 2, and no slot stays idle: 6 tasks start at the same time, two times
        assert [seconds for seconds, _ in self.starts] == [0.0] * 6 + [600.0] * 6, self.starts

    def test_a_user_with_much_usage_gets_the_slots_when_the_other_users_are_done(self) -> None:
        anna, ben = self.users[:2]
        FairShareQueueTests.add_usage(ben, hours=10)
        for _ in range(6):
            Task.objects.create(user=anna, ra=10.0, dec=20.0)
        for _ in range(12):
            Task.objects.create(user=ben, ra=10.0, dec=20.0)

        self.simulate(numslots=3, maxuserslots=3, runtime=lambda _task: 600.0)

        users = [userid for _, userid in self.starts]
        assert users == [anna.pk] * 6 + [ben.pk] * 12, users
        # ben uses all three slots after the last task of anna
        assert [seconds for seconds, _ in self.starts[6:9]] == [1200.0, 1200.0, 1200.0], self.starts

    def test_a_task_that_always_fails_does_not_keep_a_slot(self) -> None:
        anna, ben = self.users[:2]
        self.always_fail = {anna.pk}
        for _ in range(4):
            Task.objects.create(user=anna, ra=10.0, dec=20.0)
        for _ in range(10):
            Task.objects.create(user=ben, ra=10.0, dec=20.0)

        # an attempt that fails is short
        self.simulate(
            numslots=2,
            maxuserslots=2,
            runtime=lambda task: 5.0 if task.user_id == anna.pk else 600.0,
            maxstarts=100,
        )

        benstarts = [seconds for seconds, userid in self.starts if userid == ben.pk]
        assert len(benstarts) == 10, "all the tasks of ben started"
        # With two slots and no other user, the last two tasks of ben start after 2400 seconds.
        # The four tasks of anna fail again and again, and they delay ben by some attempts of 5
        # seconds: each task of anna waits longer before each new attempt.
        assert benstarts[-1] < 2400 + 300, self.starts
        # The failed attempts are not usage that puts anna behind ben: anna has the usage of
        # the real run time of the attempts only.
        assert taskqueue.usage_by_user()[anna.pk].seconds < 600, self.starts

    def test_the_usage_of_the_users_becomes_equal_and_a_finish_does_not_write_all_rows(self) -> None:
        # Unequal usage at the start, and run times from 100 to 880 seconds. The users have
        # finished tasks before the simulation, and thus each user has a mean run time.
        for user, hours in zip(self.users, (0.0, 1.0, 2.0, 3.0), strict=True):
            for _ in range(5):
                FairShareQueueTests.add_usage(user, hours=hours / 5 + 0.1)
            for _ in range(60):
                Task.objects.create(user=user, ra=10.0, dec=20.0)

        self.simulate(
            numslots=6,
            maxuserslots=3,
            runtime=lambda task: 100.0 + (task.pk * 7919) % 800,
            maxstarts=150,
        )

        # The user with the least usage gets the maximum number of slots first.
        assert self.started_by(self.users[0], first=6) == 3, self.starts
        # All four users have tasks that wait at the end. Their usage is then equal, with a
        # difference of some tasks: each start goes to the user with the least usage.
        usage = taskqueue.usage_by_user()
        seconds = sorted(usage[user.pk].seconds for user in self.users)
        assert seconds[-1] - seconds[0] < 4 * 900, seconds
        # A finish changes the keys of one user by the difference between the real run time and
        # the expected run time, and the tasks of the four users alternate in the order. Thus a
        # renumbering after a finish writes many rows, but not all of them. A renumbering after
        # a start writes few rows: the order does not change, and the positions keep their
        # values where possible.
        mean = sum(self.fractionwritten) / len(self.fractionwritten)
        assert mean < 0.75, mean
        mean_start = sum(self.fractionwritten_start) / len(self.fractionwritten_start)
        assert mean_start < 0.1, mean_start


class QueuePagesTests(TestCase):
    """The FAQ page and the API guide give the numbers of the queue from the constants that the queue uses."""

    def test_the_faq_page_tells_the_order_of_the_queue(self) -> None:
        content = self.client.get(reverse("faq")).content.decode()

        assert "In what order do the tasks in the queue start?" in content
        assert f"The server runs {runnerstatus.NUMSLOTS} tasks at one time" in content
        assert f"use a maximum of {runnerstatus.MAX_USER_SLOTS} slots" in content
        assert f"the run time of {taskqueue.USAGE_HALF_LIFE_DAYS} days ago counts half" in content
        assert f"the same effect as {round(taskqueue.WAIT_CREDIT * 60)} minutes less usage" in content
        assert f"less than {taskqueue.NEW_ACCOUNT_DAYS} days old" in content

    def test_the_faq_page_tells_that_a_person_can_have_one_account(self) -> None:
        content = self.client.get(reverse("faq")).content.decode()

        assert "Can I have more than one account?" in content
        assert "Each person can have only one account." in content
        assert "we will ban the accounts of that person" in content

    def test_the_api_guide_tells_the_order_of_the_queue(self) -> None:
        content = self.client.get(reverse("apiguide")).content.decode()

        assert f"the run time of {taskqueue.USAGE_HALF_LIFE_DAYS} days ago counts half" in content
        assert f"a maximum of {runnerstatus.MAX_USER_SLOTS} slots" in content
        assert "<code>queuedcount</code>" in content


class UsageAdminTests(TestCase):
    """The list of the users in the admin shows the usage and the tasks that wait or run of each user."""

    def setUp(self) -> None:
        staff = User.objects.create_superuser(username="root", email="root@example.com", password=None)
        self.users = {
            name: User.objects.create_user(username=name, email=f"{name}@example.com", password=None)
            for name in ("zz-old", "aa-heavy", "mm-middle")
        }
        # 12:00 UTC of today. The usage records and the list use this time, and thus the result
        # is the same when a test runs at midnight.
        self.now = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(12), tzinfo=dt.UTC)
        self.enterContext(mock.patch.object(forcephotadmin, "utcnow", return_value=self.now))
        self.enterContext(mock.patch.object(taskqueue, "utcnow", return_value=self.now))
        self.add_usage("aa-heavy", hours=100)
        self.add_usage("mm-middle", hours=2.5)
        # run time of two half-lives ago is not in the run time column, and it counts a quarter
        self.add_usage("zz-old", hours=40, days_ago=2 * taskqueue.USAGE_HALF_LIFE_DAYS)

        # two tasks that wait and one task that runs
        FairShareQueueTests.add_queued(self.users["mm-middle"], 2)
        Task.objects.create(user=self.users["mm-middle"], ra=10.0, dec=20.0, starttimestamp=timezone.now())
        FairShareQueueTests.add_queued(self.users["zz-old"], 1)
        # a finished task and an archived task are not in the queue
        Task.objects.create(user=self.users["aa-heavy"], ra=10.0, dec=20.0, finishtimestamp=timezone.now())
        Task.objects.create(user=self.users["aa-heavy"], ra=10.0, dec=20.0, is_archived=True)
        self.client.force_login(staff)

    def add_usage(self, name: str, hours: float, *, days_ago: float = 0.0) -> None:
        """Add one attempt of the user that ran for this number of hours and ended this number of days ago."""
        when = self.now - dt.timedelta(days=days_ago)
        taskqueue.charge_usage(self.users[name].pk, hours * 3600, when=when)

    def changelist(self, sortby: str | None = None, *, descending: bool = True) -> t.Any:
        """Return the list of the users, sorted by a click on the header of this column."""
        url = reverse("admin:auth_user_changelist")
        params = {}
        if sortby is not None:
            modeladmin = admin.site.get_model_admin(User)
            request = RequestFactory().get(url)
            # the column is after the selection box and the columns of the stock list
            column = list(modeladmin.get_list_display(request)).index(sortby) + 1
            params["o"] = f"-{column}" if descending else f"{column}"
        response = self.client.get(url, params)
        assert response.status_code == 200, response.status_code
        return response

    def names(self, sortby: str, *, descending: bool = True) -> list[str]:
        response = self.changelist(sortby, descending=descending)
        return [user.username for user in response.context["cl"].result_list]

    def test_the_list_shows_the_run_time_the_usage_and_the_queued_tasks(self) -> None:
        response = self.changelist()

        content = response.content.decode()
        assert f"Run time ({taskqueue.USAGE_HALF_LIFE_DAYS} days)" in content
        assert "Usage in the queue" in content
        assert "Tasks that wait or run" in content
        rows = {user.username: user for user in response.context["cl"].result_list}
        modeladmin = response.context["cl"].model_admin
        with CaptureQueriesContext(connection) as queries:
            shown = {
                name: (modeladmin.usage_runtime(row), modeladmin.usage_decayed(row), modeladmin.queued_tasks(row))
                for name, row in rows.items()
            }
        assert len(queries) == 0, "a column made a query for a row"
        assert shown == {
            "aa-heavy": ("100.0 h", "100.0 h", 0),
            "mm-middle": ("2.5 h", "2.5 h", 3),
            "zz-old": ("0.0 h", "10.0 h", 1),
            "root": ("0.0 h", "0.0 h", 0),
        }, shown

    def test_the_usage_is_the_usage_that_the_queue_order_uses(self) -> None:
        # days that are not a multiple of the half-life, the two ends of the days that the usage
        # includes, and a day before them
        for name, hours, days_ago in (
            ("aa-heavy", 7.0, 1),
            ("mm-middle", 11.0, 3),
            ("mm-middle", 5.0, taskqueue.USAGE_HALF_LIFE_DAYS + 3),
            ("zz-old", 13.0, taskqueue.USAGE_RETENTION_DAYS),
            ("zz-old", 99.0, taskqueue.USAGE_RETENTION_DAYS + 1),
        ):
            self.add_usage(name, hours=hours, days_ago=days_ago)

        rows = {user.username: user for user in self.changelist().context["cl"].result_list}

        usage = taskqueue.usage_by_user()
        for name, user in self.users.items():
            expected = usage[user.pk].seconds
            assert expected > 0.0, name
            assert abs(rows[name].usage_decayed_sum - expected) < 1e-9 * expected, (name, expected)

    def test_a_click_on_a_header_sorts_the_list_by_that_column(self) -> None:
        assert self.names("usage_runtime")[:2] == ["aa-heavy", "mm-middle"]
        # the order by username, which is the order of the stock list, has a different end
        assert self.names("usage_runtime", descending=False)[-2:] == ["mm-middle", "aa-heavy"]
        assert self.names("usage_decayed")[:3] == ["aa-heavy", "zz-old", "mm-middle"]
        assert self.names("usage_decayed", descending=False)[-3:] == ["mm-middle", "zz-old", "aa-heavy"]
        assert self.names("queued_tasks")[:2] == ["mm-middle", "zz-old"]
        assert self.names("queued_tasks", descending=False)[-2:] == ["zz-old", "mm-middle"]

    def test_a_click_on_the_date_joined_header_sorts_the_list_by_the_date_of_the_registration(self) -> None:
        # The users of setUp have almost the same date. The order of the dates here is not the
        # order of the usernames and not the order of the ids.
        now = timezone.now()
        for name, days_ago in (("mm-middle", 300), ("root", 200), ("zz-old", 100), ("aa-heavy", 1)):
            User.objects.filter(username=name).update(date_joined=now - dt.timedelta(days=days_ago))

        response = self.changelist()
        assert "Date joined" in response.content.decode()
        # The address of a sorted list has the position of the column. The column of the date is
        # thus the last column, and the columns before it keep their positions.
        columns = list(response.context["cl"].list_display)
        assert columns[-4:] == ["usage_runtime", "usage_decayed", "queued_tasks", "date_joined"], columns
        assert self.names("date_joined") == ["aa-heavy", "zz-old", "root", "mm-middle"]
        assert self.names("date_joined", descending=False) == ["mm-middle", "root", "zz-old", "aa-heavy"]


class AdminUserTasksTests(TestCase):
    """The page of a user in the admin shows the usage, the number of the tasks, and the last tasks of the user."""

    def setUp(self) -> None:
        self.staff = User.objects.create_superuser(username="root", email="root@example.com", password=None)
        self.user = User.objects.create_user(username="observer", email="observer@example.com", password=None)
        self.other = User.objects.create_user(username="other", email="other@example.com", password=None)
        self.url = reverse("admin:auth_user_change", args=[self.user.pk])
        self.client.force_login(self.staff)

    def page(self) -> str:
        response = self.client.get(self.url)
        assert response.status_code == 200, response.status_code
        return response.content.decode()

    @staticmethod
    def task_ids(page: str) -> list[int]:
        """Return the ids of the tasks in the list of the last tasks, from the top of the list."""
        prefix = reverse("admin:forcephot_task_changelist")
        return [
            int(taskid) for taskid in re.findall(rf'<td><a href="{re.escape(prefix)}(\d+)/change/">\1</a></td>', page)
        ]

    @staticmethod
    def long_text_cell(text: str) -> str:
        """Return a cell of the table of the tasks that shows text from outside of the server."""
        return f'<td style="{LONG_TEXT_STYLE}">{text}</td>'

    def page_at(self, now: dt.datetime) -> str:
        """Return the page for a request at this time, with a task runner that writes its status."""
        with (
            mock.patch.object(forcephotadmin, "utcnow", return_value=now),
            mock.patch.object(taskqueue, "utcnow", return_value=now),
            mock.patch.object(runnerstatus, "runner_is_stale", return_value=False),
        ):
            return self.page()

    def test_the_page_shows_the_totals_and_the_last_tasks_from_the_newest(self) -> None:
        # 12:00 UTC of today. The usage records and the page use this time, and thus the result
        # is the same when the test runs at midnight.
        now = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(12), tzinfo=dt.UTC)
        finished = [
            Task.objects.create(user=self.user, ra=10.0, dec=20.0, starttimestamp=now, finishtimestamp=now)
            for _ in range(9)
        ]
        archived = Task.objects.create(user=self.user, ra=10.0, dec=20.0, finishtimestamp=now, is_archived=True)
        # the task runner writes the start time, the count, and the marker at the start of an attempt
        running = Task.objects.create(
            user=self.user, ra=10.0, dec=20.0, starttimestamp=now, attempt_count=1, attempt_open=True
        )
        waiting = FairShareQueueTests.add_queued(self.user, 2)
        FairShareQueueTests.add_queued(self.other, 3)
        taskqueue.charge_usage(self.user.pk, 2.5 * 3600, when=now)
        # run time of two half-lives ago is not in the run time field, and it counts a quarter
        old = now - dt.timedelta(days=2 * taskqueue.USAGE_HALF_LIFE_DAYS)
        taskqueue.charge_usage(self.user.pk, 4 * 3600, when=old)

        page = self.page_at(now)

        assert re.search(r"Run time \(\d+ days\):</label>\s*<div class=\"readonly\">2.5 h</div>", page), "run time"
        assert re.search(r"Usage in the queue:</label>\s*<div class=\"readonly\">3.5 h</div>", page), "usage"
        # the tasks that wait or run, and then all the tasks of the user
        assert re.search(r"Tasks that wait or run:</label>\s*<div class=\"readonly\">3</div>", page), "wait or run"
        assert re.search(r"Tasks in the database:</label>\s*<div class=\"readonly\">13 \(<a ", page), "total"
        assert f"Last {LAST_TASKS_COUNT} tasks" in page
        expected = [task.pk for task in (*finished, archived, running, *waiting)][::-1][:LAST_TASKS_COUNT]
        assert self.task_ids(page) == expected, self.task_ids(page)
        assert self.long_text_cell("finished, archived") in page
        assert self.long_text_cell("running") in page
        assert self.long_text_cell("queued") in page

    def test_a_task_with_an_open_attempt_does_not_run_while_the_task_runner_is_stopped(self) -> None:
        # A stop of the task runner leaves the marker of the attempt on the task in its slot. The
        # next task runner removes the marker; see taskrunner.main.open_attempts.
        Task.objects.create(
            user=self.user, ra=10.0, dec=20.0, starttimestamp=timezone.now(), attempt_count=1, attempt_open=True
        )

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            page = self.page()

        assert self.long_text_cell("running (the task runner is not active)") in page
        assert self.long_text_cell("running") not in page

    def test_the_list_shows_the_data_of_each_task(self) -> None:
        submitted = dt.datetime(2026, 3, 4, 5, 6, 7, tzinfo=dt.UTC)
        Task.objects.create(
            user=self.user,
            mpc_name="Ceres",
            timestamp=submitted,
            from_api=True,
            request_type=Task.RequestType.IMGSTACK,
            finishtimestamp=submitted + dt.timedelta(days=1),
            error_msg="No data",
        )

        page = self.page()

        # The table of the locations shows the same time for the last task of a location. Thus
        # the time is here with the cells that are before and after it in the row of the task.
        assert (
            "</a></td><td>4 Mar 2026, 5:06 a.m.</td><td>Solar System object image stack</td>"
            + self.long_text_cell("MPC[Ceres]")
            + "<td>API</td>"
            + self.long_text_cell("finished, error: No data")
        ) in page

    def test_a_task_that_waits_for_a_new_attempt_is_not_a_task_that_runs(self) -> None:
        # The end of an attempt that did not finish the task removes the marker of the attempt.
        # The start time of that attempt stays; see taskrunner.main.record_attempt_end.
        now = timezone.now()
        task = Task.objects.create(
            user=self.user,
            ra=10.0,
            dec=20.0,
            starttimestamp=now - dt.timedelta(hours=1),
            attempt_count=2,
            attempt_open=False,
            retry_after=now + dt.timedelta(hours=1),
        )

        page = self.page()

        assert self.long_text_cell("queued, attempts: 2") in page
        assert ">running" not in page
        # the list of the tasks and the page of the task show this text
        assert " queued " in str(task), str(task)
        assert " running " not in str(task), str(task)

    def test_an_error_message_keeps_its_line_breaks(self) -> None:
        # the task runner can store the first lines of a text file as the error message
        Task.objects.create(
            user=self.user, ra=10.0, dec=20.0, finishtimestamp=timezone.now(), error_msg="line 1\nline 2"
        )

        page = self.page()

        # the style of the cell makes the browser show the line break
        assert "white-space: pre-line" in LONG_TEXT_STYLE
        assert self.long_text_cell("finished, error: line 1\nline 2") in page

    def test_the_text_of_a_task_is_not_markup_on_the_page(self) -> None:
        # the name of the target comes from the user, and the error message can contain it
        markup = "<script>alert(1)</script>"
        Task.objects.create(user=self.user, mpc_name=markup, finishtimestamp=timezone.now(), error_msg=markup)

        page = self.page()

        assert markup not in page
        assert page.count("&lt;script&gt;alert(1)&lt;/script&gt;") == 2

    def test_the_link_of_the_total_shows_the_tasks_of_this_user_only(self) -> None:
        tasks = FairShareQueueTests.add_queued(self.user, 2)
        FairShareQueueTests.add_queued(self.other, 1)

        link = re.search(r'<a href="([^"]+)">show the list</a>', self.page())
        assert link is not None
        response = self.client.get(link[1].replace("&amp;", "&"))

        assert response.status_code == 200, response.status_code
        changelist = response.context["cl"]
        assert {task.pk for task in changelist.result_list} == {task.pk for task in tasks}
        # the list shows that it does not have all the tasks, and how to get all of them
        assert changelist.has_active_filters
        page = response.content.decode()
        assert "By user" in page
        assert re.search(r'<li class="selected">\s*<a href="[^"]*">observer</a>', page), "the selected user"
        assert "Clear all filters" in page

    def test_the_list_of_the_tasks_has_no_user_filter_without_a_user_in_the_request(self) -> None:
        # a choice for each user is too long for the side of the page
        FairShareQueueTests.add_queued(self.user, 2)
        FairShareQueueTests.add_queued(self.other, 1)

        response = self.client.get(reverse("admin:forcephot_task_changelist"))

        assert response.status_code == 200, response.status_code
        assert len(response.context["cl"].result_list) == 3
        assert not response.context["cl"].has_filters
        assert "By user" not in response.content.decode()

    def test_a_user_filter_with_no_such_user_shows_no_task(self) -> None:
        FairShareQueueTests.add_queued(self.user, 2)

        # an id with no user, a value that is not a number, and a digit that is not a number for the database
        for value in ("999999", "observer", "\u00b2", ""):
            response = self.client.get(reverse("admin:forcephot_task_changelist"), {"user": value})

            assert response.status_code == 200, (value, response.status_code)
            assert list(response.context["cl"].result_list) == [], value
            assert "Unknown user" in response.content.decode(), value

    def test_a_user_with_no_task_has_a_total_of_zero(self) -> None:
        page = self.page()

        assert re.search(r"Tasks in the database:</label>\s*<div class=\"readonly\">0 \(<a ", page), "total"
        assert page.count("The user has no task in the database.") == 2, "locations and last tasks"

    def test_the_number_of_the_queries_does_not_increase_with_the_number_of_the_tasks(self) -> None:
        FairShareQueueTests.add_queued(self.user, 1)
        # The first page of a process makes one more query: Django reads the content type of the
        # user model and keeps it for the process. This page is thus not in a count.
        self.page()
        with CaptureQueriesContext(connection) as one_task:
            self.page()

        FairShareQueueTests.add_queued(self.user, LAST_TASKS_COUNT + 2)
        with CaptureQueriesContext(connection) as many_tasks:
            page = self.page()

        assert len(self.task_ids(page)) == LAST_TASKS_COUNT
        assert len(many_tasks) == len(one_task), (len(one_task), len(many_tasks))

    def test_a_staff_member_who_can_only_view_users_does_not_get_the_data_of_the_tasks(self) -> None:
        FairShareQueueTests.add_queued(self.user, 2)
        viewer = User.objects.create_user(username="viewer", email="viewer@example.com", password=None, is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_user"))
        self.client.force_login(viewer)

        page = self.page()

        # the list of the users shows these values to this staff member also
        assert "Usage in the queue" in page
        assert re.search(r"Tasks that wait or run:</label>\s*<div class=\"readonly\">2</div>", page), "wait or run"
        assert "Tasks in the database" not in page
        assert f"Last {LAST_TASKS_COUNT} tasks" not in page
        assert "Locations of the tasks" not in page
        assert "RA Dec" not in page

        viewer.user_permissions.add(Permission.objects.get(codename="view_task"))
        assert self.task_ids(self.page()), "the permission to view the tasks did not show the tasks"

    def test_the_page_shows_the_locations_of_the_tasks_from_the_most_tasks(self) -> None:
        old = dt.datetime(2026, 1, 2, 3, 4, 5, tzinfo=dt.UTC)
        new = dt.datetime(2026, 6, 7, 8, 9, 10, tzinfo=dt.UTC)

        def tasks(count: int, country_code: str | None, region: str | None, timestamp: dt.datetime) -> None:
            for _ in range(count):
                Task.objects.create(
                    user=self.user, ra=1.0, dec=2.0, country_code=country_code, region=region, timestamp=timestamp
                )

        tasks(1, "US", "HI", old)
        tasks(2, "US", "HI", new)
        tasks(2, "GB", "NIR", old)
        # The forms of an unknown location are one location. GeoIP gives the code "XK" to an
        # address in Kosovo, and pycountry does not know that code.
        tasks(1, None, None, old)
        tasks(1, "XK", None, old)
        tasks(2, "XX", None, new)
        # a task of a different user is not in the list
        Task.objects.create(user=self.other, ra=1.0, dec=2.0, country_code="FR", region=None)

        page = self.page()

        rows = re.findall(r"<tr><td>([^<]*)</td><td>(\d+)</td><td>([^<]*)</td></tr>", page)
        when = {date: formats.localize(timezone.localtime(date)) for date in (old, new)}
        assert rows == [
            ("Unknown", "4", when[new]),
            ("Hawaii, United States", "3", when[new]),
            ("Northern Ireland, United Kingdom", "2", when[old]),
        ], rows

    def test_the_list_of_the_locations_has_a_maximum_length(self) -> None:
        codes = [country.alpha_2 for country in list(pycountry.countries)[: TASK_LOCATIONS_COUNT + 3]]
        for index, code in enumerate(codes):
            # the first countries have more tasks, and they are thus in the list
            for _ in range(2 if index < TASK_LOCATIONS_COUNT else 1):
                Task.objects.create(user=self.user, ra=1.0, dec=2.0, country_code=code)

        page = self.page()

        rows = re.findall(r"<tr><td>([^<]*)</td><td>(\d+)</td><td>[^<]*</td></tr>", page)
        assert len(rows) == TASK_LOCATIONS_COUNT + 1, rows
        assert all(tasks == "2" for _name, tasks in rows[:-1]), rows
        assert rows[-1] == ("Other locations (3)", "3"), rows

    def test_one_location_above_the_maximum_has_a_row_of_its_own(self) -> None:
        codes = [country.alpha_2 for country in list(pycountry.countries)[: TASK_LOCATIONS_COUNT + 1]]
        for code in codes:
            Task.objects.create(user=self.user, ra=1.0, dec=2.0, country_code=code)

        page = self.page()

        rows = re.findall(r"<tr><td>([^<]*)</td><td>(\d+)</td><td>[^<]*</td></tr>", page)
        assert len(rows) == TASK_LOCATIONS_COUNT + 1, rows
        assert "Other locations" not in page

    def test_the_list_of_the_locations_includes_a_maximum_number_of_tasks(self) -> None:
        # the query for the locations reads the row of each task that it counts
        for code in ("FR", "FR", "DE", "DE", "DE"):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0, country_code=code)
        note = "The list includes only the newest 3 tasks of the user."

        with mock.patch.object(forcephotadmin, "TASK_LOCATIONS_TASKS", 3):
            page = self.page()
        rows = re.findall(r"<tr><td>([^<]*)</td><td>(\d+)</td><td>[^<]*</td></tr>", page)
        assert rows == [("Unknown, Germany", "3")], rows
        assert note in page

        # the list has no note when it includes all the tasks of the user
        with mock.patch.object(forcephotadmin, "TASK_LOCATIONS_TASKS", 5):
            page = self.page()
        rows = re.findall(r"<tr><td>([^<]*)</td><td>(\d+)</td><td>[^<]*</td></tr>", page)
        assert rows == [("Unknown, Germany", "3"), ("Unknown, France", "2")], rows
        assert "The list includes only" not in page

    def test_the_page_tells_why_an_account_is_inactive(self) -> None:
        active = "The account does not wait for the verification of its email address."
        waits = "The account waits for the verification of its email address."
        other_cause = "The account is inactive, and it does not wait for the verification of its email address."
        assert active in self.page()

        # a registration: the account is inactive, and the row has the date of the last verification link
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        PendingEmailVerification.objects.create(user=self.user, created=dt.datetime(2026, 5, 6, 7, 8, 9, tzinfo=dt.UTC))
        page = self.page()
        # The text of the date ends with a full stop ("a.m."). The date is thus not at the end
        # of a sentence.
        assert f"{waits} On 6 May 2026, 7:08 a.m., the server made the last verification link." in page

        # an administrator made the account inactive
        PendingEmailVerification.objects.filter(user=self.user).delete()
        page = self.page()
        assert other_cause in page
        assert waits not in page

        # an account that is active does not wait, with or without the row; see views.awaiting_verification
        User.objects.filter(pk=self.user.pk).update(is_active=True)
        PendingEmailVerification.objects.create(user=self.user)
        page = self.page()
        assert active in page
        assert waits not in page

    def test_a_form_with_an_error_shows_the_account_state_of_the_database(self) -> None:
        # After a POST with an error, the object of the page has the "Active" value of the form.
        waits = "The account waits for the verification of its email address."
        User.objects.filter(pk=self.user.pk).update(is_active=False)
        PendingEmailVerification.objects.create(user=self.user)
        joined = timezone.localtime(self.user.date_joined)

        response = self.client.post(
            self.url,
            {
                "username": "observer",
                "email": "not an address",
                "is_active": "on",
                "date_joined_0": f"{joined:%Y-%m-%d}",
                "date_joined_1": f"{joined:%H:%M:%S}",
            },
        )

        assert response.status_code == 200, response.status_code
        page = response.content.decode()
        assert "Enter a valid email address." in page
        assert not User.objects.get(pk=self.user.pk).is_active
        assert waits in page

    def test_the_form_of_the_page_saves_a_change_of_the_user(self) -> None:
        # the sections of GroupUserAdmin show only read-only fields, and the form needs no value for them
        FairShareQueueTests.add_queued(self.user, 1)
        joined = timezone.localtime(self.user.date_joined)

        response = self.client.post(
            self.url,
            {
                "username": "observer",
                "email": "new@example.com",
                "date_joined_0": f"{joined:%Y-%m-%d}",
                "date_joined_1": f"{joined:%H:%M:%S}",
            },
        )

        assert response.status_code == 302, response.content.decode()
        self.user.refresh_from_db()
        assert self.user.email == "new@example.com"

    def test_the_page_that_adds_a_user_has_no_usage_and_no_tasks(self) -> None:
        response = self.client.get(reverse("admin:auth_user_add"))

        assert response.status_code == 200, response.status_code
        page = response.content.decode()
        assert "Usage in the queue" not in page
        assert "Tasks that wait or run" not in page


class ShortTermStatsLoadTests(TestCase):
    """The stats page gives the use of the slots and the demand of the last seven days."""

    def setUp(self) -> None:
        # the view keeps its answer for 15 minutes, and the cache is the same for all tests of a process
        caches["usagestats"].clear()
        self.user = User.objects.create_user(username="statsload", email="statsload@example.com", password=None)
        # the time of the request: 12:00 UTC of today
        self.now = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(12), tzinfo=dt.UTC)

    def page(self) -> str:
        with mock.patch.object(views, "utcnow", return_value=self.now), mock.patch.object(runnerstatus, "NUMSLOTS", 2):
            response = self.client.get(reverse("statsshortterm"))
        assert response.status_code == 200, response.status_code
        return response.content.decode()

    def test_the_use_of_the_slots_comes_from_the_usage_records(self) -> None:
        # The records of today and of the six days before it are 6.5 days at 12:00 UTC. Two slots
        # have 13 slot-days in that time, and the attempts ran for 6.5 slot-days.
        slotday = 86400.0
        taskqueue.charge_usage(self.user.pk, 4 * slotday, when=self.now - dt.timedelta(days=6))
        taskqueue.charge_usage(self.user.pk, 2.5 * slotday, when=self.now)
        # a record of the day before the window is not in the use
        taskqueue.charge_usage(self.user.pk, 9 * slotday, when=self.now - dt.timedelta(days=7))

        assert "Use of the task runner slots: 50.0%" in self.page()

    def test_the_demand_uses_the_run_time_of_the_tasks_that_finished_in_the_window(self) -> None:
        def task(submitted_days_ago: float, runhours: float | None) -> None:
            submitted = self.now - dt.timedelta(days=submitted_days_ago)
            started = None if runhours is None else submitted + dt.timedelta(hours=1)
            finished = None if started is None or runhours is None else started + dt.timedelta(hours=runhours)
            Task.objects.create(
                user=self.user, ra=1.0, dec=2.0, timestamp=submitted, starttimestamp=started, finishtimestamp=finished
            )

        # four requests in the window: two finished, with short run times, and two wait
        task(3, 30)
        task(3, 50)
        task(2, None)
        task(1, None)
        # a long task from before the window finished in the window
        task(10, 100)

        content = self.page()

        # The mean run time of the three tasks that finished in the window is 60 hours. The four
        # requests thus need 240 hours, and two slots have 336 hours in seven days. The mean of
        # the two finished requests of the window is 40 hours, which gives 47.6 %.
        assert "Average run time of a task: 2.5 days" in content, content
        assert "as a part of the capacity): 71.4%" in content, content

    def test_the_page_has_no_demand_when_no_task_finished(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, timestamp=self.now - dt.timedelta(days=1))

        content = self.page()

        assert "as a part of the capacity): -" in content, content
        assert "Average run time of a task: -" in content, content
        assert "Use of the task runner slots: 0.0%" in content, content
        assert "(median, 90th percentile): -" in content, content

    def finished_task(
        self, submitted_days_ago: float, waithours: float, runhours: float = 1.0, **kwargs: t.Any
    ) -> None:
        submitted = self.now - dt.timedelta(days=submitted_days_ago)
        started = submitted + dt.timedelta(hours=waithours)
        Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            timestamp=submitted,
            starttimestamp=started,
            finishtimestamp=started + dt.timedelta(hours=runhours),
            **{"userqueuedtasks_on_submit": 0} | kwargs,
        )

    def test_the_wait_times_are_from_the_tasks_that_finished_in_the_window(self) -> None:
        self.finished_task(2, waithours=1)
        self.finished_task(2, waithours=3, userqueuedtasks_on_submit=3)
        # A request from before the window waited for five days, and it finished in the window.
        # The tasks that were submitted in the window and are finished do not include it.
        self.finished_task(9, waithours=120)
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, timestamp=self.now - dt.timedelta(days=1))

        content = self.page()

        assert "for all tasks (median, 90th percentile): 3.0 h, 5.0 days" in content, content
        assert "no other unfinished task (median, 90th percentile): 60.0 min, 5.0 days" in content, content

    def test_a_duration_has_the_unit_that_gives_a_short_number(self) -> None:
        durations = [views.duration_str(seconds) for seconds in (0.4, 99, 100, 5999, 6000, 172799, 172800)]

        assert durations == ["0 s", "99 s", "1.7 min", "100.0 min", "1.7 h", "48.0 h", "2.0 days"], durations

    def test_a_percentile_is_one_of_the_values(self) -> None:
        values = [1.0, 2.0, 3.0, 4.0, 5.0, 6.0, 7.0, 8.0, 9.0, 10.0]

        assert views.percentile(values, 0.5) == 5.0
        assert views.percentile(values, 0.9) == 9.0
        assert views.percentile([7.0], 0.9) == 7.0
        assert views.percentile([], 0.5) is None


class UsageRecordsMigrationTests(TestCase):
    def test_the_migration_fills_the_usage_records_from_the_finished_tasks(self) -> None:
        migration = importlib.import_module("atlasserver.forcephot.migrations.0012_fill_usage_records")
        user = User.objects.create_user(username="filled", email="filled@example.com", password=None)
        today = dt.datetime.combine(timezone.now().astimezone(dt.UTC).date(), dt.time(12), tzinfo=dt.UTC)

        def finished(days_ago: int, seconds: float, **kwargs: t.Any) -> None:
            end = today - dt.timedelta(days=days_ago)
            start = end - dt.timedelta(seconds=seconds)
            Task.objects.create(user=user, ra=1.0, dec=2.0, starttimestamp=start, finishtimestamp=end, **kwargs)

        finished(1, 100)
        finished(1, 200, is_archived=True)
        finished(3, 50)
        # the migration has its own number of days, which does not follow the constant of the queue
        finished(migration.USAGE_RETENTION_DAYS + 2, 999)
        # a task in the queue and a task in a slot have no run time
        Task.objects.create(user=user, ra=1.0, dec=2.0)
        Task.objects.create(user=user, ra=1.0, dec=2.0, starttimestamp=today)

        migration.fill_usage_records(django_apps, mock.Mock(connection=connection))

        records = sorted(UsageDay.objects.values_list("user_id", "day", "seconds", "tasks"))
        assert records == [
            (user.pk, today.date() - dt.timedelta(days=3), 50.0, 1),
            (user.pk, today.date() - dt.timedelta(days=1), 300.0, 2),
        ], records

    def test_the_fill_keeps_a_table_that_has_records(self) -> None:
        migration = importlib.import_module("atlasserver.forcephot.migrations.0012_fill_usage_records")
        user = User.objects.create_user(username="refilled", email="refilled@example.com", password=None)
        end = timezone.now() - dt.timedelta(hours=1)
        Task.objects.create(
            user=user, ra=1.0, dec=2.0, starttimestamp=end - dt.timedelta(seconds=100), finishtimestamp=end
        )
        taskqueue.charge_usage(user.pk, 100.0, when=end)

        # the reverse of the migration keeps the records, and thus the fill can run a second time
        migration.fill_usage_records(django_apps, mock.Mock(connection=connection))

        records = list(UsageDay.objects.values_list("user_id", "seconds", "tasks"))
        assert records == [(user.pk, 100.0, 1)], records

    def test_the_fill_is_not_in_the_migration_that_makes_the_table(self) -> None:
        # MariaDB does not undo a new table when a later operation of the same migration fails,
        # and a second run of that migration then stops at the table
        schema = importlib.import_module("atlasserver.forcephot.migrations.0011_usage_day")
        fill = importlib.import_module("atlasserver.forcephot.migrations.0012_fill_usage_records")

        assert not any(isinstance(op, RunPython) for op in schema.Migration.operations)
        assert [type(op) for op in fill.Migration.operations] == [RunPython]


class HighPriorityGroupMigrationTests(TestCase):
    def test_the_migration_makes_the_group_one_time(self) -> None:
        migration = importlib.import_module("atlasserver.forcephot.migrations.0010_high_priority_group")
        assert migration.HIGH_PRIORITY_GROUP == taskqueue.HIGH_PRIORITY_GROUP
        Group.objects.filter(name=taskqueue.HIGH_PRIORITY_GROUP).delete()

        for _ in range(2):
            migration.make_priority_group(django_apps, mock.Mock(connection=connection))

        assert Group.objects.filter(name=taskqueue.HIGH_PRIORITY_GROUP).count() == 1


class GroupMembersAdminTests(TestCase):
    """The page of a group in the admin shows the members of the group and changes them."""

    def setUp(self) -> None:
        self.admin = User.objects.create_superuser(username="root", email="root@example.com", password=None)
        self.member = User.objects.create_user(username="oldmember", email="old@example.com", password=None)
        self.other = User.objects.create_user(username="newmember", email="findme@example.com", password=None)
        self.group = Group.objects.get_or_create(name=taskqueue.HIGH_PRIORITY_GROUP)[0]
        self.member.groups.add(self.group)
        self.url = reverse("admin:auth_group_change", args=[self.group.pk])

    def test_the_page_shows_the_members_and_not_the_other_users(self) -> None:
        self.client.force_login(self.admin)

        content = self.client.get(self.url).content.decode()

        assert "oldmember" in content
        assert "newmember" not in content, "the page must not hold the full table of users"

    def test_a_post_adds_a_user_and_removes_a_user(self) -> None:
        self.client.force_login(self.admin)

        response = self.client.post(self.url, {"name": self.group.name, "members": [self.other.pk]})

        assert response.status_code == 302, response.content.decode()[:2000]
        assert taskqueue.priority_userids() == {self.other.pk}

    def test_a_post_with_no_member_makes_the_group_empty(self) -> None:
        self.client.force_login(self.admin)

        response = self.client.post(self.url, {"name": self.group.name})

        assert response.status_code == 302, response.status_code
        assert taskqueue.priority_userids() == set()

    def test_a_new_group_can_get_members(self) -> None:
        self.client.force_login(self.admin)

        response = self.client.post(reverse("admin:auth_group_add"), {"name": "testers", "members": [self.other.pk]})

        assert response.status_code == 302, response.status_code
        assert list(User.objects.filter(groups__name="testers")) == [self.other]

    def test_the_search_of_the_field_finds_a_user_by_email(self) -> None:
        self.client.force_login(self.admin)

        response = self.client.get(
            reverse("admin:autocomplete"),
            {"app_label": "auth", "model_name": "user_groups", "field_name": "user", "term": "findme"},
        )

        assert response.status_code == 200, response.status_code
        assert [row["text"] for row in response.json()["results"]] == ["newmember"]

    def staff_with(self, *codenames: str) -> User:
        staff = User.objects.create_user(username="staffer", email="s@example.com", password=None, is_staff=True)
        staff.user_permissions.add(*Permission.objects.filter(codename__in=codenames))
        self.client.force_login(staff)
        return staff

    def test_a_staff_user_who_cannot_change_groups_cannot_change_the_members(self) -> None:
        # is_staff also marks the accounts that see the tasks of other users. Such an account
        # must not be able to add itself to the group.
        staff = self.staff_with("view_group")

        # the page has no field for the members, and thus it does not show an incorrect "None"
        response = self.client.get(self.url)
        assert response.status_code == 200
        assert "Members" not in response.content.decode()

        response = self.client.post(self.url, {"name": self.group.name, "members": [staff.pk]})

        assert response.status_code == 403, response.status_code
        assert taskqueue.priority_userids() == {self.member.pk}

    def test_a_staff_user_who_cannot_change_users_cannot_change_the_members(self) -> None:
        # A group gives its permissions to its members. A user who can change only groups must
        # not be able to join a group.
        staff = self.staff_with("change_group", "view_group")

        assert "Members" not in self.client.get(self.url).content.decode()

        response = self.client.post(self.url, {"name": self.group.name, "members": [staff.pk]})

        # the change of the group itself is permitted, and the members stay as they were
        assert response.status_code == 302, response.status_code
        assert taskqueue.priority_userids() == {self.member.pk}

    def test_a_staff_user_who_can_change_groups_and_users_can_change_the_members(self) -> None:
        self.staff_with("change_group", "view_group", "change_user", "view_user")

        assert "Members" in self.client.get(self.url).content.decode()

        response = self.client.post(self.url, {"name": self.group.name, "members": [self.other.pk]})

        assert response.status_code == 302, response.status_code
        assert taskqueue.priority_userids() == {self.other.pk}


class EmailChangeTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="emailchanger", email="old@example.com", password="testpassword123"
        )
        # the confirmation send is rate limited per account, in a locmem cache that outlives the
        # database rollback between tests -- and ids get reused, so one test's send would otherwise
        # suppress the next one's
        caches["throttle"].clear()

    def test_requires_login(self) -> None:
        response = self.client.get(reverse("email_change"))
        assert response.status_code == 302
        assert reverse("login") in response["Location"]

    def request_email_change(self, new_email: str = "new@example.com") -> t.Any:
        return self.client.post(reverse("email_change"), {"password": "testpassword123", "new_email": new_email})

    def test_the_taken_address_answer_is_rate_limited(self) -> None:
        """The answer "an account with that address exists" comes only from a form that is not valid.

        The send interval meters only the valid forms, so one account with its own password could
        ask the question for each address on a list.
        """
        User.objects.create_user(username="holder", email="taken@example.com", password=None)
        self.client.force_login(self.user)

        with mock.patch.object(views, "EMAIL_CHANGE_ATTEMPT_LIMIT", 3):
            for attempt in range(3):
                assert "already exists" in self.request_email_change("taken@example.com").content.decode(), attempt
            blocked = self.request_email_change("taken@example.com")

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(views.EMAIL_CHANGE_ATTEMPT_WINDOW_SECONDS))
        page = blocked.content.decode()
        assert "already exists" not in page, "the rate-limited page still answers the probe"
        assert "Too many address changes" in page

    def test_the_current_password_has_a_budget(self) -> None:
        # a stolen session must not give guesses of the password without a limit
        self.client.force_login(self.user)

        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                wrong = self.client.post(reverse("email_change"), {"password": "guess", "new_email": "new@example.com"})
                assert wrong.status_code == 200, wrong.status_code
            blocked = self.request_email_change()

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(throttles.LOGIN_FAILURE_WINDOW_SECONDS))
        assert not django_mail.outbox, "the right password worked over the budget"

    def test_the_password_change_page_has_a_budget(self) -> None:
        self.client.force_login(self.user)
        newpassword = "a-new-password-for-the-test"

        def change(oldpassword: str) -> t.Any:
            return self.client.post(
                reverse("password_change"),
                {"old_password": oldpassword, "new_password1": newpassword, "new_password2": newpassword},
            )

        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                assert change("guess").status_code == 200
            blocked = change("testpassword123")

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(throttles.LOGIN_FAILURE_WINDOW_SECONDS))
        self.user.refresh_from_db()
        assert self.user.check_password("testpassword123"), "the password changed over the budget"

    def test_the_admin_password_change_page_has_the_same_budget(self) -> None:
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)
        newpassword = "a-new-password-for-the-test"

        def change(oldpassword: str) -> t.Any:
            return self.client.post(
                reverse("admin:password_change"),
                {"old_password": oldpassword, "new_password1": newpassword, "new_password2": newpassword},
            )

        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                assert change("guess").status_code == 200
            blocked = change("testpassword123")

        assert blocked.status_code == 200, blocked.status_code
        assert throttles.ACCOUNT_GUESS_LIMIT_MESSAGE in blocked.content.decode()
        self.user.refresh_from_db()
        assert self.user.check_password("testpassword123"), "the password changed over the budget"

    def test_the_password_change_page_still_changes_the_password(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("password_change"),
            {
                "old_password": "testpassword123",
                "new_password1": "a-new-password-ok",
                "new_password2": "a-new-password-ok",
            },
        )

        assert response.status_code == 302, response.status_code
        self.user.refresh_from_db()
        assert self.user.check_password("a-new-password-ok")

    def test_the_login_link_of_the_confirmation_page_does_not_carry_the_token(self) -> None:
        # opened on a second device, where the reader is signed out
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()
        self.client.logout()

        body = self.client.get(link).content.decode()

        assert link.rstrip("/").rsplit("/", 1)[-1] not in body, "the page puts the token in a link"
        assert "next=" not in body

    def confirmation_link(self, index: int = 0) -> str:
        """Return the confirmation URL from a sent email, like RegistrationVerificationTests.verification_link."""
        match = re.search(r"https?://\S+/emailchange/confirm/\S+", str(django_mail.outbox[index].body))
        assert match is not None, django_mail.outbox[index].body
        return match.group(0)

    def test_change_email_requires_confirmation_at_the_new_address(self) -> None:
        # verifying at registration would be pointless if the address could then be changed to an
        # unproved one, so nothing is written until the emailed link is followed
        self.client.force_login(self.user)

        response = self.request_email_change()

        assert response.status_code == 200
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com", "the address changed before it was confirmed"
        assert len(django_mail.outbox) == 1
        assert django_mail.outbox[0].to == ["new@example.com"], "the link must go to the new address"

    def test_a_get_on_the_confirmation_link_changes_nothing(self) -> None:
        # same reason as the verification link: a scanner in front of the new address would
        # otherwise complete the change before the person had read the mail
        self.client.force_login(self.user)
        self.request_email_change()

        response = self.client.get(self.confirmation_link())

        assert response.status_code == 200, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com", "a GET applied the change"

    def test_the_confirmation_send_is_rate_limited(self) -> None:
        """Nothing is stored until the link is followed, so nothing else makes a repeat a no-op.

        Without a limit one logged-in account can post this form in a loop and have the server mail
        an arbitrary address as fast as it will go.
        """
        self.client.force_login(self.user)

        for _ in range(3):
            self.request_email_change("victim@example.com")

        assert len(django_mail.outbox) == 1, len(django_mail.outbox)

    def test_the_limit_is_per_account_not_per_target_address(self) -> None:
        # otherwise varying the address each time buys another send, which is the flooding case
        self.client.force_login(self.user)

        self.request_email_change("first@example.com")
        response = self.request_email_change("second@example.com")

        assert len(django_mail.outbox) == 1, len(django_mail.outbox)
        assert "wait a minute" in response.content.decode().lower()

    def test_following_the_confirmation_link_applies_the_change(self) -> None:
        self.client.force_login(self.user)
        self.request_email_change()

        response = self.client.post(self.confirmation_link())

        assert response.status_code == 200, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "new@example.com"

    def test_a_tampered_confirmation_token_is_rejected(self) -> None:
        self.client.force_login(self.user)
        self.request_email_change()

        response = self.client.get(reverse("email_change_confirm", kwargs={"token": "not-a-real-token"}))

        assert response.status_code == 400, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"

    def test_a_failed_send_says_only_that_and_allows_a_retry(self) -> None:
        # the two messages used to be added together, so the page said the mail could not be sent
        # and that it had just been sent; the slot also stayed taken, so the advised retry met
        # only the second one
        self.client.force_login(self.user)

        with (
            mock.patch.object(views, "send_email_change_confirmation", side_effect=OSError("smtp down")),
            # the view logs the failure with a traceback. Captured rather than left to a handler,
            # so a deliberately unreachable relay does not print a stack trace over the output of
            # a passing test run -- and so the log line is asserted instead of being noise.
            self.assertLogs("atlasserver.forcephot.views", level="ERROR"),
        ):
            failed = self.client.post(
                reverse("email_change"), {"password": "testpassword123", "new_email": "new@example.com"}
            )

        content = failed.content.decode().lower()
        assert "could not send" in content
        assert "just sent" not in content, "a failed send was also reported as a send"

        # the retry it advises has to be possible
        retried = self.request_email_change()
        assert len(django_mail.outbox) == 1, len(django_mail.outbox)
        assert retried.status_code == 200

    def test_a_wrong_password_does_not_reveal_whether_an_address_is_registered(self) -> None:
        """Django runs every clean_<field> independently and carries on past a failed one.

        So this form used to answer "is this address registered here?" for anyone holding any
        account, with no password at all -- an enumeration oracle over the whole user table.
        """
        User.objects.create_user(username="someone", email="known@example.com", password=None)
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("email_change"), {"password": "not-the-right-password", "new_email": "known@example.com"}
        )

        content = response.content.decode().lower()
        assert "entered incorrectly" in content, content
        assert "already exists" not in content, "a wrong password still learned the address was taken"

    def test_the_taken_check_still_applies_with_the_right_password(self) -> None:
        User.objects.create_user(username="someone", email="known@example.com", password=None)
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("email_change"), {"password": "testpassword123", "new_email": "known@example.com"}
        )

        assert "already exists" in response.content.decode().lower()
        assert not django_mail.outbox, "a confirmation went to an address that is already taken"

    @staticmethod
    def make_unverified_account(email: str) -> User:
        """Return an account that waits for the confirmation of its address, as register makes it."""
        unverified = User.objects.create_user(username="squatter", email=email, password=None, is_active=False)
        PendingEmailVerification.objects.create(user=unverified)
        return unverified

    def test_an_unverified_account_does_not_block_an_email_change(self) -> None:
        # Registration replaces such an account, and a resend keeps it for ever.
        unverified = self.make_unverified_account("pending@example.com")
        self.client.force_login(self.user)

        asked = self.request_email_change("pending@example.com")

        assert "already exists" not in asked.content.decode().lower()
        assert len(django_mail.outbox) == 1, len(django_mail.outbox)

        confirmed = self.client.post(self.confirmation_link())

        assert confirmed.status_code == 200, confirmed.status_code
        self.user.refresh_from_db()
        assert self.user.email == "pending@example.com"
        assert not User.objects.filter(pk=unverified.pk).exists(), "the unverified account still has the address"

    def test_an_unverified_account_made_after_the_request_does_not_block_the_confirmation(self) -> None:
        self.client.force_login(self.user)
        self.request_email_change("pending@example.com")
        unverified = self.make_unverified_account("pending@example.com")

        confirmed = self.client.post(self.confirmation_link())

        assert confirmed.status_code == 200, confirmed.status_code
        self.user.refresh_from_db()
        assert self.user.email == "pending@example.com"
        assert not User.objects.filter(pk=unverified.pk).exists()

    def test_an_account_verified_before_the_confirmation_keeps_its_address(self) -> None:
        unverified = self.make_unverified_account("pending@example.com")
        self.client.force_login(self.user)
        self.request_email_change("pending@example.com")
        unverified.is_active = True
        unverified.save()

        refused = self.client.post(self.confirmation_link())

        assert refused.status_code == 400, refused.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"
        assert User.objects.filter(pk=unverified.pk, email="pending@example.com").exists()

    @override_settings(SITE_ORIGIN="https://fallingstar-data.com")
    def test_the_confirmation_link_ignores_the_host_header_too(self) -> None:
        # same exposure as the verification link, and the same fix
        self.client.force_login(self.user)
        self.client.post(
            reverse("email_change"),
            {"password": "testpassword123", "new_email": "new@example.com"},
            HTTP_HOST="evil.qub.ac.uk",
        )

        body = str(django_mail.outbox[0].body)
        assert "https://fallingstar-data.com/" in body, body
        assert "evil.qub.ac.uk" not in body, "the link followed the Host header"

    def test_no_analytics_on_any_page_served_at_the_confirmation_url(self) -> None:
        """Every response at that URL, not just the ones that ask for confirmation.

        The success page renders at the same location after the POST, and although applying the
        change spends the token, its payload is signed rather than encrypted -- anyone reading it
        gets the account id and both addresses.
        """
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()

        pages = {
            "the confirmation prompt": self.client.get(link),
            "the invalid-link page": self.client.get(link[:-6] + "beef/"),
            "the success page": self.client.post(link),
        }

        for description, response in pages.items():
            body = response.content.decode()
            assert "gtag(" not in body, f"{description} reports the token to analytics"
            assert "googletagmanager" not in body, f"{description} loads the analytics script"

    def test_an_expired_change_link_points_back_at_the_change_form(self) -> None:
        # the page is shared with account verification, whose advice -- request another
        # verification link -- does nothing for an account that is already active
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()

        response = self.client.post(link[:-6] + "beef/")

        body = response.content.decode()
        assert reverse("email_change") in body, body
        assert reverse("resend_verification") not in body, "sent to a resend that would do nothing"

    def test_the_verification_page_keeps_its_own_advice(self) -> None:
        # the branch must not have swapped the copy for both flows
        response = self.client.get(reverse("verify_email", kwargs={"uidb64": "YWJj", "token": "aaa-bbb"}))

        assert reverse("resend_verification") in response.content.decode()

    def test_a_password_change_revokes_a_pending_email_change(self) -> None:
        """A pending change has to die when the account is recovered.

        Someone with temporary access could otherwise request a move to their own mailbox, wait for
        the owner to notice and reset the password, and confirm afterwards -- taking the address,
        and with it every future reset link.
        """
        self.client.force_login(self.user)
        self.request_email_change("attacker@example.com")
        link = self.confirmation_link()

        self.user.set_password("the-owner-recovers-the-account")
        self.user.save()

        response = self.client.post(link)

        assert response.status_code == 400, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com", self.user.email

    def test_deactivation_revokes_a_pending_email_change(self) -> None:
        self.client.force_login(self.user)
        self.request_email_change("attacker@example.com")
        link = self.confirmation_link()

        self.user.is_active = False
        self.user.save()

        assert self.client.post(link).status_code == 400
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"

    def test_a_confirmation_link_cannot_be_replayed(self) -> None:
        """A link is good for one change, or an old one can undo a later one.

        It is delivered to a mailbox and scanners and forwarding rules keep copies, so anyone
        holding it could otherwise point result mail and password resets back at that address for
        as long as the signature stayed fresh.
        """
        self.client.force_login(self.user)
        self.request_email_change("first@example.com")
        firstlink = self.confirmation_link()
        assert self.client.post(firstlink).status_code == 200
        django_mail.outbox.clear()

        # move on to a third address, then replay the first link. The limiter is cleared because
        # this test is about token replay, not about the send rate -- two sends is the whole setup.
        caches["throttle"].clear()
        self.request_email_change("second@example.com")
        self.client.post(self.confirmation_link())

        replayed = self.client.post(firstlink)

        assert replayed.status_code == 400, replayed.status_code
        self.user.refresh_from_db()
        assert self.user.email == "second@example.com", self.user.email

    def test_the_confirmation_url_referrer_policy_hides_the_token_but_not_the_origin(self) -> None:
        # as for the verification link: the token is in the URL, so it must not travel as a Referer
        # to a page that runs analytics -- but the policy must not be no-referrer, which nulls the
        # Origin header of the confirmation POST and fails CSRF in every real browser. See
        # RegistrationVerificationTests for the full reasoning.
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()

        offered = self.client.get(link)
        assert offered.status_code == 200, offered.status_code
        assert offered["Referrer-Policy"] == "strict-origin"

        applied = self.client.post(link)
        assert applied.status_code == 200, applied.status_code
        assert applied["Referrer-Policy"] == "strict-origin"

        replayed = self.client.post(link)
        assert replayed.status_code == 400, replayed.status_code
        assert replayed["Referrer-Policy"] == "strict-origin"

    def test_a_password_reset_landing_during_confirmation_wins(self) -> None:
        """The token is checked again, under a row lock, immediately before the address is written.

        The first check reads credential state from before the transaction, so a reset or a
        deactivation committing in that gap would be overtaken by this write -- handing the account
        an address that the next password reset is then sent to.
        """
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()

        real = views.load_email_change_token
        calls: list[None] = []

        def reset_after_the_first_check(*args: t.Any, **kwargs: t.Any) -> t.Any:
            calls.append(None)
            loaded = real(*args, **kwargs)
            if len(calls) == 1:  # the owner's password reset commits before the view writes
                self.user.set_password("a-completely-different-password")
                self.user.save(update_fields=["password"])
            return loaded

        with mock.patch.object(views, "load_email_change_token", side_effect=reset_after_the_first_check):
            response = self.client.post(link)

        assert response.status_code == 400, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com", self.user.email
        assert len(calls) == 2, calls  # and it was the second check that refused it

    def test_an_address_taken_between_request_and_confirmation_is_refused(self) -> None:
        # the database index would otherwise turn this into a 500 rather than something actionable
        self.client.force_login(self.user)
        self.request_email_change()
        link = self.confirmation_link()
        User.objects.create_user(username="sniper", email="new@example.com", password=None)

        response = self.client.post(link)

        assert response.status_code == 400, response.status_code
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"

    def test_wrong_password_rejected(self) -> None:
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("email_change"), {"password": "wrongpassword", "new_email": "new@example.com"}
        )
        assert response.status_code == 200
        assert response.context["form"].has_error("password", code="password_incorrect")
        assert not django_mail.outbox
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"

    def test_invalid_email_rejected(self) -> None:
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("email_change"), {"password": "testpassword123", "new_email": "not-an-email"}
        )
        assert response.status_code == 200
        assert response.context["form"].has_error("new_email", code="invalid")
        assert not django_mail.outbox
        self.user.refresh_from_db()
        assert self.user.email == "old@example.com"


class TaskCoordValidationTests(TestCase):
    def test_zero_coordinates_are_accepted(self) -> None:
        # RA 0 and Dec 0 are valid positions, so they must not be treated as "not specified"
        for ra, dec in ((0.0, 0.0), (0.0, 20.0), (10.0, 0.0), (359.9, -0.0)):
            serializer = ForcePhotTaskSerializer(data={"ra": ra, "dec": dec})
            assert serializer.is_valid(), (ra, dec, serializer.errors)

    def test_missing_dec_is_rejected(self) -> None:
        serializer = ForcePhotTaskSerializer(data={"ra": 10.0})
        assert not serializer.is_valid()
        assert "dec" in serializer.errors

    def test_missing_ra_is_rejected(self) -> None:
        serializer = ForcePhotTaskSerializer(data={"dec": 10.0})
        assert not serializer.is_valid()
        assert "ra" in serializer.errors

    def test_no_target_is_rejected(self) -> None:
        serializer = ForcePhotTaskSerializer(data={})
        assert not serializer.is_valid()
        assert "non_field_errors" in serializer.errors

    def test_mjd_max_must_be_positive(self) -> None:
        # the task runner treats a falsy mjd_max as "not given", so a 0 upper bound would widen
        # the request to the whole archive rather than narrowing it
        for mjd_max in (0, -500):
            serializer = ForcePhotTaskSerializer(data={"ra": 1.0, "dec": 2.0, "mjd_min": None, "mjd_max": mjd_max})
            assert not serializer.is_valid(), mjd_max
            assert "mjd_max" in serializer.errors, mjd_max

    def test_mjd_max_older_than_the_default_window_is_allowed(self) -> None:
        # an explicit mjd_min of None means "no lower bound", so an archival upper bound is valid
        serializer = ForcePhotTaskSerializer(data={"ra": 1.0, "dec": 2.0, "mjd_min": None, "mjd_max": 57000.0})
        assert serializer.is_valid(), serializer.errors

    def test_structured_values_are_rejected_rather_than_crashing(self) -> None:
        # a JSON body can put a list or an object where a number belongs. float() raises TypeError
        # for those, not ValueError, and is_finite_float() used to let it escape as a 500.
        for badvalue in ([1, 2], {"deg": 1}):
            serializer = ForcePhotTaskSerializer(data={"ra": badvalue, "dec": 2.0})
            assert not serializer.is_valid(), badvalue
            assert "ra" in serializer.errors, (badvalue, serializer.errors)

    def test_is_finite_float_rejects_values_it_cannot_convert(self) -> None:
        for badvalue in (None, "", "abc", [1.0], {"a": 1}, float("nan"), float("inf")):
            assert is_finite_float(badvalue) is False, badvalue

        for goodvalue in (0, 0.0, "1.5", -90):
            assert is_finite_float(goodvalue) is True, goodvalue


def splitradeclist_rejects(data: dict) -> bool:
    """Return whether splitradeclist raises a ValidationError for the given request data."""
    try:
        splitradeclist(data)
    except ValidationError:
        return True

    return False


class SplitRaDecListTests(TestCase):
    def test_one_hundred_coords_with_trailing_newline(self) -> None:
        # a trailing newline must not push a full list of 100 targets over the limit
        radeclist = "".join(f"{10.0 + i:.4f} 20.0\n" for i in range(100))
        assert len(splitradeclist({"radeclist": radeclist})) == 100

    def test_over_the_limit_is_rejected(self) -> None:
        radeclist = "".join(f"{10.0 + i:.4f} 20.0\n" for i in range(101))
        assert splitradeclist_rejects({"radeclist": radeclist})

    def test_crlf_line_endings(self) -> None:
        # browsers normalise textarea contents to CRLF, which must not end up in the Dec value
        datalist = splitradeclist({"radeclist": "10.0,20.0\r\n11.0,21.0\r\n"})
        assert len(datalist) == 2
        assert [round(row["dec"], 4) for row in datalist] == [20.0, 21.0]

    def test_blank_lines_are_skipped(self) -> None:
        assert len(splitradeclist({"radeclist": "\n10.0 20.0\n\n11.0 21.0\n\n"})) == 2

    def test_blank_radeclist_is_rejected(self) -> None:
        # an empty result would otherwise be serialised as an empty list and answered with 201
        assert splitradeclist_rejects({"radeclist": "\n  \n"})

    def test_non_string_radeclist_is_rejected(self) -> None:
        assert splitradeclist_rejects({"radeclist": ["10.0 20.0"]})

    def test_a_value_with_no_seconds_is_refused(self) -> None:
        # astrocalc takes the decimal point as a separator, and reads 12:30.5 as 12 h 30 min 5 s
        for line in ("12:30.5 +45:30.5", "12:30:05 +45:30.5", "12:30.5 45.5", "12h30.5s 45.5", "1.50:30 45.5"):
            assert splitradeclist_rejects({"radeclist": line}), line
            ra, dec = line.split()
            assert splitradeclist_rejects({"ra": ra, "dec": dec, "radeclist": ""}), line

    def test_the_sexagesimal_forms_are_read(self) -> None:
        for line in (
            "12:30:05.5 +45:30:05.5",
            "12h30m05.5s,+45d30m05.5",
            "12 30 05.5 +45 30 05.5",
            "12 30 05.5, 45 30 05.5",
        ):
            row = splitradeclist({"radeclist": line})[0]
            assert abs(row["ra"] - 187.522917) < 1e-5, (line, row)
            assert abs(row["dec"] - 45.501528) < 1e-5, (line, row)
        assert splitradeclist({"radeclist": "0:00:00 -00:30:00"})[0]["dec"] == -0.5

    def test_dots_can_separate_the_three_numbers(self) -> None:
        for line in ("12:34:56.78 +05.12.34.5", "12.34.56.78 +05.12.34.5"):
            row = splitradeclist({"radeclist": line})[0]
            assert abs(row["ra"] - 188.736583) < 1e-5, (line, row)
            assert abs(row["dec"] - 5.209583) < 1e-5, (line, row)
        # this can also be 12 h 34.5 min
        assert splitradeclist_rejects({"radeclist": "12.34.5 +05:12:34"})

    def test_a_sign_between_the_numbers_is_refused(self) -> None:
        # astrocalc ignores this sign, and the first line then gives Dec +5.39
        for line in ("187,5 -23 30", "10.0 5:-12:34", "10.0 5:+12:34", "10.0 5:\u221212:34"):
            assert splitradeclist_rejects({"radeclist": line}), line
        # text from a document can have a different dash, and a hyphen can have no space before it
        for dash in ("\u2010", "\u2011", "\u2014", "\ufe63", "\uff0d"):
            assert splitradeclist_rejects({"radeclist": f"187,5 {dash}23 30"}), dash
        assert splitradeclist_rejects({"radeclist": "187,5-23 30"})
        row = splitradeclist({"radeclist": "12-34-56 -05-12-34"})[0]
        assert abs(row["dec"] + 5.209444) < 1e-5, row

    def test_the_poles_are_valid_and_a_value_out_of_range_is_not(self) -> None:
        assert [row["dec"] for row in splitradeclist({"radeclist": "10.0 90\n10.0 -90.0"})] == [90.0, -90.0]
        assert splitradeclist({"ra": 1.0, "dec": -90, "radeclist": ""})[0]["dec"] == -90.0
        for line in ("10.0 90.1", "360.1 10.0", "-1 10.0", "nan 10.0", "10.0 inf", "25:00:00 10.0"):
            assert splitradeclist_rejects({"radeclist": line}), line

    def test_a_value_that_no_response_can_contain_gives_a_validation_error(self) -> None:
        self.client.force_login(User.objects.create_user(username="odd", email="odd@example.com"))
        for body in (
            '{"radeclist": "\\ud800 10.0"}',
            '{"ra": "\\ud800", "dec": 1.0, "radeclist": ""}',
            '{"ra": 1' + "0" * 400 + ', "dec": 1.0, "radeclist": ""}',
            '{"ra": [1], "dec": {}, "radeclist": ""}',
        ):
            response = self.client.post(
                reverse("task-list"), body, content_type="application/json", headers={"accept": "application/json"}
            )
            assert response.status_code == 400, (body[:40], response.status_code)

    def test_zero_ra_and_dec_fields_are_kept(self) -> None:
        datalist = splitradeclist({"ra": 0.0, "dec": 0.0, "radeclist": "10.0 20.0"})
        assert len(datalist) == 2


class PaginationTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="pager", email="p@example.com", password=None)
        now = timezone.now()
        for i in range(10):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0, timestamp=now + dt.timedelta(seconds=i))

    def get_json(self, url, **params):
        response = self.client.get(url, params, HTTP_ACCEPT="application/json")
        assert response.status_code == 200, response.status_code
        return response.json()

    def test_second_page_with_default_ordering(self) -> None:
        self.client.force_login(self.user)
        page1 = self.get_json(reverse("task-list"))
        assert page1["next"] is not None
        page2 = self.get_json(page1["next"])
        assert page2["pagefirsttaskposition"] == 6

    def test_pagesize_is_bounded(self) -> None:
        # without max_page_size, ?pagesize=100000 serialises the user's whole task history
        Task.objects.bulk_create([Task(user=self.user, ra=1.0, dec=2.0) for _ in range(200)])
        self.client.force_login(self.user)

        assert len(self.get_json(reverse("task-list"), pagesize=100000)["results"]) == 100
        assert len(self.get_json(reverse("task-list"), pagesize=20)["results"]) == 20

    def test_walking_backwards_with_tied_ordering_values(self) -> None:
        # Tasks from one radeclist submission share a timestamp. Thus a page boundary under
        # ?ordering=timestamp is between tied rows. The pk tiebreaker keeps them in a deterministic
        # order, and the cursor has the id of the boundary.
        Task.objects.all().delete()
        now = timezone.now()
        for batch in range(3):
            stamp = now + dt.timedelta(minutes=batch)
            for _ in range(9):
                Task.objects.create(user=self.user, ra=1.0, dec=2.0, timestamp=stamp)
        self.client.force_login(self.user)

        page = self.get_json(reverse("task-list"), pagesize=5, ordering="timestamp")
        allids: list[int] = []
        pages = [page]
        while page["next"]:
            page = self.get_json(page["next"])
            pages.append(page)
        for forwardpage in pages:
            # forward positions must count the tied rows of the earlier pages
            assert forwardpage["pagefirsttaskposition"] == len(allids), (forwardpage["pagefirsttaskposition"], allids)
            allids.extend(row["id"] for row in forwardpage["results"])
        assert len(allids) == 27

        # walking back via the previous links must revisit the same pages with correct positions
        page = pages[-1]
        for _ in range(10):
            if not page.get("previous"):
                break
            page = self.get_json(page["previous"])
            ids = [row["id"] for row in page["results"]]
            assert ids, "a previous page must never be empty"
            startpos = allids.index(ids[0])
            assert allids[startpos : startpos + len(ids)] == ids, (startpos, ids)
            assert page["pagefirsttaskposition"] == startpos, (page["pagefirsttaskposition"], startpos)

        assert page["results"][0]["id"] == allids[0], "the backward walk must reach the first page"

    def test_each_previous_link_gives_the_page_directly_before(self) -> None:
        # one submission has one timestamp, and here its tasks are on more than one page
        Task.objects.all().delete()
        now = timezone.now()
        for batch, size in enumerate((2, 9, 1, 7)):
            for _ in range(size):
                Task.objects.create(user=self.user, ra=1.0, dec=2.0, timestamp=now + dt.timedelta(minutes=batch))
        self.client.force_login(self.user)

        for ordering in ("timestamp", "-timestamp", "timestamp,-id", "-timestamp,id", "id", "-id"):
            page = self.get_json(reverse("task-list"), pagesize=4, ordering=ordering)
            pages = [page]
            while page["next"]:
                page = self.get_json(page["next"])
                pages.append(page)
            allids = [row["id"] for forwardpage in pages for row in forwardpage["results"]]
            assert len(allids) == len(set(allids)) == 19, (ordering, allids)
            assert len(pages) == 5, ordering

            for number, forwardpage in reversed(list(enumerate(pages))[1:]):
                back = self.get_json(forwardpage["previous"])
                assert back["results"] == pages[number - 1]["results"], (ordering, number)
                assert back["pagefirsttaskposition"] == 4 * (number - 1), (ordering, number)
                assert self.get_json(back["next"])["results"] == forwardpage["results"], (ordering, number)
            assert pages[0]["previous"] is None

    def test_a_cursor_with_an_invalid_id_is_not_found(self) -> None:
        self.client.force_login(self.user)
        for position in ("2026-01-01 00:00:00+00:00|x", "x|1", "|", "2026-01-01 00:00:00+00:00|" + "9" * 5000):
            cursor = base64.b64encode(urllib.parse.urlencode({"p": position}).encode()).decode()
            response = self.client.get(
                reverse("task-list"),
                {"ordering": "timestamp", "cursor": cursor},
                headers={"accept": "application/json"},
            )
            assert response.status_code == 404, (position[:40], response.status_code)

    def test_a_cursor_with_no_id_is_valid(self) -> None:
        # a cursor of an earlier release has only the timestamp
        self.client.force_login(self.user)
        third = Task.objects.order_by("timestamp")[2]
        cursor = base64.b64encode(urllib.parse.urlencode({"p": str(third.timestamp)}).encode()).decode()

        page = self.get_json(reverse("task-list"), ordering="timestamp", cursor=cursor)

        assert page["pagefirsttaskposition"] == 3
        assert page["results"][0]["id"] == third.id + 1

    def test_second_page_with_timestamp_ordering(self) -> None:
        # ordering is not necessarily by id, and the page position used to be counted with
        # int(current_position), which raises ValueError for a timestamp cursor
        self.client.force_login(self.user)
        page1 = self.get_json(reverse("task-list"), ordering="timestamp")
        assert page1["next"] is not None
        page2 = self.get_json(page1["next"])
        assert page2["pagefirsttaskposition"] == 6
        assert len(page2["results"]) == 4


class TaskListQueryCountTests(TestCase):
    """Pin the number of database queries a task list response costs.

    The queue page polls this endpoint every 2 seconds per open tab, so a per-task query added by
    a new SerializerMethodField multiplies straight into the server's steady-state load. These
    numbers are an upper bound, not a target: lowering them is fine, raising them needs a reason.
    """

    # one page holds settings.REST_FRAMEWORK["PAGE_SIZE"] tasks
    QUERY_BUDGET = 12

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="counter", email="q@example.com", password=None)

    def get_list(self):
        return self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json")

    def test_query_count_does_not_grow_with_page_size(self) -> None:
        # the point of the prefetching is that a page of many tasks costs the same as a page of one
        self.client.force_login(self.user)
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        with CaptureQueriesContext(connection) as onetask:
            assert self.get_list().status_code == 200

        for _ in range(20):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        with CaptureQueriesContext(connection) as manytasks:
            assert self.get_list().status_code == 200

        assert len(manytasks) == len(onetask), (
            f"a full page cost {len(manytasks)} queries vs {len(onetask)} for a single task"
            f" — something runs per task:\n" + "\n".join(q["sql"] or "" for q in manytasks)
        )

    def test_query_count_is_within_budget(self) -> None:
        self.client.force_login(self.user)
        for _ in range(20):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        with CaptureQueriesContext(connection) as queries:
            assert self.get_list().status_code == 200

        assert len(queries) <= self.QUERY_BUDGET, f"{len(queries)} queries:\n" + "\n".join(
            q["sql"] or "" for q in queries
        )

    def test_finished_tasks_with_image_requests_do_not_add_queries(self) -> None:
        # imagerequest_task_id, imagerequest_finished and the imagerequest URL all resolve the same
        # relation, and each used to be a separate query
        self.client.force_login(self.user)
        for _ in range(6):
            parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
            Task.objects.create(
                user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent, finishtimestamp=None
            )

        with CaptureQueriesContext(connection) as queries:
            response = self.get_list()

        assert response.status_code == 200
        assert len(queries) <= self.QUERY_BUDGET, f"{len(queries)} queries:\n" + "\n".join(
            q["sql"] or "" for q in queries
        )

    def test_queue_positions_are_still_correct(self) -> None:
        # the queue offset is now computed once per response instead of once per task, so check the
        # values it produces still match the model property
        self.client.force_login(self.user)
        for _ in range(3):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        calculate_queue_positions()
        # a non-zero offset: the lowest assigned position is not 0
        Task.objects.all().update(queuepos_relative=models.F("queuepos_relative") + 5)

        results = self.get_list().json()["results"]

        assert results
        for row in results:
            assert row["queuepos"] == Task.objects.get(id=row["id"]).queuepos
        assert min(row["queuepos"] for row in results) == 0


class TaskListEtagTests(TestCase):
    """The queue page polls every 2 seconds, so an unchanged page must be answerable with a 304.

    The etag used to mix in a wall-clock timestamp and aggregate over every user's tasks, so it
    changed at least once a minute and on any other user's activity. It also has to notice a
    reordering, which calculate_queue_positions() performs with a queryset .update() that does not
    touch the auto_now field.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="etagger", email="e@example.com", password=None)
        self.other = User.objects.create_user(username="etagother", email="e2@example.com", password=None)
        self.client.force_login(self.user)

    def get_list(self, etag=None):
        headers = {"HTTP_IF_NONE_MATCH": etag} if etag else {}
        return self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json", **headers)

    def test_unchanged_list_returns_304(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        first = self.get_list()
        assert first.status_code == 200
        assert first["ETag"]

        assert self.get_list(etag=first["ETag"]).status_code == 304

    def test_etag_holds_only_the_characters_an_entity_tag_may(self) -> None:
        """RFC 7232 allows %x21 and %x23-7E between the quotes: no space, and no double quote.

        The parts this is built from carry both. Every timestamp in it stringifies with a space in
        the middle, and the request path is whatever the caller asked for -- so a caller could
        otherwise put a quote in the middle of the header and end the entity-tag early.
        """
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        self.client.force_login(self.user)
        response = self.client.get(reverse("task-list"), {"anything": 'a " and a space'})
        etag = response["ETag"]

        assert etag.startswith('"'), etag
        assert etag.endswith('"'), etag
        assert all(c == "\x21" or "\x23" <= c <= "\x7e" for c in etag[1:-1]), etag

    def test_another_users_activity_does_not_invalidate_the_etag(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        etag = self.get_list()["ETag"]

        Task.objects.create(user=self.other, ra=3.0, dec=4.0)

        assert self.get_list(etag=etag).status_code == 304

    def test_own_new_task_invalidates_the_etag(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        etag = self.get_list()["ETag"]

        Task.objects.create(user=self.user, ra=3.0, dec=4.0)

        assert self.get_list(etag=etag).status_code == 200

    def test_own_task_finishing_invalidates_the_etag(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        etag = self.get_list()["ETag"]

        task.finishtimestamp = timezone.now()
        task.save()

        assert self.get_list(etag=etag).status_code == 200

    def test_a_child_image_request_finishing_invalidates_the_etag(self) -> None:
        # imagerequest_finished is rendered on the parent's row, but the child may be on another
        # page, so a per-page-rows etag would miss this
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        child = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent)
        etag = self.get_list()["ETag"]

        child.finishtimestamp = timezone.now()
        child.save()

        assert self.get_list(etag=etag).status_code == 200

    def test_another_users_submission_that_reorders_this_user_invalidates_the_etag(self) -> None:
        """A round-robin renumbering that moves this user's task must not be served from cache.

        This user's two tasks start at positions 0 and 1. When the other user submits, the second
        pass pushes this user's second task to position 2 while the front of the queue stays at 0 —
        so neither the queue offset nor any of this user's own timestamps move on their own.
        calculate_queue_positions() has to write task_modified_datetime for the change to be seen.
        """
        mine = [Task.objects.create(user=self.user, ra=1.0, dec=2.0) for _ in range(2)]
        calculate_queue_positions()
        etag = self.get_list()["ETag"]

        before = Task.objects.get(id=mine[1].id).queuepos_relative
        Task.objects.create(user=self.other, ra=3.0, dec=4.0)
        calculate_queue_positions()

        assert Task.objects.get(id=mine[1].id).queuepos_relative != before, "the test did not reorder anything"
        assert Task.min_queuepos_relative() == 0, "the queue offset moved, so this tests the wrong mechanism"
        assert self.get_list(etag=etag).status_code == 200

    def test_a_direct_reordering_invalidates_the_etag(self) -> None:
        # the queue offset covers a renumbering that moves the front of the queue
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        calculate_queue_positions()
        etag = self.get_list()["ETag"]

        Task.objects.filter(user_id=self.user.pk).update(queuepos_relative=models.F("queuepos_relative") + 3)

        assert self.get_list(etag=etag).status_code == 200

    def test_304_costs_fewer_queries_than_a_full_response(self) -> None:
        for _ in range(6):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        etag = self.get_list()["ETag"]

        with CaptureQueriesContext(connection) as notmodified:
            assert self.get_list(etag=etag).status_code == 304
        with CaptureQueriesContext(connection) as full:
            assert self.get_list().status_code == 200

        assert len(notmodified) < len(full), (len(notmodified), len(full))

    def test_detail_view_also_supports_conditional_requests(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        response = self.client.get(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")
        assert response.status_code == 200
        etag = response["ETag"]

        conditional = self.client.get(
            reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json", HTTP_IF_NONE_MATCH=etag
        )
        assert conditional.status_code == 304

    def test_the_detail_body_is_as_new_as_its_etag(self) -> None:
        """A finish that commits between the read of the row and the ETag must be in the body.

        An older body with the newer ETag gets a 304 on each poll until the ETag changes again.
        """
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        real_etag = views.get_tasklist_etag

        def finish_then_etag(*args: t.Any, **kwargs: t.Any) -> str:
            Task.objects.filter(id=task.id).update(finishtimestamp=timezone.now())
            return real_etag(*args, **kwargs)

        with mock.patch.object(views, "get_tasklist_etag", side_effect=finish_then_etag):
            response = self.client.get(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 200, response.status_code
        assert response.json()["finishtimestamp"] is not None, "the body is older than its ETag"

    def test_an_image_request_by_staff_invalidates_the_owners_etag(self) -> None:
        # a staff user can request the images of the task of another user. The image request then
        # belongs to the staff user, and the row of the parent shows it.
        staff = User.objects.create_user(username="etagstaff", email="es@example.com", password=None, is_staff=True)
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        detailurl = reverse("task-detail", args=[parent.id])
        listetag = self.get_list()["ETag"]
        detailetag = self.client.get(detailurl, HTTP_ACCEPT="application/json")["ETag"]

        Task.objects.create(user=staff, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent)

        assert self.get_list(etag=listetag).status_code == 200
        detail = self.client.get(detailurl, HTTP_ACCEPT="application/json", HTTP_IF_NONE_MATCH=detailetag)
        assert detail.status_code == 200, detail.status_code

    def test_the_delete_of_a_parent_of_another_user_invalidates_the_etag(self) -> None:
        # the row of an image request of a staff user has a link to the parent, until its owner deletes it
        parent = Task.objects.create(user=self.other, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent)
        first = self.get_list()
        assert first.json()["results"][0]["parent_task_url"]

        parent.is_archived = True
        parent.save()

        second = self.get_list(etag=first["ETag"])
        assert second.status_code == 200, second.status_code
        assert not second.json()["results"][0]["parent_task_url"]

    def test_the_browsable_api_has_no_etag(self) -> None:
        # its page also shows the login state and the forms, which the tag does not include
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        for url in (reverse("task-list"), reverse("task-detail", args=[task.id])):
            response = self.client.get(url, {"format": "api"}, HTTP_IF_NONE_MATCH="*")

            assert response.status_code == 200, (url, response.status_code)
            assert "ETag" not in response, url


class SiteOriginSettingTests(SimpleTestCase):
    """The links in security email are built from this, so an unset value is the exposure."""

    @staticmethod
    def load_settings(module: str, **env: str) -> subprocess.CompletedProcess[str]:
        """Import a settings module in a fresh interpreter with the given environment."""
        # cleared from the inherited environment before the overrides, not after: a developer's
        # own .env would otherwise decide the result of these tests
        environment: dict[str, str] = dict(os.environ)
        environment.pop("ATLASSERVER_SITE_ORIGIN", None)
        environment |= {"DJANGO_SETTINGS_MODULE": module, **env}
        return subprocess.run(
            [sys.executable, "-c", "import django; django.setup()"],
            capture_output=True,
            text=True,
            env=environment,
            check=False,
        )

    def test_production_refuses_to_start_without_an_origin(self) -> None:
        # failing closed, because the fallback is the vulnerability: an unset variable would leave
        # the links built from the Host header and say nothing about it
        result = self.load_settings("atlasserver.settings", ATLASSERVER_DEBUG="0")

        assert result.returncode != 0
        assert "ATLASSERVER_SITE_ORIGIN must be set" in result.stderr, result.stderr

    def test_production_starts_once_it_is_set(self) -> None:
        result = self.load_settings(
            "atlasserver.settings", ATLASSERVER_DEBUG="0", ATLASSERVER_SITE_ORIGIN="https://example.org"
        )

        assert result.returncode == 0, result.stderr

    def test_development_and_the_tests_are_unaffected(self) -> None:
        # settings_test presets ATLASSERVER_DEBUG=1 before star-importing the production settings,
        # so this check never fires under test -- including on CI, where DEBUG would otherwise be
        # off because the default follows the platform
        result = self.load_settings("atlasserver.settings_test", ATLASSERVER_DEBUG="0")

        assert result.returncode == 0, result.stderr


class CountryCodeTests(SimpleTestCase):
    """The hand-maintained country table was replaced by pycountry, which knows only ISO codes."""

    def test_iso_codes_resolve(self) -> None:
        assert misc.country_code_to_name("DE") == "Germany"

    def test_the_geoip_only_codes_still_resolve(self) -> None:
        # GeoIP emits these and pycountry has never heard of them, so dropping the old table
        # silently turned every row recorded with one into "Unknown"
        assert misc.country_code_to_name("A2") == "Satellite Provider"
        assert misc.country_code_to_name("O1") == "Other Country"
        assert misc.country_code_to_name("AP") == "Asia/Pacific Region"
        assert misc.country_code_to_name("EU") == "Europe"

    def test_unknown_and_blank_codes(self) -> None:
        assert misc.country_code_to_name("XX") == "Unknown"
        assert misc.country_code_to_name("") == "Unknown"
        assert misc.country_code_to_name(None) == "Unknown"


class TaskStrTests(TestCase):
    def test_str_without_a_target(self) -> None:
        # formatting None with a float format spec used to raise TypeError. Such a row can no
        # longer be saved -- task_target_is_mpcname_or_radec rejects it -- so this builds the
        # instance in memory, with an id because __str__ formats that too. The branch is kept
        # rather than deleted along with the possibility: it costs nothing, and it is what stops a
        # targetless row from being unprintable (and so unfixable in the admin) if the constraint
        # is ever dropped, or if one predates it.
        user = User.objects.create_user(username="nocoords", email="n@example.com", password=None)
        assert "RA Dec" in str(Task(id=1, user=user))

    def test_a_targetless_task_cannot_be_saved(self) -> None:
        # the serializer rejected these, but it was the only thing that did, so the admin and the
        # shell could both create a task the runner would dispatch a job for with nothing to point at
        user = User.objects.create_user(username="notarget", email="nt@example.com", password=None)

        try:
            Task.objects.create(user=user)
        except IntegrityError:
            return
        msg = "a task with neither an mpc_name nor coordinates was accepted"
        raise AssertionError(msg)

    def test_save_normalises_the_name_so_readers_can_trust_it(self) -> None:
        """The point of normalising on write: mpc_name is falsy exactly when there is no target.

        Five readers were each re-deriving what counts as blank -- the target constraint, the task
        runner, __str__, the usage stats and the queue page. They test the field directly now, which
        is only sound because nothing whitespace-only can reach the column.
        """
        user = User.objects.create_user(username="normalised", email="n@example.com", password=None)

        for name in ("\t", "\n", " ", " \t\n ", "\u00a0", "\v\f"):
            task = Task.objects.create(user=user, mpc_name=name, ra=100.0, dec=-20.0)
            assert task.mpc_name == "", repr(name)
            assert not Task.objects.get(pk=task.pk).mpc_name, repr(name)
            task.delete()

        # and the padding comes off a real name without touching the name itself
        padded = Task.objects.create(user=user, mpc_name="  Makemake\t")
        assert padded.mpc_name == "Makemake"

        # whitespace the set deliberately omits is part of the name, to both sides
        exotic = Task.objects.create(user=user, mpc_name="\u2007")
        assert exotic.mpc_name == "\u2007"

    def test_the_database_refuses_a_blank_name_from_a_bulk_writer(self) -> None:
        # bulk_create does not call save(), which is why the guarantee is a constraint and not only
        # a normalisation -- without it the readers above could not test the field directly
        user = User.objects.create_user(username="bulkwriter", email="bw@example.com", password=None)

        try:
            Task.objects.bulk_create([Task(user=user, mpc_name="   ")])
        except IntegrityError:
            return
        msg = "bulk_create stored a whitespace-only mpc_name"
        raise AssertionError(msg)


class TaskDeleteFileTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="deleter", email="d@example.com", password=None)

    def make_finished_task(self, staticroot: Path, **kwargs: t.Any) -> Task:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), **kwargs)
        resultfile = Path(staticroot, f"{task.localresultfileprefix()}.txt")
        resultfile.parent.mkdir(parents=True, exist_ok=True)
        resultfile.touch()
        return task

    def test_the_datafile_goes_with_the_parent_even_while_an_image_request_is_queued(self) -> None:
        # the request works from its own copy (see Task.copy_parent_datafile), so nothing reads
        # the parent's file once the parent is gone -- and the web server serves the parent's
        # path without asking Django, so a file kept there stays readable by any old link
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            parent = self.make_finished_task(Path(tmpdir))
            Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent)

            parent.delete()

            assert not Path(tmpdir, f"{parent.localresultfileprefix()}.txt").exists()

    def test_an_image_request_keeps_its_copy_until_it_is_deleted(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
        ):
            parent = self.make_finished_task(Path(tmpdir))
            imagerequest = Task.objects.create(
                user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=parent
            )
            assert imagerequest.copy_parent_datafile()
            inputcopy = imagerequest.inputfile()

            parent.delete()
            assert inputcopy.is_file(), "the request lost its input when the parent went"

            imagerequest.delete()
            assert not inputcopy.exists(), "the copy outlived the request"

    def test_datafile_deleted_when_no_image_request_exists(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            task = self.make_finished_task(Path(tmpdir))

            task.delete()

            assert not Path(tmpdir, f"{task.localresultfileprefix()}.txt").exists()


class TaskUpdateTests(TestCase):
    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="owner", email="o@example.com", password=None)
        self.staffuser = User.objects.create_user(
            username="staffer", email="s@example.com", password=None, is_staff=True
        )

    def test_staff_update_does_not_take_ownership(self) -> None:
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0)
        self.client.force_login(self.staffuser)

        response = self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps({"ra": 1.0, "dec": 2.0, "comment": "edited by staff"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200, response.status_code
        task.refresh_from_db()
        assert task.user_id == self.owner.pk
        assert task.comment == "edited by staff"

    def test_partial_update_keeps_the_existing_target(self) -> None:
        # a PATCH used to be judged only on the fields it changed, so changing just the comment
        # was rejected for having neither an mpc_name nor coordinates
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0)
        self.client.force_login(self.owner)

        response = self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps({"comment": "just a comment"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.comment == "just a comment"
        assert task.ra == 1.0

    def patch_task(self, task: Task, body: dict[str, t.Any]) -> t.Any:
        self.client.force_login(self.owner)
        return self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps(body),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_the_target_of_a_finished_task_cannot_change(self) -> None:
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, mjd_max=60000.0, finishtimestamp=timezone.now())

        response = self.patch_task(task, {"ra": 10.0, "dec": 20.0, "mjd_max": 61000.0})

        assert response.status_code == 400, response.content
        assert set(response.json()) == {"ra", "dec", "mjd_max"}, response.json()
        task.refresh_from_db()
        assert (task.ra, task.dec, task.mjd_max) == (1.0, 2.0, 60000.0)

    def test_the_input_of_a_queued_task_cannot_change(self) -> None:
        # the runner can claim the task at any time, so a queued task has the same rule
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0)

        for body in ({"use_reduced": True}, {"mjd_min": 1.0}, {"propermotion_ra": 5.0}, {"mpc_name": "Ceres"}):
            response = self.patch_task(task, body)
            assert response.status_code == 400, (body, response.content)

        task.refresh_from_db()
        assert task.use_reduced is False
        assert task.mpc_name is None

    def test_a_finished_task_keeps_its_editable_fields(self) -> None:
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        response = self.patch_task(task, {"comment": "new comment", "send_email": False})

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.comment == "new comment"

    def test_unchanged_input_values_are_accepted(self) -> None:
        # a PUT sends every field, including the input that stays the same
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, mjd_min=None, finishtimestamp=timezone.now())

        response = self.patch_task(task, {"ra": "1.0", "dec": 2, "mjd_min": None, "comment": "same target"})

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.comment == "same target"

    def test_a_stored_blank_mpc_name_is_unchanged_by_a_blank_or_null_value(self) -> None:
        task = Task.objects.create(user=self.owner, mpc_name="", ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        for mpc_name in ("", None, " "):
            response = self.patch_task(task, {"mpc_name": mpc_name, "ra": 1.0, "dec": 2.0, "comment": "kept"})
            assert response.status_code == 200, (mpc_name, response.content)

    def test_a_patch_does_not_revert_a_concurrent_runner_write(self) -> None:
        """The row is loaded at the start of the request and saved at the end of it.

        ModelSerializer.update() ended in a bare instance.save(), which wrote every column from
        that stale copy. The task runner writes the same row with queryset updates throughout, so
        a PATCH landing after one of those reverted it -- and a finished task whose finishtimestamp
        goes back to NULL is dispatched, and emailed, all over again.
        """
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, comment="before")
        original_validate = ForcePhotTaskSerializer.validate

        def runner_finishes_it_first(serializer: t.Any, attrs: t.Any) -> t.Any:
            # runs after get_object() loaded the row and before perform_update saves it, which is
            # exactly the window. The same statements as taskrunner.main.mark_started/mark_finished
            Task.objects.filter(pk=task.id).update(
                starttimestamp=timezone.now(),
                finishtimestamp=timezone.now(),
                error_msg="remote failure",
                attempt_count=1,
                queuepos_relative=None,
            )
            return original_validate(serializer, attrs)

        self.client.force_login(self.owner)

        with mock.patch.object(ForcePhotTaskSerializer, "validate", runner_finishes_it_first):
            response = self.client.patch(
                reverse("task-detail", args=[task.id]),
                data=json.dumps({"comment": "after"}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.comment == "after", "the change the user asked for was lost"
        assert task.finishtimestamp is not None, "the PATCH reverted the runner's finishtimestamp"
        assert task.error_msg == "remote failure", "the PATCH reverted the runner's error_msg"
        assert task.attempt_count == 1, "the PATCH reverted the runner's attempt_count"
        assert not Task.queued().filter(pk=task.id).exists(), "a finished task went back into the queue"

    def test_a_patch_still_moves_the_modified_time(self) -> None:
        # task_modified_datetime is auto_now, and Django only refreshes such a field when
        # update_fields names it. The task list's entity tag is built from it, so a change that
        # left it alone would be invisible to every polling browser.
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0)
        before = task.task_modified_datetime
        self.client.force_login(self.owner)

        response = self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps({"comment": "edited"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.task_modified_datetime > before, "the entity tag would not have moved"


class PermissionResponseTests(TestCase):
    """A refused API request must say so, rather than being redirected to the login page.

    Every 401/403 used to become a 302. jQuery follows redirects, so the queue page received the
    login page with HTTP 200 and ran its *success* handler: a delete that the server had refused was
    reported to the user as having worked.
    """

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="permowner", email="po@example.com", password=None)
        self.other = User.objects.create_user(username="permother", email="pt@example.com", password=None)
        self.task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, comment="not yours")

    def test_cross_user_delete_is_refused_with_403(self) -> None:
        self.client.force_login(self.other)

        response = self.client.delete(reverse("task-detail", args=[self.task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 403, response.status_code
        assert Task.objects.filter(id=self.task.id).exists()

    def test_cross_user_patch_is_refused_with_403(self) -> None:
        self.client.force_login(self.other)

        response = self.client.patch(
            reverse("task-detail", args=[self.task.id]),
            data=json.dumps({"comment": "hijacked"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 403, response.status_code
        self.task.refresh_from_db()
        assert self.task.comment == "not yours"

    def test_a_refused_browser_action_gets_a_real_page_not_a_bare_403_string(self) -> None:
        # without a 403.html template, DRF's TemplateHTMLRenderer falls back to
        # Template('403 Forbidden'): one line of text, no navigation, no way back to the queue
        self.client.force_login(self.other)

        response = self.client.delete(reverse("task-detail", args=[self.task.id]), HTTP_ACCEPT="text/html")

        assert response.status_code == 403, response.status_code
        content = response.content.decode()
        assert "<html" in content.lower(), content[:500]
        assert reverse("task-list") in content, content[:500]

    def test_an_unauthenticated_browser_is_still_sent_to_the_login_page(self) -> None:
        response = self.client.get(reverse("task-list"), HTTP_ACCEPT="text/html")

        assert response.status_code == 302, response.status_code
        # the site's login page (settings.LOGIN_URL), which has the failed-login budget
        assert response["Location"].startswith(f"{reverse('login')}?next="), response["Location"]

    def test_the_next_url_is_url_quoted_not_html_escaped(self) -> None:
        # escape() turns an "&" in the query string into "&amp;", which would send the user
        # somewhere other than where they asked to go
        response = self.client.get(f"{reverse('task-list')}?started=true&pagesize=5", HTTP_ACCEPT="text/html")

        assert response.status_code == 302, response.status_code
        assert "&amp;" not in response["Location"], response["Location"]
        nexturl = urllib.parse.unquote(
            urllib.parse.parse_qs(urllib.parse.urlparse(response["Location"]).query)["next"][0]
        )
        assert nexturl == f"{reverse('task-list')}?started=true&pagesize=5", nexturl

    def test_an_anonymous_api_request_is_not_redirected(self) -> None:
        response = self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json")

        assert response.status_code == 403, response.status_code

    def test_the_queue_page_reloads_itself_when_its_session_has_gone(self) -> None:
        # the poll asks for JSON, so it now gets a real 403 instead of the redirect it used to
        # follow. Nothing navigates on the page's behalf any more, so the polling code has to
        # recognise the status itself or the page sits showing pre-logout tasks forever.
        frontendpath = Path(settings.FRONTEND_SRC_DIR, "tasklist.jsx").read_text(encoding="utf-8")
        # matched on the name rather than on the exact declaration, which this has now pinned twice:
        # once on the parameter list (a second parameter broke it) and once on it being a class
        # method (converting the component to hooks broke it). Both failed with a message about the
        # match rather than about session handling.
        decl = re.search(r"^\s*(?:const\s+)?fetchData\b", frontendpath, re.MULTILINE)
        assert decl is not None, "could not find the fetchData declaration"
        pollbody = frontendpath[decl.end() :]

        assert "response.status == 401 || response.status == 403" in pollbody, (
            "fetchData must handle an expired session; a 401/403 is no longer a redirect"
        )
        assert "window.location.reload()" in pollbody


class FromApiDetectionTests(TestCase):
    """from_api decides whether a result email is sent, so it must not depend on the Referer header.

    A browser is free not to send one (a no-referrer policy, a privacy extension), and such a
    submission used to be filed as an API request: the user ticked "Email me when completed" and
    never heard anything back.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="apidetect", email="ad@example.com", password="testpassword123")

    def test_a_session_submission_without_a_referer_is_not_from_api(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 201, response.content
        assert Task.objects.get(id=response.json()["id"]).from_api is False

    def test_a_token_submission_is_from_api(self) -> None:
        from rest_framework.authtoken.models import Token

        token = Token.objects.create(user=self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
            HTTP_AUTHORIZATION=f"Token {token.key}",
            # a script can send a Referer too, so its presence must not be what decides this
            HTTP_REFERER="https://fallingstar-data.com/forcedphot/queue/",
        )

        assert response.status_code == 201, response.content
        assert Task.objects.get(id=response.json()["id"]).from_api is True


class UsageChartTests(TestCase):
    """The usage chart mirrors two halves about a day axis, each on its own scale.

    Every series is split by from_api, so each half counts its own submitters, and the unfinished
    tasks are split again on attempt_count.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="usagechart", email="uc@example.com", password=None)
        caches["usagestats"].clear()

    def make_task(self, *, from_api: bool, request_type: str = "FP", finished: bool = True, attempts: int = 0) -> Task:
        return Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            request_type=request_type,
            from_api=from_api,
            attempt_count=attempts,
            finishtimestamp=timezone.now() if finished else None,
        )

    def chart(self) -> str:
        """Return the chart as the page receives it, as one string to search."""
        response = self.client.get(reverse("statsusagechart"))

        assert response.status_code == 200, response.status_code

        return json.dumps(response.json()["item"])

    def today_count(self, item: str, series: str) -> float:
        """Return today's value of one series of the ColumnDataSource.

        Bokeh writes each series as a ["name", [...]] pair, and the last column of a series is
        today.
        """
        marker = f'["{series}", '
        assert marker in item, series

        return json.loads(item.split(marker, maxsplit=1)[1].split("]", maxsplit=1)[0] + "]")[-1]

    def test_the_chart_renders_with_tasks_of_every_origin(self) -> None:
        for from_api in (True, False):
            for request_type in ("FP", "IMGZIP"):
                self.make_task(from_api=from_api, request_type=request_type)

        response = self.client.get(reverse("statsusagechart"))

        assert response.status_code == 200, response.status_code
        item = response.json()["item"]
        assert item["doc"]
        assert item["root_id"]

    def legend_labels(self, item: str) -> list[str]:
        """Return the series the legend names, in the order it names them."""
        return [
            block.split('"value": "', maxsplit=1)[1].split('"', maxsplit=1)[0]
            for block in item.split('"name": "LegendItem"')[1:]
        ]

    def test_a_series_with_no_tasks_is_not_named_in_the_legend(self) -> None:
        # on a healthy fortnight nothing has been attempted and left unfinished, and a colour that
        # is nowhere on the chart is not a key to the chart
        self.make_task(from_api=True, request_type="FP")

        labels = self.legend_labels(self.chart())

        assert labels == ["Finished, photometry"], labels

    def test_a_series_the_other_half_has_tasks_for_is_still_named(self) -> None:
        self.make_task(from_api=True, request_type="FP")
        self.make_task(from_api=False, finished=False, attempts=2)

        labels = self.legend_labels(self.chart())

        assert labels == ["Attempted, unfinished", "Finished, photometry"], labels

    def test_the_chart_renders_with_no_tasks_at_all(self) -> None:
        # every peak is then zero, which is the divisor each half is scaled by
        response = self.client.get(reverse("statsusagechart"))

        assert response.status_code == 200, response.status_code

    def test_an_api_image_request_is_counted_on_the_api_half(self) -> None:
        # an unfiltered IMGZIP series put every image request on the web half, so a task that
        # waited on the API side moved across when it finished
        self.make_task(from_api=True, request_type="IMGZIP")

        item = self.chart()

        assert self.today_count(item, "api_img") == 1
        assert self.today_count(item, "web_img") == 0

    def test_a_finished_solar_system_stack_stays_on_the_chart(self) -> None:
        # The two unfinished series count a task of any type. A type that no finished series
        # counted would therefore leave the queued band and reappear nowhere, and the total of
        # that day would fall as its tasks finished.
        self.make_task(from_api=True, request_type="SSOSTACK")

        item = self.chart()

        assert self.today_count(item, "api_img") == 1

    def test_a_task_the_runner_gave_up_on_is_told_from_one_that_is_waiting_its_turn(self) -> None:
        # the two say different things about the server: a queue is busy, a task the runner started
        # and did not finish is a fault
        self.make_task(from_api=True, finished=False, attempts=0)
        self.make_task(from_api=True, finished=False, attempts=3)

        item = self.chart()

        assert self.today_count(item, "api_queue") == 1
        assert self.today_count(item, "api_stall") == 1

    def test_a_finished_task_counts_as_finished_however_many_attempts_it_took(self) -> None:
        self.make_task(from_api=True, finished=True, attempts=4)

        item = self.chart()

        assert self.today_count(item, "api_fp") == 1
        assert self.today_count(item, "api_stall") == 0

    def test_each_half_is_drawn_against_its_own_scale(self) -> None:
        """The two halves are on their own scales, so neither flattens the other.

        A hundred API tasks and one web task both land on a round top tick, so both halves reach
        the same distance from the zero line on their busiest day. The tick labels are what say
        that those two distances are not the same number of tasks.
        """
        for _ in range(100):
            self.make_task(from_api=True)
        self.make_task(from_api=False)

        item = self.chart()

        # the cap is the last stretch of a stack, so its far edge is where the stack ends
        assert abs(self.today_count(item, "api_cap_far") - 1.0) < 1e-9
        assert abs(self.today_count(item, "web_cap_far") + 1.0) < 1e-9

    def test_the_tallest_bar_stops_below_the_top_gridline(self) -> None:
        # the room this leaves at the top of each half is where the name of that half is written
        for _ in range(90):
            self.make_task(from_api=True)

        item = self.chart()

        # 90 tasks against a top gridline of 100
        assert self.today_count(item, "api_fp_far") < 0.95

    def test_the_outermost_segment_is_drawn_by_the_cap(self) -> None:
        # only then can the corners the stack ends with be rounded. A cap over part of that segment
        # would round its corners onto the square end underneath, which is the same colour.
        for _ in range(100):
            self.make_task(from_api=True)

        item = self.chart()

        # photometry is the only series here, so the cap is the whole of that day's stack
        assert self.today_count(item, "api_fp_near") == self.today_count(item, "api_fp_far")
        assert self.today_count(item, "api_cap_near") == self.today_count(item, "api_fp_near")

    def test_the_cap_is_the_outermost_segment_and_no_more(self) -> None:
        # a taller one would cover the segment below as well, and show its colour for that day
        for _ in range(100):
            self.make_task(from_api=True, request_type="FP")
        self.make_task(from_api=True, request_type="IMGZIP")

        item = self.chart()

        # the image series is outermost, so the photometry beneath it is drawn in full
        assert self.today_count(item, "api_cap_near") == self.today_count(item, "api_img_near")
        assert self.today_count(item, "api_fp_far") == self.today_count(item, "api_img_near")

    def test_the_two_halves_do_not_meet_at_the_zero_line(self) -> None:
        # without the gap a day reads as one bar through the axis rather than as two
        self.make_task(from_api=True)
        self.make_task(from_api=False)

        item = self.chart()

        assert self.today_count(item, "api_fp_near") > 0.0
        assert self.today_count(item, "web_fp_near") < 0.0


class UsageChartTickTests(SimpleTestCase):
    """The y ticks of one half of the usage chart.

    The labels are written to no decimal place, and they name a number of tasks, so every tick has
    to be a whole number. The chart is drawn to the peak of its half, so no tick may exceed it.
    """

    def test_a_step_is_always_a_whole_number_of_tasks(self) -> None:
        for peak in range(1, 400):
            ticks = _usage_arm_ticks(peak)

            assert all(float(tick).is_integer() for tick in ticks), (peak, ticks)
            labels = [f"{tick:,.0f}" for tick in ticks]
            assert len(labels) == len(set(labels)), (peak, labels)

    def test_the_top_tick_is_the_first_round_number_above_the_peak(self) -> None:
        # the half is drawn against its top tick, so that tick has to hold the peak, and it has to
        # stay near it or the tallest bar of the half is drawn as a stub
        for peak in range(1, 400):
            top = _usage_arm_ticks(peak)[-1]

            assert top >= peak, peak
            assert top < 2 * peak, peak

    def test_the_ladder_is_coarse_enough_to_read(self) -> None:
        for peak in range(1, 10000):
            assert len(_usage_arm_ticks(peak)) <= 6, peak

    def test_a_half_with_no_tasks_has_only_its_zero(self) -> None:
        assert _usage_arm_ticks(0) == [0.0]


# the header line of a forced photometry result file. Module level because two unrelated test
# classes build result files from it, and reaching across for another class's attribute made the
# coupling invisible to a reader of either one.
def setUpModule() -> None:
    """Send the log and the status file of the task runner to a temporary directory.

    Each page reads the status file. A task runner in the same checkout writes it, with the ids of
    its own tasks, and the ids of the test database are the same numbers.
    """
    logdir = Path(unittest.enterModuleContext(tempfile.TemporaryDirectory()))
    unittest.enterModuleContext(mock.patch.object(runnerstatus, "LOG_DIR", logdir))
    unittest.enterModuleContext(mock.patch.object(runnerstatus, "STATUS_PATH", logdir / "taskrunner_status.json"))


RESULTFILE_HEADER = "###MJD m dm uJy duJy F err chi/N RA Dec x y maj min phi apfit mag5sig Sky Obs"
# one row the plot view keeps: duJy is under its 4000 limit and chi/N under its 100
RESULTFILE_DATAROW = "59000.0 19.0 0.1 100 10 o 0 1.0 1.0 2.0 0 0 0 0 0 0 20.0 0 x\n"


def write_plotscript_stubs(staticroot: str) -> None:
    """Put a plotting script where resultplotdatajs will look for it under STATIC_ROOT.

    The view appends the script to any response that carries data. This function writes only the
    minified bundle. Django's test runner turns DEBUG off whatever the settings module says, and
    with DEBUG off the view reads the bundle from STATIC_ROOT, not the source from FRONTEND_SRC_DIR.
    """
    plotscript = Path(staticroot, "js", "lightcurveplotly.min.js")
    plotscript.parent.mkdir(parents=True, exist_ok=True)
    plotscript.write_text("/* stub */\n", encoding="utf-8")


class ClientLocationTests(TestCase):
    """X-Forwarded-For is written by whoever sends the request unless a proxy in front maintains it.

    Nothing in this deployment does (httpconf.txt sets X-Forwarded-Proto and not this), so reading
    the leftmost entry of it meant the client chose its own country_code — and, because the string
    was handed to GeoIP2 unparsed, a *name* there was passed to socket.gethostbyname(): an
    arbitrary DNS lookup made by the server, with no timeout, on a name the caller picked. A value
    that resolved to nothing raised socket.gaierror out of task creation as a 500 and an admin
    email.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="located", email="l@example.com", password=None)
        self.client.force_login(self.user)

    @staticmethod
    def fake_reader():
        reader = mock.Mock()
        reader.city.return_value = {"country_code": "ZZ", "region_code": "QQ"}
        return reader

    def submit(self, **extra):
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
            **extra,
        )

    def created_task(self, response: t.Any) -> Task:
        assert response.status_code == 201, response.content
        return Task.objects.get(id=response.json()["id"])

    def test_x_forwarded_for_is_ignored_without_a_trusted_proxy(self) -> None:
        # pinned rather than left to the environment: TRUSTED_PROXY_COUNT follows
        # ATLASSERVER_TRUSTED_PROXY_COUNT, which load_dotenv applies from a developer's .env, and
        # this is the test of the secure default
        with (
            override_settings(TRUSTED_PROXY_COUNT=0),
            mock.patch("atlasserver.forcephot.views.geoip_reader") as reader,
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        # REMOTE_ADDR is 127.0.0.1 for the test client, so there is nothing to look up
        assert reader.call_count == 0
        assert task.country_code is None, task.country_code

    def test_a_hostname_in_x_forwarded_for_is_never_resolved(self) -> None:
        # asserted with the header trusted, which is the configuration that would reach a lookup
        # at all: the name must be rejected by parsing, not merely by being ignored
        with override_settings(TRUSTED_PROXY_COUNT=1), mock.patch("socket.gethostbyname") as resolve:
            response = self.submit(HTTP_X_FORWARDED_FOR="attacker-controlled.example.com")

        assert response.status_code == 201, response.content
        assert resolve.call_count == 0, resolve.call_args_list

    def test_an_unparseable_address_does_not_fail_the_submission(self) -> None:
        # this used to escape as socket.gaierror, i.e. an HTTP 500 for a valid task request
        with override_settings(TRUSTED_PROXY_COUNT=1), mock.patch("socket.gethostbyname") as resolve:
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="not an ip"))

        assert resolve.call_count == 0, resolve.call_args_list
        assert task.country_code is None, task.country_code

    def test_a_trusted_proxy_hop_is_used_when_one_is_configured(self) -> None:
        reader = self.fake_reader()
        with (
            override_settings(TRUSTED_PROXY_COUNT=1),
            mock.patch("atlasserver.forcephot.views.geoip_reader", return_value=reader),
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        # the parsed address, not a string: GeoIP2.city() accepts one, and passing it keeps the
        # gethostbyname fallback inside GeoIP2._query structurally unreachable
        assert reader.city.call_args.args == (ipaddress.ip_address("8.8.8.8"),), reader.city.call_args
        assert task.country_code == "ZZ"
        assert task.region == "QQ"

    def test_only_the_hop_the_trusted_proxy_saw_is_read(self) -> None:
        # the client prepended its own entry; with one trusted proxy, only the last one counts
        reader = self.fake_reader()
        with (
            override_settings(TRUSTED_PROXY_COUNT=1),
            mock.patch("atlasserver.forcephot.views.geoip_reader", return_value=reader),
        ):
            self.created_task(self.submit(HTTP_X_FORWARDED_FOR="1.1.1.1, 8.8.8.8"))

        assert reader.city.call_args.args == (ipaddress.ip_address("8.8.8.8"),), reader.city.call_args

    def test_a_bracketed_ipv6_hop_is_understood(self) -> None:
        # nginx and several load balancers write an IPv6 address with a port this way, and
        # ipaddress.ip_address() rejects the brackets
        reader = self.fake_reader()
        with (
            override_settings(TRUSTED_PROXY_COUNT=1),
            mock.patch("atlasserver.forcephot.views.geoip_reader", return_value=reader),
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="[2001:4860:4860::8888]:443"))

        assert reader.city.call_args.args == (ipaddress.ip_address("2001:4860:4860::8888"),), reader.city.call_args
        assert task.country_code == "ZZ"

    def test_a_chain_shorter_than_the_proxy_count_is_not_trusted(self) -> None:
        # two proxies are supposed to have appended, so a single entry is a forged header
        with override_settings(TRUSTED_PROXY_COUNT=2), mock.patch("atlasserver.forcephot.views.geoip_reader") as reader:
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        assert reader.call_count == 0
        assert task.country_code is None, task.country_code

    def test_private_and_loopback_addresses_are_not_looked_up(self) -> None:
        for address in ("127.0.0.1", "10.1.2.3", "192.168.0.7", "172.16.0.1", "::1", "fd00::1"):
            with (
                self.subTest(address=address),
                override_settings(TRUSTED_PROXY_COUNT=1),
                mock.patch("atlasserver.forcephot.views.geoip_reader") as reader,
            ):
                self.created_task(self.submit(HTTP_X_FORWARDED_FOR=address))
                assert reader.call_count == 0, address

    def test_an_address_the_database_does_not_list_is_handled_quietly(self) -> None:
        # a routine outcome, not a fault: logging it would put a line in the log for a share of
        # perfectly ordinary submissions
        from geoip2.errors import AddressNotFoundError

        reader = mock.Mock()
        reader.city.side_effect = AddressNotFoundError("no such address")
        with (
            override_settings(TRUSTED_PROXY_COUNT=1),
            mock.patch("atlasserver.forcephot.views.geoip_reader", return_value=reader),
            self.assertNoLogs("atlasserver.forcephot.views"),
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        assert task.country_code is None, task.country_code

    def test_an_unusable_database_is_reported_rather_than_swallowed(self) -> None:
        from maxminddb import InvalidDatabaseError

        reader = mock.Mock()
        reader.city.side_effect = InvalidDatabaseError("corrupt")
        with (
            override_settings(TRUSTED_PROXY_COUNT=1),
            mock.patch("atlasserver.forcephot.views.geoip_reader", return_value=reader),
            self.assertLogs("atlasserver.forcephot.views", level="ERROR"),
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        assert task.country_code is None, task.country_code

    def test_a_missing_database_does_not_fail_the_submission(self) -> None:
        # geoip_reader() stats the file, so a deleted database surfaces as FileNotFoundError
        geoip_reader_forget()
        self.addCleanup(geoip_reader_forget)
        with (
            override_settings(TRUSTED_PROXY_COUNT=1, GEOIP_PATH=tempfile.gettempdir()),
            self.assertLogs("atlasserver.forcephot.views", level="ERROR"),
        ):
            task = self.created_task(self.submit(HTTP_X_FORWARDED_FOR="8.8.8.8"))

        assert task.country_code is None, task.country_code

    def test_the_reader_is_kept_but_rebuilt_when_the_database_changes(self) -> None:
        # constructing one opens and memory-maps the database, which was being paid again on every
        # request that created a task — but keeping it unconditionally means the monthly
        # update_geoipdatabase.sh replacement is never picked up by a running worker
        geoip_reader_forget()
        self.addCleanup(geoip_reader_forget)
        with tempfile.TemporaryDirectory() as tmpdir:
            dbpath = Path(tmpdir, "GeoLite2-City.mmdb")
            dbpath.write_bytes(b"first database")
            with (
                override_settings(GEOIP_PATH=tmpdir),
                mock.patch("atlasserver.forcephot.views.GeoIP2") as geoip2class,
            ):
                geoip_reader()
                geoip_reader()
                assert geoip2class.call_count == 1, geoip2class.call_count

                dbpath.write_bytes(b"a replacement database of a different size")
                geoip_reader()
                assert geoip2class.call_count == 2, geoip2class.call_count


class TaskDetailIsPublicTests(TestCase):
    """A single task is readable by anyone, including anonymously, and is meant to be.

    Why is explained on ForcePhotPermission.has_object_permission. Pinned by a test because the
    task *list* is scoped to the requesting user and cross-user writes are refused, which together
    make the public detail view look like an oversight when it is not.
    """

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="detailowner", email="do@example.com", password=None)
        self.other = User.objects.create_user(username="detailother", email="dt@example.com", password=None)
        self.staff = User.objects.create_user(
            username="detailstaff", email="ds@example.com", password=None, is_staff=True
        )
        self.task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, comment="shared")

    def get_detail(self, accept="application/json"):
        return self.client.get(reverse("task-detail", args=[self.task.id]), HTTP_ACCEPT=accept)

    def test_the_owner_can_read_it(self) -> None:
        self.client.force_login(self.owner)
        response = self.get_detail()
        assert response.status_code == 200, response.status_code
        assert response.json()["comment"] == "shared"

    def test_another_user_can_read_it(self) -> None:
        self.client.force_login(self.other)
        response = self.get_detail()
        assert response.status_code == 200, response.status_code
        assert response.json()["comment"] == "shared"

    def test_an_anonymous_caller_can_read_it(self) -> None:
        response = self.get_detail()
        assert response.status_code == 200, response.status_code
        assert response.json()["comment"] == "shared"

    def test_an_anonymous_browser_gets_the_task_page(self) -> None:
        response = self.get_detail(accept="text/html")
        assert response.status_code == 200, response.status_code

    def test_the_owner_fields_are_kept_to_the_owner_and_to_staff(self) -> None:
        """What is public is the measurement, not who asked for it or where their webhook goes.

        The callback carries no signature and no shared secret, so its URL is the whole credential
        for whatever it points at -- and such URLs routinely hold a secret in the path or query.
        The user id and the username say who asked for the measurement. Task ids are sequential,
        so a reader who could see these fields could walk them and collect every user's. Staff
        read them: an administrator looks at the task page to see whose task it is.
        """
        self.task.callback_url = "https://hooks.example.com/t/secret-token"
        self.task.save(update_fields=["callback_url"])
        shown = {
            "callback_url": "https://hooks.example.com/t/secret-token",
            "user_id": self.owner.pk,
            "username": "detailowner",
        }
        # a field added to the tuple fails here until this test says what each caller sees
        assert set(shown) == set(ForcePhotTaskSerializer.OWNER_ONLY_FIELDS)
        hidden = dict.fromkeys(shown)

        for caller, expected in ((None, hidden), (self.other, hidden), (self.owner, shown), (self.staff, shown)):
            with self.subTest(caller=caller and caller.username):
                self.client.logout()
                if caller is not None:
                    self.client.force_login(caller)

                body = self.get_detail().json()

                # every key is present for every caller, so the shape does not depend on who asks
                assert {field: body[field] for field in expected} == expected, body

    def test_the_entity_tag_distinguishes_the_two_bodies(self) -> None:
        # the body now depends on who is asking, so a single tag for both would let a caller
        # presenting the other one's tag be answered 304 with a body never meant for them
        self.task.callback_url = "https://hooks.example.com/t/secret-token"
        self.task.save(update_fields=["callback_url"])

        self.client.force_login(self.owner)
        owneretag = self.get_detail()["ETag"]

        self.client.logout()
        anonetag = self.get_detail()["ETag"]

        assert owneretag
        assert anonetag
        assert owneretag != anonetag, "one tag describes two different bodies"

    def test_the_owner_still_reads_it_back_from_the_task_list(self) -> None:
        # the list is scoped to the requesting user, so it cannot leak; what it must not do is
        # hide the field from the one caller who is allowed to see it
        self.task.callback_url = "https://hooks.example.com/t/secret-token"
        self.task.save(update_fields=["callback_url"])
        self.client.force_login(self.owner)

        body = self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json").json()

        assert body["results"][0]["callback_url"] == "https://hooks.example.com/t/secret-token"

    def test_a_list_render_blanks_them_for_a_non_owner(self) -> None:
        # the rule belongs to the serializer rather than to one view, so it has to hold under
        # many=True as well: the list view is scoped to the requester today, and this is what
        # keeps the owner fields safe if that ever stops being true
        self.task.callback_url = "https://hooks.example.com/t/secret-token"
        self.task.save(update_fields=["callback_url"])
        request = RequestFactory().get("/")
        request.user = self.other

        data = ForcePhotTaskSerializer([self.task], many=True, context={"request": request}).data

        for field in ForcePhotTaskSerializer.OWNER_ONLY_FIELDS:
            assert data[0][field] is None, field

    def test_the_same_caller_may_read_but_not_change(self) -> None:
        # the boundary this class exists to describe, asserted on one caller in one test: the
        # refusal on its own is PermissionResponseTests' subject, the contrast is this one's
        self.client.force_login(self.other)

        assert self.get_detail().status_code == 200

        response = self.client.patch(
            reverse("task-detail", args=[self.task.id]),
            data=json.dumps({"comment": "hijacked"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        assert response.status_code == 403, response.status_code


class TaskResultsArePublicTests(TestCase):
    """The result files a task produced are public, like the task detail itself.

    Why is explained on ForcePhotPermission.has_object_permission; these views take a task id and
    no credentials, and this pins that a hardening pass does not quietly lock the data.
    """

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="fileowner", email="fo@example.com", password=None)
        self.task = Task.objects.create(
            user=self.owner, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), request_type="IMGZIP"
        )
        caches["taskderived"].clear()

    def urls(self) -> list[str]:
        return [
            reverse("taskresultdata", args=[self.task.id]),
            reverse("taskpreviewimage", args=[self.task.id]),
            reverse("taskimagezip", args=[self.task.id]),
            reverse("taskpdfplot", args=[self.task.id]),
            reverse("resultplotdatajs", args=[self.task.id]),
        ]

    def write_result_files(self, tmpdir: str) -> None:
        prefix = Path(tmpdir, self.task.localresultfileprefix())
        prefix.parent.mkdir(parents=True, exist_ok=True)
        # a header with no data rows: enough for the plot view to parse and answer, without
        # needing the plotting script it appends only when there is something to plot
        prefix.with_suffix(".txt").write_text(RESULTFILE_HEADER + "\n")
        for suffix in (".jpg", ".zip", ".pdf"):
            prefix.with_suffix(suffix).write_text("results")

    def test_an_anonymous_caller_can_read_every_result_view(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)
            for url in self.urls():
                with self.subTest(url=url):
                    assert self.client.get(url).status_code == 200, url

    def test_another_user_can_read_them_too(self) -> None:
        other = User.objects.create_user(username="fileother", email="ft@example.com", password=None)
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)
            self.client.force_login(other)
            for url in self.urls():
                with self.subTest(url=url):
                    assert self.client.get(url).status_code == 200, url

    @staticmethod
    @contextlib.contextmanager
    def file_goes_after_check(target: Path, checks_before: int = 0) -> t.Generator[None]:
        """Remove target just after the view checks it with is_file, as a delete at that time does.

        checks_before is the number of checks of target that the view makes before the last one.
        """
        real_is_file = Path.is_file
        seen = itertools.count()

        def is_file(path: Path) -> bool:
            found = real_is_file(path)
            if path == target and next(seen) == checks_before:
                target.unlink()
            return found

        with mock.patch.object(Path, "is_file", is_file):
            yield

    def test_a_file_deleted_after_the_check_is_not_a_server_error(self) -> None:
        # the view checks the file and then opens it, and a delete of the task can come between
        cases = [
            ("taskresultdata", ".txt", 0, 404),
            ("taskpdfplot", ".pdf", 1, 404),
            # a data file that does not exist gives an empty plot, and not a 404
            ("resultplotdatajs", ".txt", 0, 200),
        ]
        self.task.request_type = "FP"
        self.task.save()
        for urlname, suffix, checks_before, expected in cases:
            with (
                self.subTest(url=urlname),
                tempfile.TemporaryDirectory() as tmpdir,
                override_settings(STATIC_ROOT=tmpdir),
            ):
                self.write_result_files(tmpdir)
                target = Path(tmpdir, self.task.localresultfileprefix()).with_suffix(suffix)
                with self.file_goes_after_check(target, checks_before):
                    response = self.client.get(reverse(urlname, args=[self.task.id]))

                assert response.status_code == expected, response.status_code
                assert not target.exists(), "the test did not remove the file"
                if urlname == "resultplotdatajs":
                    assert not response.content, response.content[:200]


class ResultPlotDataColumnTests(TestCase):
    """A result file this view cannot read must give an empty plot, not a server error.

    The guard turns an unusable file into a blank plot, and the handler around the parse catches
    ValueError. df.query("F == @filterband") resolves "F" by name, and pandas raises
    UndefinedVariableError for a name it cannot find -- a NameError, so neither the guard (which
    did not name the column) nor the handler (which catches a different class) stopped it.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="plotcols", email="pc@example.com", password=None)
        self.task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), request_type="FP"
        )
        caches["taskderived"].clear()

    def tearDown(self) -> None:
        caches["taskderived"].clear()

    def request_plot(self, header: str, rows: str = "") -> t.Any:
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, self.task.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text(header + "\n" + rows)

            write_plotscript_stubs(tmpdir)

            return self.client.get(reverse("resultplotdatajs", args=[self.task.id]))

    @staticmethod
    def datarow(mjd: object, ujy: object, dujy: object) -> str:
        """Return RESULTFILE_DATAROW with a different date, flux, and flux error."""
        return f"{mjd} 19.0 0.1 {ujy} {dujy} o 0 1.0 1.0 2.0 0 0 0 0 0 0 20.0 0 x\n"

    def test_a_file_with_no_filter_column_gives_an_empty_plot(self) -> None:
        # every column the view reads except F, so the old guard let it through
        header = "###MJD m dm uJy duJy err chi/N RA Dec x y maj min phi apfit mag5sig Sky Obs"
        rows = "59000.0 19.0 0.1 100 10 0 1.0 1.0 2.0 0 0 0 0 0 0 20.0 0 x\n"

        response = self.request_plot(header, rows)

        assert response.status_code == 200, response.status_code
        assert b"jslcdataglobal" not in response.content, "a file with no F column was plotted anyway"

    def test_a_complete_file_is_still_plotted(self) -> None:
        response = self.request_plot(RESULTFILE_HEADER, RESULTFILE_DATAROW)

        assert response.status_code == 200, response.status_code
        assert b"jslcdataglobal" in response.content, "a readable file produced no plot data"

    def test_a_flux_outside_the_64_bit_range_drops_only_its_row(self) -> None:
        # an integer dtype for the flux columns makes pandas raise OverflowError for these values,
        # and OverflowError is not a ValueError
        toolarge = "99999999999999999999999"
        rows = (
            RESULTFILE_DATAROW
            + self.datarow(59001.0, toolarge, 10)
            + self.datarow(59002.0, f"-{toolarge}", 10)
            + self.datarow(59003.0, 100, toolarge)
            + self.datarow(59004.0, 100, f"-{toolarge}")
        )

        response = self.request_plot(RESULTFILE_HEADER, rows)

        assert response.status_code == 200, response.status_code
        content = response.content.decode()
        assert "jslcdata.push([[59000.0,100.0,10.0,19.0,0.1]]);" in content, content[:400]
        assert '"xmin": 59000.0, "xmax": 59000.0,' in content, content[:400]

    def test_a_file_with_only_a_flux_outside_the_64_bit_range_gives_an_empty_plot(self) -> None:
        rows = self.datarow(59001.0, "99999999999999999999999", 10)

        response = self.request_plot(RESULTFILE_HEADER, rows)

        assert response.status_code == 200, response.status_code
        assert b"jslcdataglobal" not in response.content, "the view plotted a row with an unusable flux"

    def test_a_date_a_flux_or_a_flux_error_that_is_not_finite_drops_only_its_row(self) -> None:
        # the float dtype parses each of these tokens, and none of them is a JavaScript literal
        rows = RESULTFILE_DATAROW
        mjd = 59001.0
        for token in ("1e999", "-1e999", "inf", "-inf", "nan"):
            rows += self.datarow(token, 100, 10)
            rows += self.datarow(mjd, token, 10)
            rows += self.datarow(mjd + 0.5, 100, token)
            mjd += 1.0

        response = self.request_plot(RESULTFILE_HEADER, rows)

        assert response.status_code == 200, response.status_code
        content = response.content.decode()
        assert "jslcdata.push([[59000.0,100.0,10.0,19.0,0.1]]);" in content, content[:400]
        assert '"xmin": 59000.0, "xmax": 59000.0,' in content, content[:400]

    def test_two_fields_with_no_space_between_them_give_an_empty_plot(self) -> None:
        # The flux and its error are one token, so each field after it moves one column to the
        # left. The filter letter is then in a float column, and the parser raises ValueError.
        rows = RESULTFILE_DATAROW + "59001.0 19.0 0.1 1000000000000000000000010 o 0 1.0 1.0 2.0 0 0 0 0 0 0 20.0 0 x\n"

        response = self.request_plot(RESULTFILE_HEADER, rows)

        assert response.status_code == 200, response.status_code
        assert b"jslcdataglobal" not in response.content, "the view plotted a file with a ragged row"


class ArchivedTaskResultTests(TestCase):
    """Deleting a finished task must put its results out of reach, not only out of the list.

    delete() archives the row and reclaims its files. The result file and plot views read the row
    by id, so without Task.live() they answered for a deleted task -- and while the data file was
    kept for a live image request, they served it to anyone, and taskpdfplot and resultplotdatajs
    rebuilt the .pdf and the cached plot data that the delete reclaimed.
    ForcePhotTaskViewSet.retrieve answers 404 for the same task.
    """

    def setUp(self) -> None:
        self.owner = User.objects.create_user(username="archowner", email="ao@example.com", password=None)
        self.task = Task.objects.create(
            user=self.owner, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), request_type="FP"
        )
        # a live image request: the case in which the parent's data file used to be kept
        self.child = self.task.new_imagerequest(user=self.owner, from_api=False)
        self.child.save()
        caches["taskderived"].clear()

    def tearDown(self) -> None:
        caches["taskderived"].clear()

    def urls(self) -> list[str]:
        return [
            reverse("taskresultdata", args=[self.task.id]),
            reverse("taskpreviewimage", args=[self.task.id]),
            reverse("taskpdfplot", args=[self.task.id]),
            reverse("resultplotdatajs", args=[self.task.id]),
        ]

    def write_result_files(self, tmpdir: str) -> None:
        prefix = Path(tmpdir, self.task.localresultfileprefix())
        prefix.parent.mkdir(parents=True, exist_ok=True)
        # a real data row, not just the header: the plot view writes nothing to its cache for a
        # file with no rows, so a header-only fixture would make the cache assertion below hold
        # whether or not the archived task was refused
        prefix.with_suffix(".txt").write_text(RESULTFILE_HEADER + "\n" + RESULTFILE_DATAROW)
        for suffix in (".jpg", ".pdf"):
            prefix.with_suffix(suffix).write_text("results")

        write_plotscript_stubs(tmpdir)

    def test_a_live_task_is_still_served(self) -> None:
        # the filter must not lock the data that is public on purpose
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)

            for url in self.urls():
                with self.subTest(url=url):
                    assert self.client.get(url).status_code == 200, url

    def test_the_results_of_a_deleted_task_are_not_served(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)
            self.task.delete()

            # the data file goes with the row: an image request works from its own copy
            assert not Path(tmpdir, self.task.localresultfileprefix()).with_suffix(".txt").exists()
            assert Task.objects.get(id=self.task.id).is_archived

            for url in self.urls():
                with self.subTest(url=url):
                    assert self.client.get(url).status_code == 404, url

    def test_the_child_id_does_not_reach_a_deleted_parent_preview(self) -> None:
        # the preview belongs to the parent and the child shares it, so filtering on the id in the
        # URL is not enough: the archived parent's image was still served under the child's id,
        # which is trivially guessable because the ids are sequential
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)
            self.child.finishtimestamp = timezone.now()
            self.child.save()

            assert self.client.get(reverse("taskpreviewimage", args=[self.child.id])).status_code == 200

            self.task.delete()

            # collected with the row, not merely hidden: results are served from STATIC_URL by the
            # web server without asking Django, so a file left on disk stays readable by any link
            # published before the delete
            prefix = Path(tmpdir, self.task.localresultfileprefix())
            assert not prefix.with_suffix(".jpg").exists(), "the preview outlived its row"
            assert not prefix.with_suffix(".txt").exists(), "the data file outlived its row"
            assert self.client.get(reverse("taskpreviewimage", args=[self.child.id])).status_code == 404

            # and with the file put back -- a row archived before the .jpg went with it, or a
            # copy that reappears -- the refusal has to come from the model, not from the disk
            prefix.with_suffix(".jpg").write_text("results")
            self.child.refresh_from_db()
            assert self.child.localresultpreviewimagefile is None, "the model resolved an archived parent's preview"
            assert self.client.get(reverse("taskpreviewimage", args=[self.child.id])).status_code == 404

    def test_the_plot_cache_is_not_repopulated_after_a_delete(self) -> None:
        # forget_derived_cache() drops the entry as part of the delete; a reader with no filter
        # re-read the surviving .txt and wrote it straight back, for another thirty days
        cachekey = misc.resultplotdatajs_cachekey(self.task.id)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_files(tmpdir)

            # the control: this fixture really does produce something worth caching, so the
            # assertion after the delete is about the delete and not about an empty plot
            self.client.get(reverse("resultplotdatajs", args=[self.task.id]))
            assert caches["taskderived"].get(cachekey) is not None, "the fixture caches nothing"

            self.task.delete()
            assert caches["taskderived"].get(cachekey) is None, "the delete left the entry behind"

            self.client.get(reverse("resultplotdatajs", args=[self.task.id]))

            assert caches["taskderived"].get(cachekey) is None


class RequestImagesTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="imgreq", email="i@example.com", password=None)

    def test_creating_an_imgzip_through_the_api_names_the_endpoint_that_does_it(self) -> None:
        """The old message asked for parent_task_id, which this serializer will not accept.

        parent_task_id is neither a model field name nor a relation name, so ModelSerializer builds
        it as a ReadOnlyField and to_internal_value drops it. Every such request was therefore a
        400 the client could not satisfy, for a request type the generated schema advertises.
        """
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"request_type": "IMGZIP", "parent_task_id": parent.id, "ra": 1.0, "dec": 2.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.content
        body = json.dumps(response.json())
        assert "requestimages" in body, body
        assert "parent_task_id" not in body, "the error still asks for a field this serializer drops"
        assert not Task.objects.filter(request_type="IMGZIP").exists()

    def test_a_failed_image_request_does_not_block_a_new_one(self) -> None:
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
        ):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")

            assert self.client.post(reverse("requestimages", args=[parent.id])).status_code == 302
            # a request that waits, and a request with images, are the one request of the task
            assert self.client.post(reverse("requestimages", args=[parent.id])).status_code == 409
            first = Task.objects.get(request_type="IMGZIP")
            Task.objects.filter(pk=first.pk).update(finishtimestamp=timezone.now())
            assert self.client.post(reverse("requestimages", args=[parent.id])).status_code == 409

            Task.objects.filter(pk=first.pk).update(error_msg="The task reached the time limit")
            detail = self.client.get(reverse("task-detail", args=[parent.id]), HTTP_ACCEPT="application/json").json()
            assert detail["imagerequest_task_id"] is None, detail
            assert detail["imagerequest_finished"] is None, detail
            assert self.client.post(reverse("requestimages", args=[parent.id])).status_code == 302

        assert Task.objects.filter(request_type="IMGZIP").count() == 2

    def test_an_image_request_takes_its_own_copy_of_the_data_file(self) -> None:
        # outside STATIC_ROOT, named for the request: the parent's file can then go whenever the
        # parent is deleted, and nothing a deleted task owned stays at a public path for it
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
        ):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")

            response = self.client.post(reverse("requestimages", args=[parent.id]))

            assert response.status_code == 302, response.status_code
            child = Task.objects.get(request_type="IMGZIP")
            assert child.inputfile() == Path(inputsdir, f"job{child.id:05d}.txt")
            assert child.inputfile().read_text() == "observations"
            assert not str(child.inputfile()).startswith(tmpdir), "the copy is at a public path"

    def test_the_parent_row_is_locked_while_the_request_is_created(self) -> None:
        # two overlapping requests for one parent must not both find no live image request, and a
        # delete of the parent must not reclaim the data file under the copy being made of it.
        # SQLite has no row locks and Django emits nothing for it there; MySQL, which CI and
        # production use, does.
        if not connection.features.has_select_for_update:
            self.skipTest("this database has no SELECT ... FOR UPDATE")

        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")

            with CaptureQueriesContext(connection) as queries:
                self.client.post(reverse("requestimages", args=[parent.id]))

        parentreads = [q["sql"] for q in queries if "forcephot_task" in q["sql"] and f"= {parent.id}" in q["sql"]]
        assert any("FOR UPDATE" in sql for sql in parentreads), parentreads

    def test_the_user_row_is_locked_before_the_count_of_image_requests(self) -> None:
        # parallel requests for different parents each lock only their own parent. Without a lock
        # on the user row, each of them counts the same image requests and passes the limit.
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)
        locked: list[type[models.Model]] = []
        real_select_for_update = models.QuerySet.select_for_update

        def record(queryset: models.QuerySet, *args: t.Any, **kwargs: t.Any) -> models.QuerySet:
            locked.append(queryset.model)
            return real_select_for_update(queryset, *args, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")

            with (
                mock.patch.object(models.QuerySet, "select_for_update", record),
                CaptureQueriesContext(connection) as queries,
            ):
                response = self.client.post(reverse("requestimages", args=[parent.id]))

        assert response.status_code == 302, response.status_code
        assert User in locked, locked
        if connection.features.has_select_for_update:
            assert any("FOR UPDATE" in q["sql"] and "auth_user" in q["sql"] for q in queries), [
                q["sql"] for q in queries
            ]

    def test_a_queued_request_without_its_own_input_gets_a_copy_before_the_parent_goes(self) -> None:
        # an image request from before requests had their own copy reads the parent's file when
        # it is dispatched; deleting the parent used to remove that file and fail the request
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        child = parent.new_imagerequest(user=self.user, from_api=False)
        child.save()

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputs,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputs)),
        ):
            datafile = Path(tmpdir, parent.localresultfileprefix()).with_suffix(".txt")
            datafile.parent.mkdir(parents=True, exist_ok=True)
            datafile.write_text("observations")
            assert not child.inputfile().exists()

            parent.delete()

            assert not datafile.exists(), "the parent's data file was kept"
            assert child.inputfile().read_text() == "observations", "the queued request lost its input"

    def test_a_delete_takes_the_same_lock_before_it_reclaims_files(self) -> None:
        # a delete of the parent locks its row first, so it waits for a copy of its data file that
        # an image request is making, rather than reclaiming the file under it
        if not connection.features.has_select_for_update:
            self.skipTest("this database has no SELECT ... FOR UPDATE")

        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())

        with CaptureQueriesContext(connection) as queries:
            parent.delete()

        assert any("FOR UPDATE" in q["sql"] for q in queries), [q["sql"] for q in queries]

    def test_the_queue_recalculation_waits_for_the_commit(self) -> None:
        # requested inside the transaction, the runner could read the request, recalculate without
        # the new row, and count the request as handled; the row would then keep its provisional
        # position until the backstop
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")

            with (
                mock.patch.object(views, "request_queue_recalc") as recalc,
                self.captureOnCommitCallbacks() as callbacks,
            ):
                response = self.client.post(reverse("requestimages", args=[parent.id]))
                assert response.status_code == 302, response.status_code
                assert not recalc.called, "the recalculation was requested before the commit"

            assert len(callbacks) == 1, callbacks
            callbacks[0]()
            assert recalc.called, "no recalculation was registered for the commit"

    def test_a_request_whose_data_file_has_gone_queues_nothing(self) -> None:
        # nothing could ever be fetched for it, so the row is rolled back rather than queued for a
        # run that is certain to fail; the message is the one the runner would have given
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            response = self.client.post(reverse("requestimages", args=[parent.id]))

        assert response.status_code == 404, response.status_code
        assert "no longer available" in json.dumps(response.json())
        assert not Task.objects.filter(request_type="IMGZIP").exists(), "a request with no input was queued"

    def test_a_second_image_request_for_the_same_task_is_refused(self) -> None:
        # the child inherits every field from the parent, so a second one is the same request
        # again -- and it competes with the first for the result file named for that parent
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text(RESULTFILE_HEADER + "\n")

            first = self.client.post(reverse("requestimages", args=[parent.id]))
            second = self.client.post(reverse("requestimages", args=[parent.id]))

        assert first.status_code == 302, first.status_code
        assert second.status_code == 409, second.status_code
        assert Task.objects.filter(request_type="IMGZIP").count() == 1

    def test_image_requests_are_throttled_like_other_submissions(self) -> None:
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        self.client.force_login(self.user)
        caches["throttle"].clear()

        try:
            with mock.patch.object(ForcedPhotRateThrottle, "THROTTLE_RATES", {"forcephottasks": "2/min"}):
                statuses = [self.client.post(reverse("requestimages", args=[parent.id])).status_code for _ in range(3)]
        finally:
            caches["throttle"].clear()

        assert 429 in statuses, statuses

    def test_an_mpc_name_cannot_smuggle_an_imgzip_task_past_the_refusal(self) -> None:
        """The refusal used to sit inside the branch that handles ra/dec targets only.

        An IMGZIP task carries whichever target its parent had, so a request naming an mpc_name
        took the other branch and created a row with no parent. The runner cannot name a result
        file for one -- it formats parent_task_id, which is NULL -- so the worker dies before it
        can record a finish time, and the task is dispatched again on every pass forever.
        """
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"request_type": "IMGZIP", "mpc_name": "Makemake"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.content
        assert "requestimages" in json.dumps(response.json()), response.content
        assert not Task.objects.filter(request_type="IMGZIP").exists()

    def test_an_existing_image_request_can_still_be_edited(self) -> None:
        # the refusal above is for creation only: RequestImages makes the row, and its owner must
        # still be able to change the ordinary fields of it
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        child = parent.new_imagerequest(user=self.user, from_api=False)
        child.save()
        self.client.force_login(self.user)

        response = self.client.patch(
            reverse("task-detail", args=[child.id]),
            json.dumps({"comment": "edited"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200, response.content
        child.refresh_from_db()
        assert child.comment == "edited"
        # via the relation, not the attname: parent_task_id is the implicit column Django adds,
        # and the type checkers do not see it -- which is the same quirk that made the serializer
        # build it as a read-only field
        assert child.parent_task == parent

    def test_clearing_the_target_of_an_image_request_is_a_400(self) -> None:
        """An IMGZIP task needs a target like any other, and the database says so.

        The image request carries the parent's own coordinates and the runner dispatches on them,
        so there is no targetless one to accommodate. task_target_is_mpcname_or_radec requires a
        target of every row, and the serializer has to refuse one before the insert does, or the
        answer is an IntegrityError rather than a validation error.
        """
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        child = parent.new_imagerequest(user=self.user, from_api=False)
        child.save()

        self.client.force_login(self.user)
        response = self.client.patch(
            reverse("task-detail", args=[child.id]),
            json.dumps({"ra": None, "dec": None}),
            content_type="application/json",
        )

        assert response.status_code == 400, response.status_code
        child.refresh_from_db()
        assert (child.ra, child.dec) == (1.0, 2.0), (child.ra, child.dec)

    def test_get_is_not_allowed(self) -> None:
        # creating a task from a GET handler is not CSRF protected
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        response = self.client.get(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 405, response.status_code
        assert not Task.objects.filter(parent_task_id=task.id).exists()

    def test_post_creates_an_image_request(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.touch()

            self.client.force_login(self.user)
            response = self.client.post(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 302, response.status_code
        imagerequest = Task.objects.get(parent_task_id=task.id)
        assert imagerequest.request_type == "IMGZIP"
        # force_login authenticates with a session cookie, which is what the queue page sends
        assert imagerequest.from_api is False
        assert imagerequest.user_id == self.user.pk
        assert imagerequest.finishtimestamp is None

    def test_a_token_authenticated_image_request_is_from_api(self) -> None:
        # this endpoint accepts a token like the rest of the API, so it used to file every image
        # request a script made as a web task: the API figure of the usage chart lost them, and
        # they were kept for 183 days rather than the 31 days that API tasks get
        from rest_framework.authtoken.models import Token

        token = Token.objects.create(user=self.user)
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.touch()

            response = self.client.post(
                reverse("requestimages", args=[task.id]),
                HTTP_ACCEPT="application/json",
                HTTP_AUTHORIZATION=f"Token {token.key}",
            )

        assert response.status_code == 302, response.status_code
        imagerequest = Task.objects.get(parent_task_id=task.id)
        assert imagerequest.request_type == "IMGZIP"
        assert imagerequest.from_api is True

    def test_the_parents_completion_callback_is_not_inherited(self) -> None:
        # model_to_dict copies every editable field of the parent, so the image request used to
        # come out carrying the parent's callback_url: the API client that submitted the parent
        # was then POSTed a completion notification for a task it never created and had no way to
        # know about
        task = Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            finishtimestamp=timezone.now(),
            from_api=True,
            callback_url="https://example.com/hook",
        )
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.touch()

            self.client.force_login(self.user)
            response = self.client.post(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 302, response.status_code
        imagerequest = Task.objects.get(parent_task_id=task.id)
        assert imagerequest.callback_url is None, imagerequest.callback_url
        # the parent keeps its own
        task.refresh_from_db()
        assert task.callback_url == "https://example.com/hook"

    def test_url_used_by_the_frontend_has_a_trailing_slash(self) -> None:
        # APPEND_SLASH answers a slashless POST with a 301, and a browser retries a redirected
        # POST as a GET, which this endpoint no longer accepts
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        frontendpath = Path(settings.FRONTEND_SRC_DIR, "tasklist.jsx").read_text(encoding="utf-8")
        assert "'requestimages/'" in frontendpath, "tasklist.jsx must post to the slashed URL"

        self.client.force_login(self.user)
        response = self.client.post(f"/queue/{task.id}/requestimages", HTTP_ACCEPT="application/json")

        assert response.status_code == 301, response.status_code
        assert response["Location"] == reverse("requestimages", args=[task.id])

    def test_post_requires_ownership(self) -> None:
        other = User.objects.create_user(username="other", email="o2@example.com", password=None)
        task = Task.objects.create(user=other, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        self.client.force_login(self.user)

        response = self.client.post(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code in {302, 403}, response.status_code
        assert not Task.objects.filter(parent_task_id=task.id).exists()


class ProperMotionValidationTests(TestCase):
    def test_a_non_finite_proper_motion_is_a_400(self) -> None:
        # ra, dec and the MJD bounds each refuse NaN; the proper motions did not, and a NaN reached
        # the database (a 500 under MySQL) and the remote command line as pmra=nan
        user = User.objects.create_user(username="pm", email="pm@example.com", password=None)
        self.client.force_login(user)

        for field in ("propermotion_ra", "propermotion_dec"):
            with self.subTest(field=field):
                response = self.client.post(
                    reverse("task-list"),
                    data=json.dumps({"ra": 1.0, "dec": 2.0, "radec_epoch_year": 2020.0, field: "NaN"}),
                    content_type="application/json",
                    HTTP_ACCEPT="application/json",
                )

                assert response.status_code == 400, response.content
                assert field in response.json(), response.content


class StackRequestGateTests(TestCase):
    """The image stack request is offered to the accounts settings.TEST_USERS names, and to staff.

    The queue page's flag was a URL parameter the visitor could type, and the server checked nothing:
    any token holder could run the stacking script on the science machine.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="stacker", email="st@example.com", password=None)
        self.client.force_login(self.user)

    def submit_stack(self) -> t.Any:
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"request_type": "SSOSTACK", "mpc_name": "Makemake"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_an_ordinary_account_cannot_submit_one(self) -> None:
        response = self.submit_stack()

        assert response.status_code == 400, response.content
        assert "not enabled" in json.dumps(response.json())
        assert not Task.objects.filter(request_type="SSOSTACK").exists()

    def test_a_named_account_can(self) -> None:
        with override_settings(TEST_USERS=[self.user.pk]):
            response = self.submit_stack()

        assert response.status_code == 201, response.content

    def test_a_patch_cannot_turn_another_task_into_a_stack_request(self) -> None:
        # the gate covered creation only, so an ordinary account could submit a forced photometry
        # task for an MPC object and PATCH its request_type
        task = Task.objects.create(user=self.user, mpc_name="Makemake", request_type="FP")

        response = self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps({"request_type": "SSOSTACK"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.content
        task.refresh_from_db()
        assert task.request_type == "FP"

    def test_a_named_account_can_still_edit_its_stack_request(self) -> None:
        # the gate is for a task that becomes a stack request, not for one that already is
        task = Task.objects.create(user=self.user, mpc_name="Makemake", request_type="SSOSTACK")

        response = self.client.patch(
            reverse("task-detail", args=[task.id]),
            data=json.dumps({"comment": "edited"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 200, response.content

    def test_the_page_offers_the_option_by_the_same_rule(self) -> None:
        page = self.client.get(reverse("task-list"), HTTP_ACCEPT="text/html").content.decode()
        assert "const allow_stack_rock = false;" in page

        with override_settings(TEST_USERS=[self.user.pk]):
            page = self.client.get(reverse("task-list"), HTTP_ACCEPT="text/html").content.decode()
        assert "const allow_stack_rock = true;" in page


class AdminBulkDeleteTests(TestCase):
    """The admin's bulk action calls queryset.delete(), which never reaches Task.delete()."""

    def setUp(self) -> None:
        self.staff = User.objects.create_superuser(username="root", email="root@example.com", password="pw12345678")
        self.owner = User.objects.create_user(username="victim", email="v@example.com", password=None)
        self.client.force_login(self.staff)

    def test_delete_selected_archives_a_finished_task_and_reclaims_its_files(self) -> None:
        task = Task.objects.create(user=self.owner, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            prefix = Path(tmpdir, task.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".pdf").write_text("plot")

            response = self.client.post(
                reverse("admin:forcephot_task_changelist"),
                {"action": "delete_selected", "_selected_action": [task.id], "post": "yes"},
            )

            assert response.status_code == 302, response.status_code
            task.refresh_from_db()
            assert task.is_archived, "a finished task was hard-deleted where every other path archives it"
            assert not prefix.with_suffix(".pdf").exists(), "the result file outlived the row"

    def test_tasks_cannot_be_added_in_the_admin(self) -> None:
        # a row added there has no queue position, and NULL sorts ahead of every task waiting
        response = self.client.get(reverse("admin:forcephot_task_add"))

        assert response.status_code == 403, response.status_code


class DeleteOfMissingRowTests(TestCase):
    """The maintenance can delete the row of a finished task after a request read the task."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="late", email="late@example.com", is_staff=True, is_superuser=True
        )
        self.client.force_login(self.user)
        self.real = Task.delete

    def make_task(self) -> Task:
        return Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

    def row_goes_first(self, gone: Task) -> t.Any:
        def delete(task: Task, *args: t.Any, **kwargs: t.Any) -> t.Any:
            if task.pk == gone.pk:
                Task.objects.filter(pk=gone.pk).delete()
            return self.real(task, *args, **kwargs)

        return mock.patch.object(Task, "delete", autospec=True, side_effect=delete)

    def test_the_api_answers_that_the_task_is_gone(self) -> None:
        task = self.make_task()
        with self.row_goes_first(task):
            response = self.client.delete(
                reverse("task-detail", args=[task.id]), headers={"accept": "application/json"}
            )

        assert response.status_code == 204, response.status_code
        assert not Task.objects.filter(pk=task.pk).exists()

    def test_the_admin_action_deletes_the_other_tasks(self) -> None:
        tasks = [self.make_task() for _ in range(3)]
        with self.row_goes_first(tasks[1]):
            response = self.client.post(
                reverse("admin:forcephot_task_changelist"),
                {"action": "delete_selected", "_selected_action": [task.id for task in tasks], "post": "yes"},
            )

        assert response.status_code == 302, response.status_code
        assert not Task.live().exists()


class AdminUserEmailTests(TestCase):
    """The admin form of a user refuses the address of a different account; the index would raise."""

    def setUp(self) -> None:
        self.client.force_login(User.objects.create_superuser(username="root", email="root@example.com"))
        self.user = User.objects.create_user(username="first", email="first@example.com")
        User.objects.create_user(username="second", email="second@example.com")

    def save(self, email: str) -> t.Any:
        joined = self.user.date_joined
        response = self.client.post(
            reverse("admin:auth_user_change", args=[self.user.pk]),
            {
                "username": "first",
                "email": email,
                "is_active": "on",
                "date_joined_0": f"{joined:%Y-%m-%d}",
                "date_joined_1": f"{joined:%H:%M:%S}",
            },
        )
        self.user.refresh_from_db()
        return response

    def test_the_address_of_a_different_account_is_refused(self) -> None:
        for email in ("second@example.com", "Second@Example.com"):
            response = self.save(email)

            assert response.status_code == 200, response.status_code
            assert "already exists" in response.content.decode()
            assert self.user.email == "first@example.com"

    def test_a_free_address_and_no_address_are_accepted(self) -> None:
        for email in ("first@example.com", "FIRST@example.com", "new@example.com", ""):
            response = self.save(email)

            assert response.status_code == 302, response.content
            assert self.user.email == email


class AdminAddUsersToGroupTests(TestCase):
    """The changelist of the users has an action that adds the selected users to one group."""

    def setUp(self) -> None:
        self.staff = User.objects.create_superuser(username="root", email="root@example.com", password="pw12345678")
        self.group = Group.objects.create(name="observers")
        self.users = [
            User.objects.create_user(username=f"user{i}", email=f"u{i}@example.com", password=None) for i in range(3)
        ]
        self.client.force_login(self.staff)

    def members(self) -> models.QuerySet[User]:
        return User.objects.filter(groups=self.group)

    def run_action(self, users: list[User], group: str) -> t.Any:
        return self.client.post(
            reverse("admin:auth_user_changelist"),
            {"action": "add_to_group", "_selected_action": [user.pk for user in users], "group": group},
            follow=True,
        )

    def test_the_selected_users_become_members_and_the_others_do_not(self) -> None:
        response = self.run_action(self.users[:2], str(self.group.pk))

        assert response.status_code == 200, response.status_code
        assert set(self.members()) == set(self.users[:2])
        assert "contains all selected users. New members: 2." in response.content.decode()

    def test_a_user_who_is_a_member_already_stays_a_member_once(self) -> None:
        self.users[0].groups.add(self.group)

        self.run_action(self.users, str(self.group.pk))

        assert self.members().count() == 3
        assert self.users[0].groups.count() == 1

    def test_the_admin_log_names_each_new_member_and_no_other_user(self) -> None:
        self.users[0].groups.add(self.group)

        self.run_action(self.users, str(self.group.pk))

        entries = LogEntry.objects.filter(change_message="Added to the group 'observers'.")
        assert {entry.object_id for entry in entries} == {str(user.pk) for user in self.users[1:]}
        assert {entry.user_id for entry in entries} == {self.staff.pk}
        assert {entry.action_flag for entry in entries} == {CHANGE}

    def test_a_staff_member_who_can_change_users_gets_the_action(self) -> None:
        # a superuser has each permission, so only this test shows which permission gives the action
        editor = User.objects.create_user(username="editor", email="editor@example.com", password=None, is_staff=True)
        editor.user_permissions.add(Permission.objects.get(codename="change_user"))
        self.client.force_login(editor)

        self.run_action(self.users[:1], str(self.group.pk))

        assert set(self.members()) == set(self.users[:1])

    def test_no_group_changes_no_user_and_says_so(self) -> None:
        response = self.run_action(self.users, "")

        assert "The action changed no user" in response.content.decode()
        assert not self.members().exists()

    def test_an_unknown_group_changes_no_user(self) -> None:
        # the changelist offers only the groups in the database, so only a forged request sends
        # these values. Django refuses the action form and does not call the action.
        for group in ("999999", "not a number"):
            self.run_action(self.users, group)

            assert not self.members().exists(), group

    def test_a_staff_member_who_can_only_view_users_does_not_get_the_action(self) -> None:
        viewer = User.objects.create_user(username="viewer", email="viewer@example.com", password=None, is_staff=True)
        viewer.user_permissions.add(Permission.objects.get(codename="view_user"))
        self.client.force_login(viewer)

        page = self.client.get(reverse("admin:auth_user_changelist"))
        assert page.status_code == 200, page.status_code
        assert "add_to_group" not in page.content.decode()

        self.run_action(self.users, str(self.group.pk))
        assert not self.members().exists(), "a view-only staff member changed the members of a group"

    def test_the_changelist_shows_the_action_and_the_group_field(self) -> None:
        page = self.client.get(reverse("admin:auth_user_changelist")).content.decode()

        assert 'value="add_to_group"' in page
        # the stock filter of the users also shows each group name, so the name must be an option
        # of the field itself
        assert re.search(r'<select name="group".*?<option value="\d+">observers</option>.*?</select>', page, re.DOTALL)

    def test_the_stock_user_pages_are_still_there(self) -> None:
        # the admin class replaces the registration of django.contrib.auth, which supplies the
        # password forms of the add page and of the change page
        for url in (reverse("admin:auth_user_add"), reverse("admin:auth_user_change", args=[self.users[0].pk])):
            assert self.client.get(url).status_code == 200, url


class UnverifiedAccountSweepTests(TestCase):
    """An address registered and never confirmed was held for good.

    The verification link expired, but the row did not, so the real owner could neither register
    the address, log in, nor reset a password -- reset skips inactive accounts.
    """

    def make(self, username: str, *, days: int, active: bool = False, marker: bool = True) -> User:
        user = User.objects.create_user(username=username, email=f"{username}@example.com", password=None)
        user.is_active = active
        user.save()
        if marker:
            PendingEmailVerification.objects.create(user=user, created=timezone.now() - dt.timedelta(days=days))
        return user

    def test_a_resent_link_dates_the_marker_afresh(self) -> None:
        # the sweep reads the marker's date; a link resent after the cutoff was deleted with its
        # account by the next hourly pass, so following the mail just sent always failed
        user = self.make("latecomer", days=8)
        user.email = "late@example.com"
        user.save()

        self.client.post(reverse("resend_verification"), {"email": "late@example.com"})
        taskrunner_main.remove_unverified_accounts(days_ago=7, logfunc=lambda _msg: None)

        assert User.objects.filter(username="latecomer").exists(), "the account went with a fresh link in the mail"

    def test_a_marker_dated_afresh_after_the_ids_were_read_keeps_its_account(self) -> None:
        # a resend can land between the read of the stale ids and the delete; the delete checks
        # the cutoff again, so the account with the fresh link stays
        user = self.make("latecomer", days=8)
        original_list = list

        def refresh_between(iterable: t.Iterable[int]) -> list[int]:
            ids = original_list(iterable)
            PendingEmailVerification.objects.filter(user=user).update(created=timezone.now())
            return ids

        # the sweep reads the ids with the builtin list; the module attribute shadows it
        with mock.patch.object(taskrunner_main, "list", refresh_between, create=True):
            removed = taskrunner_main.remove_unverified_accounts(days_ago=7, logfunc=lambda _msg: None)

        assert removed == 0, removed
        assert User.objects.filter(username="latecomer").exists(), "the account went with a fresh link in the mail"

    def test_no_link_is_sent_for_an_account_the_sweep_took_first(self) -> None:
        # the resend dates the marker before it sends, and sends only when that write found a row
        user = self.make("gone", days=8)
        user.email = "gone@example.com"
        user.save()

        lookup = views.unverified_account_for

        def taken_by_the_sweep(email: str) -> User | None:
            found = lookup(email)
            User.objects.filter(pk=user.pk).delete()
            return found

        with (
            mock.patch.object(views, "unverified_account_for", taken_by_the_sweep),
            mock.patch.object(views, "send_verification_email") as send,
        ):
            self.client.post(reverse("resend_verification"), {"email": "gone@example.com"})

        assert not send.called, "a link was sent for an account that no longer exists"

    def test_only_the_stale_unconfirmed_accounts_go(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        stale = self.make("stale", days=8)
        recent = self.make("recent", days=1)
        # confirmed since, so the marker is gone (verify_email deletes it); an old inactive
        # account without one was switched off by an administrator and is not the sweep's to take
        disabled = self.make("disabled", days=30, marker=False)
        confirmed = self.make("confirmed", days=30, active=True)

        removed = taskrunner_main.remove_unverified_accounts(days_ago=7, logfunc=lambda _msg: None)

        assert removed == 1
        assert not User.objects.filter(pk=stale.pk).exists(), "the stale registration was kept"
        for user in (recent, disabled, confirmed):
            assert User.objects.filter(pk=user.pk).exists(), f"{user.username} was removed"

    def test_the_address_can_then_be_registered_again(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        self.make("squatter", days=8)
        taskrunner_main.remove_unverified_accounts(days_ago=7, logfunc=lambda _msg: None)

        response = self.client.post(
            reverse("register"),
            {
                "username": "owner",
                "email": "squatter@example.com",
                "password1": "a-long-pw-123",
                "password2": "a-long-pw-123",
            },
        )

        assert "already exists" not in response.content.decode()
        assert User.objects.filter(username="owner").exists()


class TaskRunnerPidFileTests(TestCase):
    def test_a_truncated_pid_file_does_not_stop_a_start(self) -> None:
        # int("") raised out of start(), and a restart had already stopped the runner by then
        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "taskrunner.pid")
            pidfile.write_text("", encoding="utf-8")

            with (
                mock.patch.object(atlastaskrunner, "TASKRUNNER_PIDFILE", pidfile),
                mock.patch.object(atlastaskrunner, "taskrunner_session_exists", return_value=False),
                mock.patch.object(atlastaskrunner, "run_command") as run,
            ):
                atlastaskrunner.start()

            assert run.called, "the runner was not started"
            assert not pidfile.exists(), "the unreadable pid file was left to block the next start"

    def test_a_readable_pid_is_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "taskrunner.pid")
            pidfile.write_text("4242\n", encoding="utf-8")
            assert atlastaskrunner.read_pidfile(pidfile) == 4242

    def start_with_pid_of(self, process: t.Any, results: list[t.Any] | None = None) -> tuple[Path, mock.Mock, bool]:
        """Run start() with a pid file that holds the pid of `process`.

        Return the pid file, the mock of run_command, and whether the pid file was there after the start.
        `results` gets the last two also if start() ends the program.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "taskrunner.pid")
            pidfile.write_text(f"{process.pid}\n", encoding="utf-8")
            with (
                mock.patch.object(atlastaskrunner, "TASKRUNNER_PIDFILE", pidfile),
                mock.patch.object(atlastaskrunner, "taskrunner_session_exists", return_value=False),
                mock.patch.object(atlastaskrunner, "run_command") as run,
                mock.patch("builtins.print"),
            ):
                try:
                    atlastaskrunner.start()
                finally:
                    if results is not None:
                        results += [run, pidfile.exists()]
            return pidfile, run, pidfile.exists()

    def test_a_pid_file_of_a_different_process_does_not_stop_a_start(self) -> None:
        # The pid file outlives an unclean exit, and a different process can have the pid later.
        # The supervisor then finds the pid file and exits, and no task runner starts.
        _pidfile, run, kept = self.start_with_pid_of(psutil.Process())

        assert run.called, "the task runner was not started"
        assert not kept, "the pid file of a different process was kept"

    def test_a_pid_file_of_the_supervisor_stays(self) -> None:
        supervisor = mock.Mock(pid=4242)
        supervisor.cmdline.return_value = [
            "/bin/bash",
            str(atlastaskrunner.ATLASSERVERPATH / "atlasserver" / "taskrunner" / "supervise_atlastaskrunner.sh"),
        ]
        # the new supervisor finds this pid file and ends at once, so a start reports nothing true
        with mock.patch.object(atlastaskrunner.psutil, "Process", return_value=supervisor):
            results: list[t.Any] = []
            try:
                self.start_with_pid_of(supervisor, results)
            except SystemExit as ex:
                exitcode = ex.code
            else:
                exitcode = 0

        assert exitcode == 1, exitcode
        run, kept = results
        assert not run.called, "a second supervisor started"
        assert kept, "the pid file of a running supervisor was removed"

    def test_a_pid_file_of_a_process_that_ended_or_cannot_be_read_is_removed(self) -> None:
        for error in (psutil.NoSuchProcess(4242), psutil.AccessDenied(4242)):
            with self.subTest(error=type(error).__name__):
                with mock.patch.object(atlastaskrunner.psutil, "Process", side_effect=error):
                    _pidfile, run, kept = self.start_with_pid_of(mock.Mock(pid=4242))

                assert run.called
                assert not kept, "the pid file was kept"


class TaskRunnerStopTests(SimpleTestCase):
    """`atlastaskrunner stop` with the real supervisor script, and a stand-in for main.py and tmux.

    Two task runners that use one queue start the same tasks. Thus a restart waits for the end of
    the old task runner.
    """

    # A task runner with one slot process. Each of them writes a file when it gets SIGINT.
    RUNNER = """
import signal, subprocess, sys, time
from pathlib import Path

here = Path(__file__).parent
role = "slot" if len(sys.argv) > 1 else "runner"
stopping = []
signal.signal(signal.SIGINT, lambda *_args: stopping.append(1) if {stops} else None)
if role == "runner":
    slot = subprocess.Popen([sys.executable, __file__, "slot"])
Path(here, role + ".started").touch()
while not stopping:
    time.sleep(0.05)
Path(here, role + ".stopped").touch()
if role == "runner":
    slot.wait()
"""

    def start_supervisor(self, folder: Path, *, stops: bool) -> subprocess.Popen[bytes]:
        """Start the supervisor with its files in the folder, and wait for its task runner."""
        pidfile = Path(folder, "taskrunner.pid")
        script = Path(atlastaskrunner.__file__).parent / "taskrunner" / atlastaskrunner.SUPERVISOR_SCRIPT
        text = script.read_text(encoding="utf-8")
        assert "pidfile=/tmp/atlasforced/taskrunner.pid" in text
        copy = Path(folder, script.name)
        copy.write_text(text.replace("/tmp/atlasforced/taskrunner.pid", str(pidfile)), encoding="utf-8")
        Path(folder, "main.py").write_text(self.RUNNER.replace("{stops}", str(stops)), encoding="utf-8")
        Path(folder, "logs").mkdir()
        bindir = Path(folder, "bin")
        bindir.mkdir()
        Path(bindir, "tmux").write_text("#!/bin/sh\necho atlastaskrunner\n", encoding="utf-8")
        Path(bindir, "tmux").chmod(0o755)
        Path(bindir, "python3").symlink_to(sys.executable)

        supervisor = subprocess.Popen(
            ["bash", str(copy)],
            env={**os.environ, "PATH": f"{bindir}:{os.environ['PATH']}", "TMUX_PANE": "%0"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        self.addCleanup(supervisor.wait)
        self.addCleanup(supervisor.kill)
        deadline = time.monotonic() + 20
        while not (Path(folder, "runner.started").exists() and Path(folder, "slot.started").exists()):
            assert time.monotonic() < deadline, "the stand-in for the task runner did not start"
            time.sleep(0.05)
        for process in atlastaskrunner.runner_processes(psutil.Process(supervisor.pid)):
            self.addCleanup(self.kill, process)
        return supervisor

    @staticmethod
    def kill(process: psutil.Process) -> None:
        with contextlib.suppress(psutil.Error):
            process.kill()

    def stop(self, folder: Path, **limits: float) -> bool:
        with contextlib.ExitStack() as stack:
            for name, value in {
                "TASKRUNNER_PIDFILE": Path(folder, "taskrunner.pid"),
                "STOP_POLL_SECONDS": 0.05,
                **limits,
            }.items():
                stack.enter_context(mock.patch.object(atlastaskrunner, name, value))
            stack.enter_context(mock.patch.object(atlastaskrunner, "taskrunner_session_exists", return_value=False))
            stack.enter_context(mock.patch("builtins.print"))
            return atlastaskrunner.stop()

    def test_a_stop_waits_for_the_task_runner_and_its_slots(self) -> None:
        # there is no tmux session here, so no key of tmux can stop the task runner
        with tempfile.TemporaryDirectory() as tmpdir:
            supervisor = self.start_supervisor(Path(tmpdir), stops=True)

            assert self.stop(Path(tmpdir), STOP_WAIT_SECONDS=20.0)

            assert supervisor.wait(5) is not None
            assert Path(tmpdir, "runner.stopped").exists()
            assert Path(tmpdir, "slot.stopped").exists()
            assert not Path(tmpdir, "taskrunner.pid").exists()

    def test_a_stop_ends_a_task_runner_that_crashes_at_each_start(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            supervisor = self.start_supervisor(Path(tmpdir), stops=True)
            starts = Path(tmpdir, "starts")
            Path(tmpdir, "main.py").write_text(
                f"open({str(starts)!r}, 'a').write('x')\nraise SystemExit(1)\n", encoding="utf-8"
            )
            for process in atlastaskrunner.runner_processes(psutil.Process(supervisor.pid)):
                self.kill(process)
            deadline = time.monotonic() + 20
            while not starts.exists():
                assert time.monotonic() < deadline, "the supervisor did not start the task runner again"
                time.sleep(0.05)

            begin = time.monotonic()
            assert self.stop(Path(tmpdir), STOP_WAIT_SECONDS=20.0)

            # the supervisor waits two seconds between two starts
            assert time.monotonic() - begin < 10
            assert supervisor.wait(5) is not None
            assert not Path(tmpdir, "taskrunner.pid").exists()

    def test_a_task_runner_that_does_not_stop_prevents_the_restart(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            self.start_supervisor(Path(tmpdir), stops=False)

            assert not self.stop(Path(tmpdir), STOP_WAIT_SECONDS=0.2, CLOSE_WAIT_SECONDS=0.2)
            assert Path(tmpdir, "taskrunner.pid").exists(), "a second supervisor can start"

        with (
            mock.patch.object(atlastaskrunner, "stop", return_value=False),
            mock.patch.object(atlastaskrunner, "start") as start,
            mock.patch.object(sys, "argv", ["atlastaskrunner", "restart"]),
            mock.patch("builtins.print"),
        ):
            try:
                atlastaskrunner.main()
            except SystemExit as ex:
                exitcode = ex.code
            else:
                exitcode = 0
        assert exitcode == 1, exitcode
        start.assert_not_called()

    def test_the_supervisor_keeps_the_pid_file_of_a_new_supervisor(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            supervisor = self.start_supervisor(Path(tmpdir), stops=True)
            pidfile = Path(tmpdir, "taskrunner.pid")
            running = psutil.Process(supervisor.pid)
            pidfile.write_text("4242\n", encoding="utf-8")

            with mock.patch.object(atlastaskrunner, "STOP_WAIT_SECONDS", 20.0):
                assert atlastaskrunner.interrupt_runner(running)

            assert pidfile.read_text(encoding="utf-8") == "4242\n"

    def test_the_supervisor_is_found_in_the_session_with_no_pid_file(self) -> None:
        # the system can remove the old files in /tmp while the task runner runs
        with tempfile.TemporaryDirectory() as tmpdir:
            supervisor = self.start_supervisor(Path(tmpdir), stops=True)
            with (
                mock.patch.object(atlastaskrunner, "TASKRUNNER_PIDFILE", Path(tmpdir, "absent.pid")),
                mock.patch.object(atlastaskrunner, "taskrunner_session_exists", return_value=True),
                mock.patch.object(
                    atlastaskrunner.subprocess, "run", return_value=mock.Mock(stdout=f"{supervisor.pid}\n")
                ),
            ):
                found = atlastaskrunner.running_supervisor()

        assert found is not None
        assert found.pid == supervisor.pid


class TaskCreateLimitTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="submitter", email="s2@example.com", password=None)

    def test_radeclist_cannot_overshoot_the_task_limit(self) -> None:
        from atlasserver.forcephot.views import MAX_USER_TASKS

        Task.objects.bulk_create(
            [
                Task(user=self.user, ra=1.0, dec=2.0, timestamp=timezone.now() - dt.timedelta(seconds=1))
                for _ in range(MAX_USER_TASKS - 1)
            ]
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"radeclist": "".join(f"{10.0 + i:.4f} 20.0\n" for i in range(10))}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.status_code
        assert Task.objects.filter(user_id=self.user.pk).count() == MAX_USER_TASKS - 1

    def test_started_unfinished_tasks_count_towards_the_limit(self) -> None:
        """A task in a slot and a task that waits for a new attempt both have a start time.

        During an outage of the remote host each attempt fails quickly. A count of only the tasks
        with no start then falls to near zero, and the limit stops nothing.
        """
        from atlasserver.forcephot.views import MAX_USER_TASKS

        started = timezone.now() - dt.timedelta(minutes=5)
        Task.objects.bulk_create(
            [
                Task(user=self.user, ra=1.0, dec=2.0, starttimestamp=started, retry_after=timezone.now())
                for _ in range(MAX_USER_TASKS)
            ]
        )
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 10.0, "dec": 20.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.status_code
        assert Task.objects.filter(user_id=self.user.pk).count() == MAX_USER_TASKS

    def test_the_limit_is_counted_again_before_the_insert(self) -> None:
        """Parallel submissions each pass the first count, and together they go past the limit.

        The tasks that the mock adds are the tasks of a parallel submission that commits after the
        first count of this submission.
        """
        self.client.force_login(self.user)

        def parallel_submission(_request: t.Any) -> dict[str, str | None]:
            Task.objects.bulk_create([Task(user=self.user, ra=1.0, dec=2.0) for _ in range(2)])
            return {}

        with (
            mock.patch.object(views, "MAX_USER_TASKS", 2),
            mock.patch.object(views, "client_location_fields", side_effect=parallel_submission),
        ):
            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"ra": 10.0, "dec": 20.0}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 400, response.status_code
        assert "too many unfinished tasks" in json.dumps(response.json()), response.json()
        assert Task.objects.filter(user_id=self.user.pk).count() == 2

    def test_the_second_count_is_under_a_lock_on_the_user_row(self) -> None:
        # without the lock, two parallel submissions each count before the insert of the other
        self.client.force_login(self.user)
        locked: list[type[models.Model]] = []
        real_select_for_update = models.QuerySet.select_for_update

        def record(queryset: models.QuerySet, *args: t.Any, **kwargs: t.Any) -> models.QuerySet:
            locked.append(queryset.model)
            return real_select_for_update(queryset, *args, **kwargs)

        with (
            mock.patch.object(models.QuerySet, "select_for_update", record),
            CaptureQueriesContext(connection) as queries,
        ):
            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"ra": 10.0, "dec": 20.0}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 201, response.status_code
        assert User in locked, locked
        if connection.features.has_select_for_update:
            assert any("FOR UPDATE" in q["sql"] and "auth_user" in q["sql"] for q in queries), [
                q["sql"] for q in queries
            ]


class TaskCreateAtomicityTests(TestCase):
    """The inserts and the queue positions are one transaction.

    Each insert was committed on its own with queuepos_relative NULL, and the runner dispatches in
    order_by("queuepos_relative"), where NULL sorts first -- so a task submitted a moment ago ran
    ahead of everything already waiting, for the length of the window until bulk_update.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="atomic", email="at@example.com", password=None)

    def test_a_failure_to_number_the_tasks_leaves_no_task_behind(self) -> None:
        self.client.force_login(self.user)

        with mock.patch.object(Task.objects, "bulk_update", side_effect=RuntimeError("numbering failed")):
            try:
                self.client.post(
                    reverse("task-list"),
                    data=json.dumps({"radeclist": "10.0 20.0\n11.0 21.0\n"}),
                    content_type="application/json",
                    HTTP_ACCEPT="application/json",
                )
            except RuntimeError:
                pass
            else:
                msg = "the failure did not reach the caller"
                raise AssertionError(msg)

        assert not Task.objects.filter(user=self.user).exists(), "an unnumbered task was committed"

    def test_the_response_carries_the_positions_without_a_reload_per_task(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"radeclist": "10.0 20.0\n11.0 21.0\n"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 201, response.content
        positions = [task["queuepos"] for task in response.json()]
        assert positions == sorted(positions), positions
        assert None not in positions, positions


class TaskCreateResponseTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="creator", email="c@example.com", password=None)

    def post_tasks(self, payload):
        self.client.force_login(self.user)
        response = self.client.post(
            reverse("task-list"),
            data=json.dumps(payload),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )
        assert response.status_code == 201, response.content
        return response.json()

    def test_created_tasks_report_their_queue_position(self) -> None:
        # serializer.data used to be materialised (and cached) before the queue position and
        # userqueuedtasks_on_submit updates were applied, so both were always null in the response
        results = self.post_tasks({"radeclist": "150.0 20.0\n151.0 21.0\n152.0 22.0\n"})

        assert len(results) == 3
        assert [row["userqueuedtasks_on_submit"] for row in results] == [0, 1, 2]
        assert [row["queuepos"] for row in results] == [0, 1, 2]

        for row in results:
            task = Task.objects.get(id=row["id"])
            assert task.userqueuedtasks_on_submit == row["userqueuedtasks_on_submit"]
            assert task.queuepos == row["queuepos"]

    def test_a_browser_form_post_renders_a_working_queue_page(self) -> None:
        # a plain (non-JS) form POST receives the queue page via the 201 response, a render path
        # that supplies none of the view context. The URL globals are built inside the template
        # from {% url %} for exactly this reason: when they came from view context, this page
        # polled fetch('') against itself and setFilter threw on new URL('').
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("task-list"),
            data={"ra": "1.0", "dec": "2.0"},
            HTTP_ACCEPT="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        )

        assert response.status_code == 201, response.status_code
        content = response.content.decode()
        assert "const api_url_base = 'http://testserver/queue/'" in content, content[:500]
        assert "const queuepositions_url = 'http://testserver/queuepositions.json'" in content
        # The address of the runner status endpoint reaches the page as a meta tag from
        # base.html, which each page holds. Thus this render path also gets it with no view
        # context.
        assert '<meta name="atlas-runnerstatus-url" content="/taskrunnerstatus.json" />' in content

    def test_single_task_creation(self) -> None:
        # RA 0 / Dec 0 doubles as the end-to-end check that zero coordinates survive the API
        result = self.post_tasks({"ra": 0.0, "dec": 0.0})
        assert result["userqueuedtasks_on_submit"] == 0
        assert result["queuepos"] == 0

        task = Task.objects.get(id=result["id"])
        assert task.ra == 0.0
        assert task.dec == 0.0


class ResultPlotDataTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="plotter", email="pl@example.com", password=None)
        # deliberately not logged in: the plot data, like every other result view, is public

        # the taskderived cache is file-based and outlives the test database, so an entry from a
        # previous run (whose task received the same id) would poison the ragged-file assertion
        caches["taskderived"].clear()

    def datarow(self, index: int) -> str:
        return (
            f"{59000.0 + index:.5f} 18.0 0.05 {100 + index} 10 o 0 1.0 10.0 20.0 "
            f"100 100 2 2 0 -0.5 19.0 18.0 01a{index:05d}o0235o"
        )

    def test_ragged_file_returns_empty_data_and_is_not_cached(self) -> None:
        # a diagnostic line mixed into the output must not 500 the endpoint, and the empty
        # response must not be cached forever: once the file is fixed, the plot must appear
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.write_text(
                RESULTFILE_HEADER + "\nWARNING: bad line\n" + self.datarow(0) + "\n", encoding="utf-8"
            )

            response = self.client.get(reverse("resultplotdatajs", args=[task.id]))
            assert response.status_code == 200
            assert response.content == b""
            assert "ETag" not in response, "a browser can keep the empty plot"

            # the view appends the minified plotting script from STATIC_ROOT, because the test
            # runner turns DEBUG off
            Path(tmpdir, "js").mkdir()
            Path(tmpdir, "js", "lightcurveplotly.min.js").write_text("// plot script\n", encoding="utf-8")
            resultfile.write_text(
                RESULTFILE_HEADER + "\n" + self.datarow(0) + "\n" + self.datarow(1) + "\n", encoding="utf-8"
            )

            response = self.client.get(reverse("resultplotdatajs", args=[task.id]))
            assert response.status_code == 200
            # the rendered values, not merely that some were emitted: how the result file is
            # parsed decides whether these reach the plotting script as `100` or `100.0`, and the
            # column dtypes are the only thing that says which
            content = response.content.decode()
            # mjd, flux, flux error, magnitude, magnitude error: the magnitude columns are
            # taken from the result file rather than computed from the flux
            assert "jslcdata.push([[59000.0,100.0,10.0,18.0,0.05], [59001.0,101.0,10.0,18.0,0.05]]);" in content, (
                content[:400]
            )
            assert '"ymin": 100.0, "ymax": 101.0,' in content, content[:400]

    def test_each_filter_of_the_pdf_plot_is_in_the_interactive_plot(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            Path(tmpdir, "js").mkdir()
            Path(tmpdir, "js", "lightcurveplotly.min.js").write_text("// plot script\n", encoding="utf-8")
            rows = [self.datarow(index).replace(" o ", f" {band} ") for index, band in enumerate("cowI")]
            resultfile.write_text("\n".join([RESULTFILE_HEADER, *rows]) + "\n", encoding="utf-8")

            content = self.client.get(reverse("resultplotdatajs", args=[task.id])).content.decode()

        for index, band in enumerate("cowI"):
            assert f'"label": "{band}"' in content, band
            assert f"[{59000.0 + index}," in content, band

    def test_a_point_fainter_than_the_image_depth_is_sent_as_an_upper_limit(self) -> None:
        """A limit carries the 5 sigma depth and no magnitude error, and keeps its measured flux.

        The plotting script draws an arrow for a point whose error is null. The flux stays as it was
        measured, because a flux means something at any depth; only the magnitude stops meaning
        anything, so only the magnitude becomes a limit.
        """
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            Path(tmpdir, "js").mkdir(exist_ok=True)
            Path(tmpdir, "js", "lightcurveplotly.min.js").write_text("// plot script\n", encoding="utf-8")

            # mag5sig is 19.0 in every row. m=18.0 is brighter than that, so it is a measurement;
            # m=20.0 is fainter, and a negative flux is no measurement at any depth.
            detected = "59000.00000 18.0 0.05 100 10 o 0 1.0 10.0 20.0 100 100 2 2 0 -0.5 19.0 18.0 01a00000o0235o"
            toofaint = "59001.00000 20.0 0.90 20 10 o 0 1.0 10.0 20.0 100 100 2 2 0 -0.5 19.0 18.0 01a00001o0235o"
            negative = "59002.00000 -21.0 1.50 -8 10 o 0 1.0 10.0 20.0 100 100 2 2 0 -0.5 19.0 18.0 01a00002o0235o"
            resultfile.write_text(
                RESULTFILE_HEADER + "\n" + detected + "\n" + toofaint + "\n" + negative + "\n", encoding="utf-8"
            )

            response = self.client.get(reverse("resultplotdatajs", args=[task.id]))
            assert response.status_code == 200
            content = response.content.decode()

            assert (
                "jslcdata.push([[59000.0,100.0,10.0,18.0,0.05], "
                "[59001.0,20.0,10.0,19.0,null], "
                "[59002.0,-8.0,10.0,19.0,null]]);" in content
            ), content[:600]

    @override_settings(DEBUG=False)
    def test_a_redeployed_plot_script_invalidates_the_cached_response(self) -> None:
        """The ETag has to change when the appended script does.

        It was the UTC date alone, which is the same before and after a deploy, so a browser that
        had loaded a plot earlier the same day was told 304 and kept running the old script. Across
        the jQuery removal that meant blank plots and "Can't find variable: $" until midnight.
        """
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "js").mkdir()
            script = Path(tmpdir, "js", "lightcurveplotly.min.js")
            script.write_text("// the deployed plot script\n", encoding="utf-8")
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.write_text(
                RESULTFILE_HEADER + "\n" + self.datarow(0) + "\n" + self.datarow(1) + "\n", encoding="utf-8"
            )

            with override_settings(STATIC_ROOT=tmpdir, SITE_ORIGIN="", STATIC_VERSION="before-deploy"):
                first = self.client.get(reverse("resultplotdatajs", args=[task.id]))
                assert first.status_code == 200
                # the browser holding that tag is told there is nothing new
                unchanged = self.client.get(
                    reverse("resultplotdatajs", args=[task.id]), HTTP_IF_NONE_MATCH=first["ETag"]
                )
                assert unchanged.status_code == 304

            # a deploy rebuilds the bundle, which moves STATIC_VERSION
            with override_settings(STATIC_ROOT=tmpdir, SITE_ORIGIN="", STATIC_VERSION="after-deploy"):
                revalidated = self.client.get(
                    reverse("resultplotdatajs", args=[task.id]), HTTP_IF_NONE_MATCH=first["ETag"]
                )

            assert revalidated.status_code == 200, "the stale script would still be served"
            assert revalidated["ETag"] != first["ETag"]

    @override_settings(DEBUG=False)
    def test_the_etag_is_a_quoted_entity_tag(self) -> None:
        # a bare token is not a valid entity-tag, and intermediaries may reject or rewrite it
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        with tempfile.TemporaryDirectory() as tmpdir:
            Path(tmpdir, "js").mkdir()
            Path(tmpdir, "js", "lightcurveplotly.min.js").write_text("// the deployed plot script\n", encoding="utf-8")
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.write_text(RESULTFILE_HEADER + "\n" + self.datarow(0) + "\n", encoding="utf-8")
            with override_settings(STATIC_ROOT=tmpdir, SITE_ORIGIN=""):
                etag = self.client.get(reverse("resultplotdatajs", args=[task.id]))["ETag"]

        assert etag.startswith('"'), etag
        assert etag.endswith('"'), etag
        # and nothing an entity-tag may not hold: the task timestamp it is built from stringifies
        # as "2026-08-11 12:34:56+00:00", with a space in the middle
        assert all(c == "\x21" or "\x23" <= c <= "\x7e" for c in etag[1:-1]), etag

    def test_debug_appends_the_source_plot_script(self) -> None:
        # the source is in FRONTEND_SRC_DIR, outside STATIC_ROOT, because the web server publishes
        # all of STATIC_ROOT
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        with tempfile.TemporaryDirectory() as staticroot, tempfile.TemporaryDirectory() as srcdir:
            write_plotscript_stubs(staticroot)
            Path(srcdir, "lightcurveplotly.js").write_text("// the source\n", encoding="utf-8")
            resultfile = Path(staticroot, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.write_text(RESULTFILE_HEADER + "\n" + self.datarow(0) + "\n", encoding="utf-8")

            with override_settings(DEBUG=True, STATIC_ROOT=staticroot, FRONTEND_SRC_DIR=srcdir, SITE_ORIGIN=""):
                content = self.client.get(reverse("resultplotdatajs", args=[task.id])).content.decode()

        assert content.endswith("// the source\n"), content[-200:]
        assert "/* stub */" not in content


class RemoteStopTests(TestCase):
    """A kill of the local ssh client does not stop the remote command, because the session has no tty.

    A test on sc01 showed this: after a SIGTERM to the client, the remote shell had parent 1, and
    its pipeline ran on. Each attempt thus records the id of its remote session, and a cancel or a
    stop of the slot stops that session.
    """

    def setUp(self) -> None:
        user = User.objects.create_user(username="stopper", email="stop@example.com", password=None)
        self.task = Task.objects.create(user=user, ra=1.0, dec=2.0)
        self.sshoptions = ["-oControlPath=~/x/atlas-0"]

    def tearDown(self) -> None:
        taskrunner_main._stop_requested = False  # noqa: SLF001
        taskrunner_main._defer_stop = False  # noqa: SLF001

    def run_attempt(
        self,
        *,
        cancelled: bool = False,
        stopping: bool = False,
        timed_out: bool = False,
        returncode: int = 0,
        stderr: str = "",
        maxtime: float = 3600.0,
        error: str | None = None,
    ) -> tuple[list[str], mock.Mock]:
        """Run runtask with a remote command that does not end, and return the ssh command and the stop mock."""
        proc = mock.MagicMock()
        if cancelled or stopping or timed_out:
            proc.communicate.side_effect = subprocess.TimeoutExpired(cmd="ssh", timeout=1)
        else:
            proc.communicate.return_value = ("", stderr)
            proc.returncode = returncode

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master"),
            mock.patch.object(taskrunner_main, "run_rsync", return_value=0),
            mock.patch("subprocess.Popen", return_value=proc) as popen,
            mock.patch.object(taskrunner_main, "task_exists", return_value=not cancelled),
            mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=stopping),
            mock.patch.object(taskrunner_main.os, "kill") as kill,
            mock.patch.object(taskrunner_main, "stop_remote_job") as stop,
            # the local time limit is some minutes after TASK_MAXTIME_SECONDS, so this one is in the past
            mock.patch.object(taskrunner_main, "TASK_MAXTIME_SECONDS", -1000.0 if timed_out else maxtime),
        ):
            result = taskrunner_main.runtask(self.task, logfunc=lambda _msg: None, slotid=0)

        if error is None:
            assert result == (None, None), result
        else:
            assert result[0] is None, result
            assert error in str(result[1]), result
        if cancelled or stopping or timed_out:
            kill.assert_called_once_with(proc.pid, signal.SIGTERM)
        return popen.call_args.args[0], stop

    def test_the_remote_command_records_its_session_and_keeps_its_exit_status(self) -> None:
        command, _stop = self.run_attempt()

        remote = command[-1]
        match = re.match(
            r"echo \$\$ > (~/atlasserver/results/job\d+\.([0-9a-f]{32})\.pid); trap 'rm -f \1' EXIT; "
            r"if \[ -e (~/atlasserver/results/stop\.job\d+\.\2) \]; then rm -f \3; exit 143; fi; "
            r"\{ nice -n 19 timeout ",
            remote,
        )
        assert match is not None, remote
        assert remote.endswith("; status=$?; exit $status"), remote
        assert ";;" not in remote.replace(" ", ""), remote

    def run_remote_command(
        self, task: Task, script: str, **replaced: str
    ) -> tuple[subprocess.CompletedProcess[str], dict[str, str]]:
        """Run the remote command of the task in a shell, with the shell script as the program of ATLAS.

        `replaced` gives a shell script for each other program that the test replaces.

        Return the result of the shell and the files that stay in the result directory.
        """
        self.task = task
        command, _stop = self.run_attempt()
        remote = re.sub(r"/atlas/bin/\w+\.sh", "atlasprogram", command[-1])

        with tempfile.TemporaryDirectory() as home:
            resultdir = Path(home, "atlasserver", "results")
            resultdir.mkdir(parents=True)
            bindir = Path(home, "bin")
            bindir.mkdir()
            # timeout gives the code of its command, and the image script always succeeds
            programs = {"timeout": 'shift 2; "$@"', "uv": "touch ~/image-script-ran", "atlasprogram": script}
            programs |= replaced
            for name, body in programs.items():
                Path(bindir, name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
                Path(bindir, name).chmod(0o755)

            env = {**os.environ, "HOME": home, "PATH": f"{bindir}:{os.environ['PATH']}"}
            result = subprocess.run(["bash", "-c", remote], env=env, capture_output=True, text=True, check=False)
            left = {path.name: path.read_text(encoding="utf-8") for path in resultdir.iterdir() if path.is_file()}
            if Path(home, "image-script-ran").exists():
                left["image-script-ran"] = ""
        return result, left

    def test_the_remote_command_reports_a_program_that_did_not_complete(self) -> None:
        # the exit code of a pipe is the code of its last command, so the code of the program needs a file
        fp = self.task
        assert fp.user is not None
        stack = Task.objects.create(user=fp.user, mpc_name="Makemake", request_type="SSOSTACK", mjd_min=59000.0)
        for task in (fp, stack):
            for code, failed in (
                *((code, False) for code in (0, 1, 123, 193, 255)),
                *((code, True) for code in (124, 127, 137, 192)),
            ):
                with self.subTest(request_type=task.request_type, code=code):
                    result, left = self.run_remote_command(task, f"echo 59000.1 5.0; exit {code}")

                    assert (taskrunner_main.REMOTE_FAILED_MARKER in result.stderr) == failed, result.stderr
                    assert (taskrunner_main.REMOTE_TIME_LIMIT_MARKER in result.stderr) == (code in {124, 137}), (
                        result.stderr
                    )
                    assert ("image-script-ran" in left) == (not failed), left
                    # the exit status for a lost connection is a different case; see runtask
                    assert result.returncode != taskrunner_main.SSH_CONNECTION_FAILED
                    assert (f"ended with exit code {code}" in result.stderr) == (code != 0), result.stderr
                    left.pop("image-script-ran", None)
                    # the pid file and the file of the exit code go
                    assert left == {f"{taskrunner_main.jobfilename(task.id)}.txt": "59000.1 5.0\n"}, left

    def test_a_result_that_the_remote_shell_cannot_write_is_not_complete(self) -> None:
        for program in ("sort", "awk", "tee"):
            with self.subTest(program=program):
                result, _left = self.run_remote_command(
                    self.task, "echo 59000.1 5.0", **{program: "cat > /dev/null; exit 1"}
                )

                assert taskrunner_main.REMOTE_FAILED_MARKER in result.stderr, result.stderr

    def result_of_output(self, lines: list[str]) -> tuple[str | None, list[str], str]:
        """Send these output lines of the program through the remote command and then the local check.

        Return the error message of the task, the lines of the result file, and the remote stderr.
        """
        script = "\n".join(f"echo '{line}'" for line in lines)
        result, left = self.run_remote_command(self.task, script)
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir, "job00001.txt")
            path.write_text(left[f"{taskrunner_main.jobfilename(self.task.id)}.txt"], encoding="utf-8")
            problem = taskrunner_main.clean_result_file(path, lambda _msg: None)
            return problem, path.read_text(encoding="utf-8").splitlines(), result.stderr

    def test_the_remote_filter_and_the_local_check_agree(self) -> None:
        header = RESULTFILE_HEADER
        row = RESULTFILE_DATAROW.strip()
        later = row.replace("59000.0", "59001.0", 1)
        parse = "Could not parse the result file"
        for extra, problem in (
            # a damaged row must give the error, also if it starts with text
            (f"WARNING: x {later}", parse),
            (f"WARNING: no image{later}", parse),
            (later.replace("59001.0", "x", 1), parse),
            ("59001.5WARNING: no header in image", parse),
            ("59001.5 18.2", parse),
            # diagnostic text does not, also if it starts with a number, a time stamp or #
            ("5 images skipped", None),
            ("2026-12-24 10:00:00 WARNING slow disk", None),
            ("# 5 images were skipped", None),
            ("plain text", None),
        ):
            with self.subTest(extra=extra):
                found, lines, stderr = self.result_of_output([extra, header, row])

                assert found == problem, (found, lines)
                if problem is None:
                    # the image script reads the remote file, so the header is its first line
                    assert lines == [header, row], lines
                    assert extra in stderr, stderr

    def test_failure_text_with_no_header_stays_complete(self) -> None:
        # one line with a number at its start is not photometry, and the text is not "no data"
        lines = ["2026-12-24 10:00:00 ERROR: cannot read the image list", "psql: could not connect to server"]
        found, left, _stderr = self.result_of_output(lines)

        assert found == "Could not parse the result file", found
        assert sorted(left) == sorted(lines), left

    def test_a_stack_text_that_the_remote_shell_cannot_write_is_not_complete(self) -> None:
        assert self.task.user is not None
        stack = Task.objects.create(user=self.task.user, mpc_name="Makemake", request_type="SSOSTACK", mjd_min=59000.0)
        result, _left = self.run_remote_command(stack, "echo no images", tee="cat > /dev/null; exit 1")

        assert taskrunner_main.REMOTE_FAILED_MARKER in result.stderr, result.stderr

    def test_a_slow_image_script_does_not_stop_the_task(self) -> None:
        # timeout gives 124 for an image script at its limit
        result, left = self.run_remote_command(self.task, "echo 59000.1 5.0", uv="exit 124")

        assert taskrunner_main.REMOTE_FAILED_MARKER not in result.stderr, result.stderr
        assert taskrunner_main.REMOTE_TIME_LIMIT_MARKER not in result.stderr, result.stderr
        assert "The image script ended with exit code 124" in result.stderr, result.stderr
        assert left == {f"{taskrunner_main.jobfilename(self.task.id)}.txt": "59000.1 5.0\n"}, left

    def test_a_slot_that_must_stop_does_not_wait_for_the_connection_lock(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main, "ssh_control_dir", return_value=Path(tmpdir)),
            mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=True),
            mock.patch.object(taskrunner_main.subprocess, "run") as run,
        ):
            lockfile = Path(tmpdir, f"{taskrunner_main.ssh_connection_name(0, stop=False)}.lock")
            with lockfile.open("w", encoding="utf-8") as held:
                fcntl.flock(held, fcntl.LOCK_EX)
                begin = time.monotonic()
                opened = taskrunner_main.open_ssh_master(0, self.sshoptions, lambda _msg: None)

        assert opened is False
        assert time.monotonic() - begin < 5
        run.assert_not_called()

    def test_the_remote_result_file_has_no_diagnostic_line(self) -> None:
        # the remote image script reads this file, and it takes each line as a row
        header = "###MJD m dm uJy duJy"
        script = f"echo 'one line of six words here'; echo '{header}'; echo '59001.5 1 2 3 4'; echo ' 59000.5 1 2 3 4'"
        result, left = self.run_remote_command(self.task, script)

        name = f"{taskrunner_main.jobfilename(self.task.id)}.txt"
        lines = left[name].splitlines()
        assert sorted(lines) == sorted([header, " 59000.5 1 2 3 4", "59001.5 1 2 3 4"]), lines
        assert lines.index(" 59000.5 1 2 3 4") < lines.index("59001.5 1 2 3 4"), lines
        assert "one line of six words here" in result.stderr, result.stderr
        assert taskrunner_main.REMOTE_FAILED_MARKER not in result.stderr, result.stderr

        # the text is the only sign of the cause if there is no number
        _result, left = self.run_remote_command(self.task, "echo 'no access to the images'; echo 'second line'")
        assert sorted(left[name].splitlines()) == ["no access to the images", "second line"], left

    def test_a_task_at_the_time_limit_finishes_with_an_error(self) -> None:
        # a new attempt needs the same time, so the task would never finish
        stderr = f"{taskrunner_main.REMOTE_TIME_LIMIT_MARKER}\n{taskrunner_main.REMOTE_FAILED_MARKER}\n"
        fp = self.task
        imagerequest = fp.new_imagerequest(user=fp.user, from_api=False)
        imagerequest.save()

        _command, stop = self.run_attempt(
            returncode=1, stderr=stderr, maxtime=0.0, error="Request a shorter MJD range."
        )
        assert stop.call_args.kwargs == {"delete_files": True}, stop.call_args
        # the program can give this code for a time limit of its own, long before the limit of the task
        self.run_attempt(returncode=1, stderr=stderr)

        self.task = imagerequest
        inputfile = imagerequest.inputfile()
        inputfile.parent.mkdir(parents=True, exist_ok=True)
        inputfile.write_text("###MJD uJy\n59000.1 5.0\n", encoding="utf-8")
        self.addCleanup(inputfile.unlink, missing_ok=True)
        code = taskrunner_main.REMOTE_TIME_LIMIT_CODE
        self.run_attempt(returncode=code, maxtime=0.0, error="has no result.")
        assert "MJD" not in taskrunner_main.time_limit_error(imagerequest)
        self.run_attempt(returncode=code)

    def test_the_time_limit_error_names_the_limit(self) -> None:
        assert taskrunner_main.time_limit_error(self.task).startswith("The task reached the time limit of 4 hours")

    def test_a_program_that_did_not_complete_gives_a_new_attempt(self) -> None:
        # a program that a signal stopped can leave a part of the light curve
        proc = mock.MagicMock(returncode=1)
        proc.communicate.return_value = ("59000.1 5.0\n", f"{taskrunner_main.REMOTE_FAILED_MARKER}\n")
        logged: list[str] = []
        with (
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master", return_value=True),
            mock.patch("subprocess.Popen", return_value=proc),
            mock.patch.object(taskrunner_main, "download_task_files") as download,
        ):
            result = taskrunner_main.runtask(self.task, logfunc=logged.append, slotid=0)

        assert result == (None, None), result
        download.assert_not_called()
        assert any("did not complete" in line for line in logged), logged

    def test_a_database_error_after_the_remote_command_keeps_the_result(self) -> None:
        proc = mock.MagicMock(returncode=0)
        proc.communicate.return_value = ("", "")
        with (
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master", return_value=True),
            mock.patch("subprocess.Popen", return_value=proc),
            mock.patch.object(taskrunner_main, "task_exists", side_effect=OperationalError("gone away")),
            mock.patch.object(taskrunner_main, "stop_remote_job") as stop,
            mock.patch.object(taskrunner_main, "download_task_files", return_value=False) as download,
        ):
            taskrunner_main.runtask(self.task, logfunc=lambda _msg: None, slotid=0)

        download.assert_called_once()
        # an error is not a cancel, which deletes the remote files
        stop.assert_not_called()

    def finish_with_database_errors(self, errors: int, **patches: t.Any) -> tuple[mock.Mock, list[float]]:
        """Run do_task with a collected result and this number of database errors at each query of its end."""
        exists, finish = taskrunner_main.task_exists, taskrunner_main.mark_finished
        sleeps: list[float] = []

        def failing(real: t.Callable[..., t.Any]) -> t.Callable[..., t.Any]:
            calls = itertools.count()

            def call(*args: t.Any, **kwargs: t.Any) -> t.Any:
                if next(calls) < errors:
                    msg = "gone away"
                    raise OperationalError(msg)
                return real(*args, **kwargs)

            return call

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "task_exists", side_effect=failing(exists)),
            mock.patch.object(taskrunner_main, "mark_finished", side_effect=failing(finish)),
            mock.patch.object(taskrunner_main, "remove_task_resultfiles") as remove,
            mock.patch.object(taskrunner_main.time, "sleep", side_effect=sleeps.append),
            mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=patches.get("stopping", False)),
        ):
            resultfile = Path(tmpdir, "job.txt")
            resultfile.write_text("###MJD uJy\n", encoding="utf-8")
            with mock.patch.object(taskrunner_main, "runtask", return_value=(resultfile, None)):
                taskrunner_main.do_task(self.task, slotid=0)
        return remove, sleeps

    def test_a_short_database_outage_does_not_discard_the_result(self) -> None:
        remove, sleeps = self.finish_with_database_errors(errors=2)

        remove.assert_not_called()
        assert sleeps == [taskrunner_main.DATABASE_RETRY_WAIT_SECONDS] * 4, sleeps
        self.task.refresh_from_db()
        assert self.task.finishtimestamp is not None

    def test_the_tries_of_the_database_have_a_limit(self) -> None:
        for name, limit, stopping in (("time", 0.0, False), ("stop", 900.0, True)):
            with (
                self.subTest(name),
                mock.patch.object(taskrunner_main, "DATABASE_RETRY_SECONDS", limit),
            ):
                try:
                    self.finish_with_database_errors(errors=1000, stopping=stopping)
                except OperationalError:
                    continue
                msg = "the tries have no limit"
                raise AssertionError(msg)

    def test_a_cancel_stops_the_remote_command_and_deletes_its_files(self) -> None:
        command, stop = self.run_attempt(cancelled=True)

        found = re.search(r"\.([0-9a-f]{32})\.pid", command[-1])
        assert found is not None, command[-1]
        token = found.group(1)
        stop.assert_called_once()
        assert stop.call_args.args[:3] == (self.task.id, token, 0), stop.call_args
        assert stop.call_args.kwargs == {"delete_files": True}, stop.call_args

    def test_a_stopping_slot_stops_the_remote_command_and_keeps_the_files(self) -> None:
        # the next task runner starts the task again, and that attempt writes the same file names
        _command, stop = self.run_attempt(stopping=True)

        stop.assert_called_once()
        assert stop.call_args.kwargs == {"delete_files": False}, stop.call_args

    def test_a_cancel_before_the_remote_command_starts_keeps_it_from_starting(self) -> None:
        # sshd can start the remote command after the stop. The real commands run here in that
        # order, with HOME in a temporary directory.
        command, _stop = self.run_attempt()
        remote = command[-1]
        found = re.search(r"\.([0-9a-f]{32})\.pid", remote)
        assert found is not None, remote

        with mock.patch.object(
            taskrunner_main.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
        ) as run:
            taskrunner_main.stop_remote_job(self.task.id, found.group(1), None, lambda _msg: None, delete_files=True)
        stopcommand = run.call_args.args[0][-1]

        with tempfile.TemporaryDirectory() as home:
            Path(home, "atlasserver", "results").mkdir(parents=True)
            env = {**os.environ, "HOME": home}
            stopped = subprocess.run(["bash", "-c", stopcommand], env=env, capture_output=True, text=True, check=False)
            late = subprocess.run(["bash", "-c", remote], env=env, capture_output=True, text=True, check=False)
            left = sorted(path.name for path in Path(home, "atlasserver", "results").iterdir())

        assert stopped.returncode == 0, stopped.stderr
        assert late.returncode == 143, (late.returncode, late.stderr)
        assert left == [], left

    def test_a_local_time_limit_stops_the_remote_command_and_keeps_the_files(self) -> None:
        # the program can be complete then, so the task gets a new attempt
        _command, stop = self.run_attempt(timed_out=True)

        stop.assert_called_once()
        assert stop.call_args.kwargs == {"delete_files": False}, stop.call_args

    def test_a_database_error_in_the_cancel_check_keeps_the_supervision(self) -> None:
        # an exception there would end the slot, and the remote command would run on
        proc = mock.MagicMock()
        proc.communicate.side_effect = [subprocess.TimeoutExpired(cmd="ssh", timeout=1), ("", ""), ("", "")]
        proc.returncode = 0
        logged: list[str] = []
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master"),
            mock.patch.object(taskrunner_main, "run_rsync", return_value=0),
            mock.patch("subprocess.Popen", return_value=proc),
            mock.patch.object(taskrunner_main, "CANCEL_CHECK_SECONDS", 0.0),
            mock.patch.object(taskrunner_main, "task_exists", side_effect=[OperationalError("gone away"), True]),
            mock.patch.object(taskrunner_main.os, "kill") as kill,
            mock.patch.object(taskrunner_main, "stop_remote_job") as stop,
        ):
            result = taskrunner_main.runtask(self.task, logfunc=logged.append, slotid=0)

        assert result == (None, None), result
        kill.assert_not_called()
        stop.assert_not_called()
        assert proc.communicate.call_count == 3, "the slot did not wait for the end of the remote command"
        assert any("could not check if the task exists: gone away" in line for line in logged), logged

    def test_a_dropped_connection_stops_the_remote_command_and_keeps_the_files(self) -> None:
        # the remote command continues without its connection, and the retry writes the same files
        taskrunner_main.connection_failed = False
        _command, stop = self.run_attempt(returncode=taskrunner_main.SSH_CONNECTION_FAILED)

        stop.assert_called_once()
        assert stop.call_args.kwargs == {"delete_files": False}, stop.call_args
        # run_slot then keeps the slot busy; see pause_after_connection_failure
        assert taskrunner_main.connection_failed

    def test_a_stopped_attempt_is_not_logged_as_a_failure_with_a_wait(self) -> None:
        logged: list[str] = []
        with (
            mock.patch.object(taskrunner_main, "runtask", return_value=(None, None)),
            mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=True),
            mock.patch.object(taskrunner_main, "log_general", side_effect=lambda msg, *_a, **_k: logged.append(msg)),
            mock.patch.object(taskrunner_main, "mark_finished") as finish,
        ):
            taskrunner_main.do_task(self.task, slotid=0)

        finish.assert_not_called()
        assert any("The next task runner starts the task again" in line for line in logged), logged
        assert not any("before the next attempt" in line for line in logged), logged

    def test_a_stop_after_the_remote_command_ended_keeps_the_result(self) -> None:
        # The stop came after runtask collected the result. A return without mark_finished would
        # make the next task runner run the whole task again.
        with tempfile.TemporaryDirectory() as tmpdir:
            resultfile = Path(tmpdir, "job.txt")
            resultfile.write_text("###MJD uJy\n", encoding="utf-8")
            with (
                mock.patch.object(taskrunner_main, "runtask", return_value=(resultfile, None)),
                mock.patch.object(taskrunner_main, "attempt_must_stop", return_value=True),
                mock.patch.object(taskrunner_main, "log_general"),
                mock.patch.object(taskrunner_main, "mark_finished", return_value=False) as finish,
                mock.patch.object(taskrunner_main, "remove_task_resultfiles"),
            ):
                taskrunner_main.do_task(self.task, slotid=0)

        finish.assert_called_once()
        assert finish.call_args.kwargs["error_msg"] is None, finish.call_args

    def test_a_stop_signal_after_the_collection_waits_for_the_record(self) -> None:
        # The signal comes after runtask, and before do_task records the result. If the slot ended
        # there, the next task runner would run the whole task again.
        def collect(**_kwargs: t.Any) -> tuple[Path, None]:
            taskrunner_main.request_stop(signal.SIGTERM, None)
            return resultfile, None

        with tempfile.TemporaryDirectory() as tmpdir:
            resultfile = Path(tmpdir, "job.txt")
            resultfile.write_text("###MJD uJy\n", encoding="utf-8")
            with (
                mock.patch.object(taskrunner_main, "signal"),
                mock.patch.object(taskrunner_main, "runtask", side_effect=collect),
                mock.patch.object(taskrunner_main, "log_general"),
                mock.patch.object(taskrunner_main, "mark_finished", return_value=True) as finish,
                mock.patch.object(taskrunner_main, "notify_finished"),
            ):
                taskrunner_main.run_slot(self.task, slotid=0)

        finish.assert_called_once()
        assert taskrunner_main._stop_requested  # noqa: SLF001
        assert not taskrunner_main._defer_stop, "the deferral outlived the attempt"  # noqa: SLF001

    def test_the_stop_log_says_whether_a_remote_command_ran(self) -> None:
        logged: list[str] = []
        for stdout in (f"{taskrunner_main.STOP_MARKER}\n", ""):
            with mock.patch.object(
                taskrunner_main.subprocess, "run", return_value=mock.Mock(returncode=0, stdout=stdout, stderr="")
            ):
                taskrunner_main.stop_remote_job(self.task.id, "a" * 32, None, logged.append, delete_files=True)

        assert logged == [
            "Stopped the remote command, and deleted the remote files",
            "No remote command ran, and deleted the remote files",
        ], logged

    def test_a_stop_signal_before_the_launch_starts_no_remote_command(self) -> None:
        # the deferral starts before the launch, so a signal there is noted and not an exit
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master"),
            mock.patch.object(taskrunner_main, "_stop_requested", True),
            mock.patch("subprocess.Popen") as popen,
        ):
            result = taskrunner_main.runtask(self.task, logfunc=lambda _msg: None, slotid=0)

        assert result == (None, None), result
        popen.assert_not_called()

    def test_the_stop_command_stops_only_a_session_with_the_token(self) -> None:
        token = "0" * 31 + "a"
        with (
            mock.patch.object(
                taskrunner_main.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
            ) as run,
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions),
            mock.patch.object(taskrunner_main, "open_ssh_master"),
        ):
            taskrunner_main.stop_remote_job(self.task.id, token, 0, lambda _msg: None, delete_files=False)
            kept = run.call_args.args[0]
            taskrunner_main.stop_remote_job(self.task.id, token, 0, lambda _msg: None, delete_files=True)
            deleted = run.call_args.args[0]

        assert kept[:3] == ["ssh", *self.sshoptions, taskrunner_main.REMOTE_SERVER], kept
        assert f"grep -q -F {token}; then pkill -TERM -s" in kept[-1], kept[-1]
        assert taskrunner_main.remote_pidfile(self.task.id, token) in kept[-1]
        # the stop file comes before the read of the pid file; see stop_remote_job
        assert kept[-1].startswith(f"touch {taskrunner_main.remote_stopfile(self.task.id, token)}; p="), kept[-1]
        assert "rm -rf" not in kept[-1], "the files of the next attempt must stay"
        jobname = taskrunner_main.jobfilename(self.task.id)
        assert f"rm -rf ~/atlasserver/results/{jobname}.* ~/atlasserver/results/task{self.task.id:05d}" in deleted[-1]

    def test_the_stop_uses_the_stop_connection_of_the_group(self) -> None:
        # Remote commands that a stop did not reach keep their sessions on the connection of the
        # tasks. sshd then refused each stop on it, and each restart left more of them.
        with (
            tempfile.TemporaryDirectory() as homedir,
            mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)),
            mock.patch.object(
                taskrunner_main.subprocess, "run", return_value=mock.Mock(returncode=0, stdout="", stderr="")
            ) as run,
            mock.patch.object(taskrunner_main, "open_ssh_master") as opened,
        ):
            slotid = taskrunner_main.SSH_SLOTS_PER_CONNECTION + 1
            taskrunner_main.stop_remote_job(self.task.id, "a" * 32, slotid, lambda _msg: None, delete_files=False)

        stopoptions = run.call_args.args[0][1:-2]
        assert "-oControlPath=~/.ssh/atlasserver/atlas-1-stop" in stopoptions, stopoptions
        assert opened.call_args.args[:2] == (slotid, stopoptions), opened.call_args
        assert opened.call_args.kwargs == {"stop": True}, opened.call_args

    def test_an_attempt_opens_the_stop_connection_before_its_remote_command(self) -> None:
        # at a restart, all the slots stop at the same time, and sc01 resets many new connections
        events: list[str] = []
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0

        def opened(*_args: object, stop: bool = False) -> bool:
            events.append("stop connection" if stop else "task connection")
            return True

        def started(*_args: object, **_kwargs: object) -> mock.MagicMock:
            events.append("remote command")
            return proc

        self.run_attempt_with_real_options(opened, started)

        assert events == ["task connection", "stop connection", "stop connection", "remote command"], events

    def test_an_image_task_opens_the_stop_connection_after_its_upload(self) -> None:
        # The upload can take a long time. The idle time of the stop connection then starts at the
        # launch of the remote command, and the connection stays open for the full command.
        events: list[str] = []
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        self.task = Task.objects.create(
            user=self.task.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=self.task
        )

        def opened(*_args: object, stop: bool = False) -> bool:
            events.append("stop connection" if stop else "task connection")
            return True

        def copied(command: list[str], *_args: object) -> int:
            events.append("download" if command[-2].startswith("atlas:") else "upload")
            return 0

        def started(*_args: object, **_kwargs: object) -> mock.MagicMock:
            events.append("remote command")
            return proc

        with (
            tempfile.TemporaryDirectory() as inputsdir,
            mock.patch.object(taskrunner_main.settings, "TASK_INPUTS_DIR", Path(inputsdir)),
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied),
        ):
            self.task.inputfile().write_text("MJD uJy\n", encoding="utf-8")
            self.run_attempt_with_real_options(opened, started, rsync=None)

        assert events == [
            "task connection",
            "stop connection",
            "upload",
            "stop connection",
            "remote command",
            "download",
            "download",
        ], events

    def test_a_copy_whose_ssh_session_failed_starts_again(self) -> None:
        # sshd can refuse the session on a full connection, and the remote file then stays.
        # Without a copy, the task runs again in full.
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        codes = [255, 12, 0, taskrunner_main.RSYNC_ABSENT_FILE_CODE]
        with (
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=codes) as rsync,
            mock.patch.object(taskrunner_main.time, "sleep") as sleep,
        ):
            self.run_attempt_with_real_options(mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None)

        sources = [Path(call.args[0][-2]).suffix for call in rsync.call_args_list]
        # the code of the image is a missing file, and not a failed session
        assert sources == [".txt", ".txt", ".txt", ".jpg"], sources
        assert sleep.call_args_list == [mock.call(taskrunner_main.RSYNC_RETRY_WAIT_SECONDS)] * 2
        assert not taskrunner_main.connection_failed

    def test_a_copy_opens_the_task_connection_again_before_each_new_try(self) -> None:
        # The connection can close after the remote command ended. Each try is a client, and a
        # client opens no connection of its own.
        events: list[str] = []
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0

        def opened(*_args: object, stop: bool = False) -> bool:
            events.append("stop connection" if stop else "task connection")
            return True

        def copied(command: list[str], *_args: object) -> int:
            events.append(f"copy {Path(command[-2]).suffix}")
            return 255 if events.count("copy .txt") == 1 else 0

        with (
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied),
            mock.patch.object(taskrunner_main.time, "sleep"),
        ):
            self.run_attempt_with_real_options(opened, mock.Mock(return_value=proc), rsync=None)

        assert events[-4:] == ["copy .txt", "task connection", "copy .txt", "copy .jpg"], events

    def test_a_copy_whose_ssh_session_fails_each_time_pauses_the_slot(self) -> None:
        # without the pause, the slot takes the next task at once and fails it in about a second
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        with (
            mock.patch.object(taskrunner_main, "run_rsync", return_value=255) as rsync,
            mock.patch.object(taskrunner_main.time, "sleep"),
        ):
            self.run_attempt_with_real_options(mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None)

        sources = [Path(call.args[0][-2]).suffix for call in rsync.call_args_list]
        # the copy of the image uses the same connection, so it does not start
        assert sources == [".txt"] * taskrunner_main.RSYNC_CONNECTION_TRIES, sources
        assert taskrunner_main.connection_failed

    def test_a_task_whose_image_copy_fails_is_not_finished(self) -> None:
        # The result came, but the image stays on sc01, and nothing copies it later. A finish then
        # gives a task with no image.
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0

        def copied(command: list[str], *_args: object) -> int:
            if Path(command[-2]).suffix == ".txt":
                Path(command[-1]).write_text("MJD uJy\n", encoding="utf-8")
                return 0
            return 255

        with (
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied),
            mock.patch.object(taskrunner_main.time, "sleep"),
        ):
            result = self.run_attempt_with_real_options(
                mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None, keep_results=True
            )

        outcome, resultfiles = result
        assert outcome == (None, None), outcome
        # the result file of the next attempt has the same name
        assert resultfiles == {}, resultfiles

    def test_a_stopping_slot_does_not_try_a_failed_copy_again(self) -> None:
        # After the stop, the next task runner can start the task again. A new try can then
        # find the image of the new attempt gone, and publish a mix of the two attempts.
        self.addCleanup(setattr, taskrunner_main, "connection_failed", False)
        taskrunner_main._stop_requested = True  # noqa: SLF001
        with (
            mock.patch.object(taskrunner_main, "run_rsync", return_value=255) as rsync,
            mock.patch.object(taskrunner_main.time, "sleep") as sleep,
            mock.patch.object(taskrunner_main, "open_ssh_master") as opened,
        ):
            code = taskrunner_main.copy_with_rsync(["rsync", "a", "b"], lambda _msg: None, self.sshoptions, 0)

        assert code == 255, code
        assert rsync.call_count == 1, rsync.call_args_list
        sleep.assert_not_called()
        opened.assert_not_called()

    def test_a_stopping_slot_publishes_nothing_after_an_absent_image(self) -> None:
        # The new attempt can have copied the image, and then the old attempt finds it absent.
        # A publish then gives the photometry of the old attempt with the image of the new one.
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0

        def copied(command: list[str], *_args: object) -> int:
            if Path(command[-2]).suffix == ".txt":
                Path(command[-1]).write_text("MJD uJy\n1.0 2.0\n", encoding="utf-8")
                taskrunner_main._stop_requested = True  # noqa: SLF001
                return 0
            return taskrunner_main.RSYNC_ABSENT_FILE_CODE

        with mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied):
            outcome, resultfiles = self.run_attempt_with_real_options(
                mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None, keep_results=True
            )

        assert outcome == (None, None), outcome
        assert resultfiles == {}, resultfiles

    def test_a_failed_attempt_leaves_the_result_of_a_newer_attempt(self) -> None:
        # After a restart, a new slot can finish the task while the old slot waits to copy the
        # image again. The two attempts use the same local paths.
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        resultname = taskrunner_main.jobfilename(self.task.id, ".txt")

        def copied(command: list[str], *_args: object) -> int:
            if Path(command[-2]).suffix == ".txt":
                Path(command[-1]).write_text("old attempt\n", encoding="utf-8")
                return 0
            Path(taskrunner_main.settings.RESULTS_DIR, resultname).write_text("new attempt\n", encoding="utf-8")
            return 255

        with (
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied),
            mock.patch.object(taskrunner_main.time, "sleep"),
        ):
            outcome, resultfiles = self.run_attempt_with_real_options(
                mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None, keep_results=True
            )

        assert outcome == (None, None), outcome
        assert resultfiles == {resultname: "new attempt\n"}, resultfiles

    def test_a_timeout_or_a_file_error_of_the_image_copy_fails_the_attempt(self) -> None:
        # rsync gives None at its timeout and 11 for a file error. The image stays on sc01 or is
        # incomplete, and nothing copies it later.
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        for code in (None, 11):
            with self.subTest(code=code):

                def copied(command: list[str], *_args: object, code: int | None = code) -> int | None:
                    if Path(command[-2]).suffix == ".txt":
                        Path(command[-1]).write_text("MJD uJy\n1.0 2.0\n", encoding="utf-8")
                        return 0
                    return code

                with mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied) as rsync:
                    outcome, resultfiles = self.run_attempt_with_real_options(
                        mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None, keep_results=True
                    )

                assert outcome == (None, None), outcome
                assert resultfiles == {}, resultfiles
                # only a failed ssh session gets the tries again, and the pause of the slot
                assert rsync.call_count == 2, rsync.call_args_list
                assert not taskrunner_main.connection_failed

    def test_a_task_with_no_image_on_sc01_is_finished(self) -> None:
        # rsync gives 23 for a remote file that is not there
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        resultname = taskrunner_main.jobfilename(self.task.id, ".txt")

        def copied(command: list[str], *_args: object) -> int:
            if Path(command[-2]).suffix == ".txt":
                Path(command[-1]).write_text("MJD uJy\n1.0 2.0\n", encoding="utf-8")
                return 0
            return taskrunner_main.RSYNC_ABSENT_FILE_CODE

        with mock.patch.object(taskrunner_main, "run_rsync", side_effect=copied):
            (resultfile, error), resultfiles = self.run_attempt_with_real_options(
                mock.Mock(return_value=True), mock.Mock(return_value=proc), rsync=None, keep_results=True
            )

        assert resultfile is not None, resultfile
        assert resultfile.name == resultname, resultfile
        assert error is None, error
        assert resultfiles == {resultname: "MJD uJy\n1.0 2.0\n"}, resultfiles

    def run_attempt_with_real_options(
        self,
        opened: t.Callable[..., bool],
        started: t.Callable[..., t.Any],
        rsync: int | None = 0,
        *,
        keep_results: bool = False,
    ) -> t.Any:
        taskrunner_main.connection_failed = False
        with contextlib.ExitStack() as stack:
            homedir = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(
                mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir))
            )
            stack.enter_context(mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(homedir, "results")))
            stack.enter_context(mock.patch.object(taskrunner_main, "open_ssh_master", side_effect=opened))
            stack.enter_context(mock.patch("subprocess.Popen", side_effect=started))
            stack.enter_context(mock.patch.object(taskrunner_main, "task_exists", return_value=True))
            if rsync is not None:
                stack.enter_context(mock.patch.object(taskrunner_main, "run_rsync", return_value=rsync))
            outcome = taskrunner_main.runtask(self.task, logfunc=lambda _msg: None, slotid=0)
            if keep_results:
                # also a staging directory that the attempt did not remove
                resultfiles = {
                    path.name: path.read_text(encoding="utf-8") if path.is_file() else "<directory>"
                    for path in Path(homedir, "results").iterdir()
                }
                return outcome, resultfiles
            return outcome

    def test_a_slot_with_no_stop_connection_sends_no_stop(self) -> None:
        # an ssh with no options can open a connection of its own; see SSH_NO_OWN_CONNECTION
        logged: list[str] = []
        with (
            mock.patch.object(taskrunner_main, "ssh_options", return_value=[]),
            mock.patch.object(taskrunner_main.subprocess, "run") as run,
        ):
            taskrunner_main.stop_remote_job(self.task.id, "a" * 32, 0, logged.append, delete_files=False)

        run.assert_not_called()
        assert any("no stop connection" in line for line in logged), logged

    def test_a_stop_command_that_fails_is_reported_and_not_raised(self) -> None:
        logged: list[str] = []
        with mock.patch.object(
            taskrunner_main.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=60)
        ):
            taskrunner_main.stop_remote_job(self.task.id, "a" * 32, None, logged.append, delete_files=True)

        assert any("took more than" in line for line in logged), logged


class RemoteCleanUpTests(TestCase):
    """The hourly maintenance removes the old remote files of the attempts that nothing collected.

    A stop, a local time limit, a failed connection and a failed copy keep the remote files for the
    next attempt. If the user deletes the task before that attempt, nothing else removes them.
    """

    sshoptions: t.ClassVar[list[str]] = ["-oControlPath=~/x/atlas-0-stop"]

    def run_cleanup(self, **run_kwargs: t.Any) -> tuple[list[str], mock.Mock]:
        """Run remove_old_remote_files with a mock of subprocess.run, and return the log and that mock."""
        logged: list[str] = []
        run_kwargs.setdefault("return_value", mock.Mock(returncode=0, stdout="", stderr=""))
        with (
            mock.patch.object(taskrunner_main, "ssh_options", return_value=self.sshoptions) as options,
            mock.patch.object(taskrunner_main, "open_ssh_master", return_value=True) as opened,
            mock.patch.object(taskrunner_main.subprocess, "run", **run_kwargs) as run,
        ):
            taskrunner_main.remove_old_remote_files(logged.append)

        # the stop connection of the first group of slots, which exists already
        assert options.call_args.args[0] == 0, options.call_args
        assert options.call_args.kwargs == {"stop": True}, options.call_args
        assert opened.call_args.args[:2] == (0, self.sshoptions), opened.call_args
        assert opened.call_args.kwargs == {"stop": True}, opened.call_args
        return logged, run

    def test_the_command(self) -> None:
        logged, run = self.run_cleanup()

        command = run.call_args.args[0]
        assert command[:-1] == ["ssh", *self.sshoptions, taskrunner_main.REMOTE_SERVER], command
        assert command[-1] == (
            "find ~/atlasserver/results -mindepth 1 -maxdepth 1 "
            r"\( -regex '.*/job[0-9][0-9]*\..*' -o -regex '.*/stop\.job[0-9][0-9]*\..*' "
            r"-o -regex '.*/task[0-9][0-9]*' \) "
            "-mmin +1440 -print -exec rm -rf -- {} +"
        ), command[-1]
        assert run.call_args.kwargs["timeout"] == taskrunner_main.REMOTE_STOP_TIMEOUT_SECONDS
        assert logged == ["Removed 0 remote files and directories that are older than 24 hours"], logged

    def test_the_age_is_much_longer_than_an_attempt(self) -> None:
        # a file of an attempt that runs, or of a task that waits for its next attempt, must stay
        assert taskrunner_main.REMOTE_FILE_MAX_AGE_SECONDS >= 2 * taskrunner_main.TASK_MAXTIME_SECONDS

    def test_the_command_removes_only_old_entries_of_the_task_runner(self) -> None:
        # the real command runs here in a shell, with HOME in a temporary directory
        _logged, run = self.run_cleanup()
        command = run.call_args.args[0][-1]

        with tempfile.TemporaryDirectory() as home:
            resultdir = Path(home, "atlasserver", "results")
            resultdir.mkdir(parents=True)
            old = time.time() - 2 * taskrunner_main.REMOTE_FILE_MAX_AGE_SECONDS
            token = "a" * 32
            removed = ["job00042.txt", f"job00042.{token}.pid", f"stop.job00042.{token}", "task00042"]
            kept = ["notes.txt", "jobABC.txt", "job00042", "stop.txt", "taskABC", "job00043.txt", "task00043"]
            for name in removed + kept:
                if name.startswith("task"):
                    Path(resultdir, name).mkdir()
                    Path(resultdir, name, "stack.fits").touch()
                else:
                    Path(resultdir, name).touch()
                if name not in {"job00043.txt", "task00043"}:
                    os.utime(Path(resultdir, name), (old, old))

            env = {**os.environ, "HOME": home}
            result = subprocess.run(["bash", "-c", command], env=env, capture_output=True, text=True, check=False)
            left = sorted(path.name for path in resultdir.iterdir())

        assert result.returncode == 0, result.stderr
        assert left == sorted(kept), left
        assert len(result.stdout.splitlines()) == len(removed), result.stdout

    def test_a_failure_is_only_logged(self) -> None:
        logged, _run = self.run_cleanup(side_effect=subprocess.TimeoutExpired(cmd="ssh", timeout=60))
        assert any("could not remove the old remote files" in line for line in logged), logged

        logged, _run = self.run_cleanup(
            return_value=mock.Mock(returncode=1, stdout="", stderr="find: No such file or directory")
        )
        assert any("could not remove the old remote files" in line for line in logged), logged
        assert any("No such file or directory" in line for line in logged), logged

    def test_with_no_stop_connection_no_command_runs(self) -> None:
        # an ssh with no options can open a connection of its own; see SSH_NO_OWN_CONNECTION
        logged: list[str] = []
        for options, isopen in (([], True), (self.sshoptions, False)):
            with (
                mock.patch.object(taskrunner_main, "ssh_options", return_value=options),
                mock.patch.object(taskrunner_main, "open_ssh_master", return_value=isopen),
                mock.patch.object(taskrunner_main.subprocess, "run") as run,
            ):
                taskrunner_main.remove_old_remote_files(logged.append)
            run.assert_not_called()
        assert any("no stop connection" in line for line in logged), logged

    def test_the_hourly_maintenance_removes_the_old_remote_files(self) -> None:
        with (
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "remove_old_remote_files") as cleanup,
        ):
            taskrunner_main.do_maintenance()
            assert taskrunner_main._remote_clean_up is not None  # noqa: SLF001
            taskrunner_main._remote_clean_up.join(10)  # noqa: SLF001

        cleanup.assert_called_once()

    def test_a_remote_host_that_does_not_reply_does_not_stop_the_main_loop(self) -> None:
        replies = threading.Event()
        logged: list[str] = []

        with mock.patch.object(taskrunner_main, "remove_old_remote_files", side_effect=lambda _log: replies.wait(30)):
            first = taskrunner_main.start_remote_clean_up(logged.append)
            assert first is not None
            assert first.is_alive()
            # a second thread would wait for the same lock
            assert taskrunner_main.start_remote_clean_up(logged.append) is None
            assert any("still runs" in line for line in logged), logged

            replies.set()
            first.join(10)
            second = taskrunner_main.start_remote_clean_up(logged.append)
            assert second is not None
            second.join(10)

    def test_a_step_that_fails_does_not_stop_the_next_steps(self) -> None:
        steps = ["remove_unverified_accounts", "remove_tasks_of_inactive_users", "send_pending_batch_emails"]
        with (
            mock.patch.object(taskrunner_main, "log_general") as log,
            mock.patch.object(taskrunner_main, "remove_old_tasks", side_effect=OSError("disk")) as sweep,
            mock.patch.object(taskrunner_main, "start_remote_clean_up") as cleanup,
            mock.patch.object(taskrunner_main.taskqueue, "remove_old_usage_records", side_effect=OSError("disk")),
            contextlib.ExitStack() as stack,
        ):
            mocks = [
                stack.enter_context(mock.patch.object(taskrunner_main, step, side_effect=OSError("disk")))
                for step in steps
            ]
            taskrunner_main.do_maintenance()

        assert sweep.call_count > 1, sweep.call_args_list
        for stepmock in mocks:
            stepmock.assert_called_once()
        cleanup.assert_called_once()
        messages = "\n".join(str(call) for call in log.call_args_list)
        for step in [*steps, "remove_old_tasks", "remove_old_usage_records"]:
            assert f"the step '{step}" in messages, messages

    def test_the_maintenance_keeps_the_api_tasks_of_the_statistics(self) -> None:
        # the statistics of the last 30 days count the rows, also those of deleted tasks
        user = User.objects.create_user(username="apistats", email="apistats@example.com", password=None)
        young, old = (
            Task.objects.create(
                user=user,
                ra=1.0,
                dec=2.0,
                from_api=True,
                is_archived=True,
                finishtimestamp=timezone.now() - dt.timedelta(days=days),
            )
            for days in (29, 32)
        )
        with (
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "start_remote_clean_up"),
        ):
            taskrunner_main.do_maintenance()

        assert Task.objects.filter(pk=young.pk).exists()
        assert not Task.objects.filter(pk=old.pk).exists()


class SlotStopSignalTests(SimpleTestCase):
    """A stop signal waits for the poll loop, and a slot stops when its task runner is gone."""

    def tearDown(self) -> None:
        taskrunner_main._stop_requested = False  # noqa: SLF001
        taskrunner_main._defer_stop = False  # noqa: SLF001

    def test_a_signal_in_the_poll_loop_only_asks_for_a_stop(self) -> None:
        with taskrunner_main.stop_signals_deferred():
            taskrunner_main.request_stop(signal.SIGINT, None)
            assert taskrunner_main.attempt_must_stop()

    def test_a_nested_deferral_keeps_the_outer_deferral(self) -> None:
        with taskrunner_main.stop_signals_deferred():
            with taskrunner_main.stop_signals_deferred():
                pass
            taskrunner_main.request_stop(signal.SIGINT, None)
            assert taskrunner_main.attempt_must_stop()
        assert not taskrunner_main._defer_stop  # noqa: SLF001

    def test_a_signal_outside_the_poll_loop_ends_the_slot(self) -> None:
        # as the default action of the signal does: the slot has no remote command to stop there
        code = None
        try:
            taskrunner_main.request_stop(signal.SIGHUP, None)
        except SystemExit as ex:
            code = ex.code
        assert code == 128 + signal.SIGHUP, f"a stop signal outside the poll loop gave {code}"

    def test_a_closed_terminal_does_not_stop_the_file_log(self) -> None:
        # after `atlastaskrunner stop`, the slot still logs and records its result
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print", side_effect=OSError(5, "Input/output error")),
        ):
            taskrunner_main.log_general("the terminal is gone")
            written = Path(tmpdir, "fprunnerlog_latest.txt").read_text(encoding="utf-8")

        assert written.endswith("  the terminal is gone\n"), written

    def test_a_log_file_that_gives_an_error_does_not_stop_the_caller(self) -> None:
        # The error handlers of the main loop write to the log. An error of the log must not stop
        # the task runner.
        yesterday = time.time() - 86400
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print") as printed,
        ):
            with mock.patch.object(Path, "open", side_effect=OSError(28, "No space left on device")):
                taskrunner_main.log_general("no space for this line")
            logfile = Path(tmpdir, "fprunnerlog_latest.txt")
            logfile.write_text("old\n", encoding="utf-8")
            os.utime(logfile, (yesterday, yesterday))
            with mock.patch.object(taskrunner_main.shutil, "copyfile", side_effect=OSError(28, "No space left")):
                taskrunner_main.log_general("no space for the archive")

        assert printed.call_count == 2, printed.call_args_list

    def test_each_line_of_a_message_has_the_time_and_the_slot(self) -> None:
        # The stderr of ssh has more than one line. A line with no time is not found by a search
        # of the log by time, and a line with no slot in the main log has no known slot.
        stderr = "kex_exchange_identification: read: Connection reset by peer\r\nConnection reset by 192.0.2.1 port 22"
        # not saved: the attempt below makes no query of the database
        task = Task(id=7, user=User(username="logger", email="log@example.com"), ra=1.0, dec=2.0)

        def failed(**kwargs: t.Any) -> tuple[None, None]:
            kwargs["logfunc"](f"ERROR: ssh did not open the connection of the slot group: {stderr}")
            return None, None

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print"),
            mock.patch.object(taskrunner_main, "runtask", side_effect=failed),
            mock.patch.object(taskrunner_main, "task_exists", return_value=False),
            mock.patch.object(taskrunner_main, "remove_task_resultfiles"),
        ):
            taskrunner_main.do_task(task, slotid=3)
            slotlog = Path(tmpdir, "fprunnerlog_latest_slot03.txt").read_text(encoding="utf-8").splitlines()
            mainlog = Path(tmpdir, "fprunnerlog_latest.txt").read_text(encoding="utf-8").splitlines()

        stamp = r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d  "
        prefix = "slot  3 task 00007: "
        for log in (slotlog, mainlog):
            assert all(re.match(stamp + re.escape(prefix), line) for line in log), log
        assert any(line.endswith(prefix + "Connection reset by 192.0.2.1 port 22") for line in slotlog), slotlog

    def test_a_slot_whose_task_runner_stopped_must_stop(self) -> None:
        dead = mock.Mock()
        dead.is_alive.return_value = False
        with mock.patch.object(taskrunner_main.mp, "parent_process", return_value=dead):
            assert taskrunner_main.attempt_must_stop()

    def test_a_slot_with_its_task_runner_continues(self) -> None:
        alive = mock.Mock()
        alive.is_alive.return_value = True
        with mock.patch.object(taskrunner_main.mp, "parent_process", return_value=alive):
            assert not taskrunner_main.attempt_must_stop()
        # and a process with no parent process, such as this test, also continues
        assert not taskrunner_main.attempt_must_stop()


class LogRotationTests(SimpleTestCase):
    """The main process and the slot processes write the same log, and each one can archive it."""

    def write_old_log(self, logdir: Path) -> Path:
        """Write a log of yesterday, and return its path."""
        latest = Path(logdir, "fprunnerlog_latest.txt")
        latest.write_text("yesterday\n", encoding="utf-8")
        old = time.time() - 86400
        os.utime(latest, (old, old))
        return latest

    def test_a_second_process_does_not_archive_the_log_again(self) -> None:
        # This process reads the old time of the last write. Before it gets the lock, a different
        # process archives the log and writes the first line of today. A second copy would then
        # replace the archive of yesterday with that line.
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print"),
        ):
            latest = self.write_old_log(Path(tmpdir))
            yesterday = dt.datetime.fromtimestamp(latest.stat().st_mtime, tz=dt.UTC)
            archive = Path(tmpdir, f"fprunnerlog_{yesterday:%Y-%m-%d}.txt")
            realflock = fcntl.flock
            locks: list[int] = []

            def other_process_first(fd: t.Any, operation: int) -> None:
                if operation == fcntl.LOCK_EX and not locks:
                    shutil.copyfile(latest, archive)
                    latest.write_text("first line of today\n", encoding="utf-8")
                locks.append(operation)
                realflock(fd, operation)

            with mock.patch.object(taskrunner_main.fcntl, "flock", side_effect=other_process_first):
                taskrunner_main.log_general("second line of today")

            assert fcntl.LOCK_EX in locks, locks
            assert archive.read_text(encoding="utf-8") == "yesterday\n"
            assert latest.read_text(encoding="utf-8").splitlines()[0] == "first line of today"
            assert latest.read_text(encoding="utf-8").splitlines()[1].endswith("  second line of today")
            assert sorted(path.name for path in Path(tmpdir).glob("*.txt")) == sorted([archive.name, latest.name])

    def test_the_archive_is_made_once(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print"),
        ):
            latest = self.write_old_log(Path(tmpdir))
            yesterday = dt.datetime.fromtimestamp(latest.stat().st_mtime, tz=dt.UTC)
            taskrunner_main.log_general("one")
            taskrunner_main.log_general("two")

            archive = Path(tmpdir, f"fprunnerlog_{yesterday:%Y-%m-%d}.txt")
            assert archive.read_text(encoding="utf-8") == "yesterday\n"
            lines = latest.read_text(encoding="utf-8").splitlines()
            assert [line.split("  ", 1)[1] for line in lines] == ["one", "two"], lines

    def test_a_lock_failure_does_not_stop_the_log(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)),
            mock.patch("builtins.print"),
            mock.patch.object(taskrunner_main.fcntl, "flock", side_effect=OSError(37, "No locks available")),
        ):
            latest = self.write_old_log(Path(tmpdir))
            taskrunner_main.log_general("written without the lock")

            assert latest.read_text(encoding="utf-8").endswith("  written without the lock\n")


class LostConnectionTests(TestCase):
    """The task runner has no request, so nothing else closes a connection that the database closed."""

    def test_a_connection_outside_a_transaction_is_checked(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        outside = mock.Mock(in_atomic_block=False)
        with (
            mock.patch.object(taskrunner_main.transaction, "get_connection", return_value=outside),
            mock.patch.object(taskrunner_main, "close_old_connections") as closer,
        ):
            taskrunner_main.replace_lost_connection()

        closer.assert_called_once_with()

    def test_a_connection_in_a_transaction_is_kept(self) -> None:
        # the close would end the transaction of the caller
        from atlasserver.taskrunner import main as taskrunner_main

        with mock.patch.object(taskrunner_main, "close_old_connections") as closer:
            taskrunner_main.replace_lost_connection()

        closer.assert_not_called()

    def test_the_poll_of_a_slot_checks_the_connection(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        with mock.patch.object(taskrunner_main, "replace_lost_connection") as check:
            assert taskrunner_main.task_exists(taskid=123456) is False

        check.assert_called_once_with()


class MainLoopDatabaseErrorTests(TestCase):
    """An error of the database must not stop the main loop.

    If main() ends, the interpreter waits for each slot process, for up to TASK_MAXTIME_SECONDS,
    and no task starts in that time.
    """

    class EndOfTestError(Exception):
        """The fake sleep raises this after the last pass of the main loop."""

    def run_main(self, passes: int, **patches: t.Any) -> list[str]:
        """Run main() for a number of passes, with these attributes of taskrunner_main patched, and return the log."""
        logged: list[str] = []
        sleeps = itertools.count()

        def sleep(_seconds: float) -> None:
            if next(sleeps) >= passes:
                raise self.EndOfTestError

        with contextlib.ExitStack() as stack:
            tmpdir = stack.enter_context(tempfile.TemporaryDirectory())
            stack.enter_context(mock.patch.object(taskrunner_main.runnerstatus, "LOG_DIR", Path(tmpdir)))
            stack.enter_context(mock.patch.object(taskrunner_main, "signal"))
            stack.enter_context(mock.patch.object(taskrunner_main.mp, "set_start_method"))
            stack.enter_context(mock.patch.object(taskrunner_main.time, "sleep", side_effect=sleep))
            stack.enter_context(
                mock.patch.object(taskrunner_main, "log_general", side_effect=lambda msg, *_a, **_k: logged.append(msg))
            )
            stack.enter_context(mock.patch.object(taskrunner_main, "open_attempts_when_readable", return_value=[]))
            stack.enter_context(mock.patch.object(taskrunner_main, "replace_lost_connection"))
            stack.enter_context(mock.patch.object(taskrunner_main, "do_maintenance"))
            stack.enter_context(mock.patch.object(taskrunner_main, "current_usage", return_value={}))
            stack.enter_context(mock.patch.object(taskrunner_main.taskqueue, "calculate_queue_positions"))
            for name, value in patches.items():
                stack.enter_context(mock.patch.object(taskrunner_main, name, value))
            # main() has no other end. An error of the database goes out of this block, and the test fails.
            with contextlib.suppress(self.EndOfTestError):
                taskrunner_main.main()
        return logged

    def test_a_refused_connection_does_not_stop_the_main_loop(self) -> None:
        refused = OperationalError(2002, "Can't connect to server on 'localhost'")
        status = mock.Mock(side_effect=refused)
        nexttask = mock.Mock(side_effect=refused)

        logged = self.run_main(passes=50, write_status=status, next_task=nexttask)

        assert status.call_count >= 1, "the status file was not tried"
        assert nexttask.call_count == 50, "a pass did not look for a task"
        # the outage lasts, and the log gets the first error of each kind and not one line each pass
        errors = [line for line in logged if "Can't connect" in line]
        assert len(errors) == 2, errors
        assert any(line.startswith("ERROR: could not write the status file") for line in errors), errors
        assert any(line.startswith("ERROR: could not read the queue") for line in errors), errors

    def test_the_free_slot_takes_a_task_when_the_database_answers_again(self) -> None:
        user = User.objects.create_user(username="loop", email="loop@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0)
        from django.db import InterfaceError

        answers: list[t.Any] = [OperationalError("gone away"), InterfaceError("closed"), task]

        def nexttask(*_args: t.Any) -> Task | None:
            answer = answers.pop(0) if answers else None
            if isinstance(answer, Exception):
                raise answer
            return answer

        proc = mock.Mock(exitcode=None)
        with mock.patch.object(taskrunner_main, "start_in_slot", return_value=proc) as start:
            self.run_main(passes=5, write_status=mock.Mock(), next_task=nexttask)

        start.assert_called_once()
        assert start.call_args.args[:2] == (task, 0), start.call_args

    def test_a_repeated_error_goes_to_the_log_at_an_interval(self) -> None:
        logged: list[str] = []
        now = [0.0]
        log = taskrunner_main.RepeatedErrorLog(logged.append, interval=60.0, clock=lambda: now[0])

        for second in range(125):
            now[0] = float(second)
            log("ERROR: the database refused the connection")

        assert logged == [
            "ERROR: the database refused the connection",
            "ERROR: the database refused the connection (59 errors since the last log line)",
            "ERROR: the database refused the connection (59 errors since the last log line)",
        ], logged


class MpcNameCharacterTests(TestCase):
    """The runner gives the name as one argument to a remote script that reads key=value options."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="mpcnamer", email="mpc@example.com", password=None)
        self.client.force_login(self.user)

    def submit(self, name: str) -> t.Any:
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"mpc_name": name}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_option_text_and_expansions_are_refused(self) -> None:
        for name in ("tdo=1", "a$(id)", "a`id`", "a\\b", "-h", "a\nb", "a\tb"):
            with self.subTest(name=name):
                response = self.submit(name)
                assert response.status_code == 400, (name, response.status_code)
                assert "mpc_name" in json.dumps(response.json()), response.content
        assert not Task.objects.exists()

    def test_real_designations_are_accepted(self) -> None:
        for name in ("Hale-Bopp", "C/2020 F3 (NEOWISE)", "1P/Halley", "2023 AB12", "(433) Eros"):
            with self.subTest(name=name):
                assert self.submit(name).status_code == 201, name


class TaskRunnerEmailTests(TestCase):
    """Tests for the batch result email.

    The task is marked finished before the email is sent, so batching must not rely on the
    finishing task still looking unfinished, and a send failure must not propagate.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="mailer", email="m@example.com", password=None)
        self.stamp = timezone.now()
        django_mail.outbox.clear()

    def make_batch_task(self, finished: bool) -> Task:
        return Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            timestamp=self.stamp,
            send_email=True,
            finishtimestamp=timezone.now() if finished else None,
        )

    def test_a_batch_whose_last_task_was_cancelled_gets_its_email(self) -> None:
        """A slot sends the email of a batch when it finishes the last unfinished task of the batch.

        When the user cancels that task, no slot finishes the batch. The maintenance step finds the
        batch and sends the email of the finished tasks.
        """
        from atlasserver.taskrunner import main as taskrunner_main

        self.make_batch_task(finished=True)
        cancelled = self.make_batch_task(finished=False)
        cancelled.delete()

        first = taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)
        second = taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)

        assert len(django_mail.outbox) == 1, [message.subject for message in django_mail.outbox]
        assert django_mail.outbox[0].to == ["m@example.com"]
        assert (first, second) == (1, 0), (first, second)

    def test_a_refused_batch_email_is_not_counted(self) -> None:
        # the mail server refused the message, so the log must not report it as sent
        from atlasserver.taskrunner import main as taskrunner_main

        self.make_batch_task(finished=True)
        self.make_batch_task(finished=False).delete()

        with mock.patch.object(taskrunner_main, "send_result_email", side_effect=OSError("refused")):
            count = taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)

        assert count == 0, count

    def test_the_step_keeps_the_status_file_fresh_before_each_send(self) -> None:
        # each send waits for the mail server, and the maintenance blocks the main loop
        from atlasserver.taskrunner import main as taskrunner_main

        self.make_batch_task(finished=True)
        beats: list[None] = []

        taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None, heartbeat=lambda: beats.append(None))

        assert len(beats) == 1, beats
        assert len(django_mail.outbox) == 1

    def test_the_step_waits_for_a_batch_with_an_unfinished_task(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        self.make_batch_task(finished=True)
        self.make_batch_task(finished=False)

        taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)

        assert not django_mail.outbox

    def test_migration_0013_marks_only_the_complete_batches(self) -> None:
        """A task from before email_sent can have False for a batch that got its email.

        The migration marks the finished tasks of each complete batch, so that the step sends no
        second email for such a batch. A batch with an unfinished task never got its email, so
        its finished tasks stay unmarked, and a cancel of its last task still gets the email.
        """
        from importlib import import_module

        from django.apps import apps as django_apps

        from atlasserver.taskrunner import main as taskrunner_main

        migration = import_module("atlasserver.forcephot.migrations.0013_mark_complete_batches_emailed")
        complete = self.make_batch_task(finished=True)
        self.stamp = self.stamp - dt.timedelta(minutes=5)
        openfinished = self.make_batch_task(finished=True)
        openunfinished = self.make_batch_task(finished=False)

        migration.mark_complete_batches(django_apps, None)

        assert Task.objects.get(pk=complete.pk).email_sent is True
        assert Task.objects.get(pk=openfinished.pk).email_sent is False
        assert Task.objects.get(pk=openunfinished.pk).email_sent is False

        taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)
        assert not django_mail.outbox, "a batch got a second email"

        openunfinished.delete()
        taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)
        assert len(django_mail.outbox) == 1, "the open batch whose last task went got no email"

    def test_migration_0013_keeps_a_complete_batch_after_the_reliable_time(self) -> None:
        """After a runner that writes email_sent ran, a complete batch with False got no email.

        For example its last task was cancelled before migration 0013. The migration leaves it, and
        the maintenance then sends the email that the batch did not get.
        """
        from importlib import import_module

        from django.apps import apps as django_apps

        from atlasserver.taskrunner import main as taskrunner_main

        migration = import_module("atlasserver.forcephot.migrations.0013_mark_complete_batches_emailed")
        finished = self.make_batch_task(finished=True)

        # the reliable time before the finish of the task: migration 0011 ran a day ago
        with mock.patch.object(migration, "RESTART_MARGIN", -dt.timedelta(days=1)):
            migration.mark_complete_batches(django_apps, None)

        assert Task.objects.get(pk=finished.pk).email_sent is False
        taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)
        assert len(django_mail.outbox) == 1, "the batch that got no email got none from the maintenance"

    def test_email_waits_for_the_rest_of_the_batch(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        finishing = self.make_batch_task(finished=True)
        self.make_batch_task(finished=False)

        taskrunner_main.send_email_if_needed(task=finishing, logfunc=lambda _msg: None)

        assert not django_mail.outbox

    def test_two_slots_that_finish_a_batch_at_the_same_time_send_one_email(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        # the two last tasks of the batch are finished before one of the two slots reads the batch
        first = self.make_batch_task(finished=True)
        second = self.make_batch_task(finished=True)
        logged: list[str] = []

        taskrunner_main.send_email_if_needed(task=first, logfunc=logged.append)
        taskrunner_main.send_email_if_needed(task=second, logfunc=logged.append)

        assert len(django_mail.outbox) == 1, [message.subject for message in django_mail.outbox]
        assert logged[-1].startswith("There is no email to send: this batch has its email"), logged

    def test_email_sent_once_the_batch_is_complete(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        first = self.make_batch_task(finished=True)
        finishing = self.make_batch_task(finished=True)

        taskrunner_main.send_email_if_needed(task=finishing, logfunc=lambda _msg: None)

        assert len(django_mail.outbox) == 1
        body = django_mail.outbox[0].body
        assert django_mail.outbox[0].to == ["m@example.com"]
        for task in (first, finishing):
            assert f"Task {task.id}:" in body

    def test_an_mpc_task_names_its_object_rather_than_empty_coordinates(self) -> None:
        # the mail read the coordinate columns and nothing else, so every MPC task announced
        # itself as "RA None Dec None"
        from atlasserver.taskrunner import main as taskrunner_main

        finishing = Task.objects.create(
            user=self.user, mpc_name="Makemake", timestamp=self.stamp, send_email=True, finishtimestamp=timezone.now()
        )

        taskrunner_main.send_email_if_needed(task=finishing, logfunc=lambda _msg: None)

        body = str(django_mail.outbox[0].body)
        assert "MPC[Makemake]" in body, body
        assert "None" not in body, body

    @override_settings(SITE_ORIGIN="https://staging.example")
    def test_the_link_in_the_mail_names_the_configured_origin(self) -> None:
        # the link was a hard-coded production host, so a staging deployment mailed its users a
        # link to somebody else's task on the production server
        from atlasserver.taskrunner import main as taskrunner_main

        finishing = self.make_batch_task(finished=True)

        taskrunner_main.send_email_if_needed(task=finishing, logfunc=lambda _msg: None)

        body = str(django_mail.outbox[0].body)
        assert finishing.public_url() in body, body
        assert finishing.public_url().startswith("https://staging.example/"), finishing.public_url()
        assert "fallingstar-data.com" not in body, body

    def test_send_failure_does_not_propagate(self) -> None:
        # an exception here used to kill the worker before finishtimestamp was written,
        # so the task was re-dispatched and the remote job re-run forever
        from atlasserver.taskrunner import main as taskrunner_main

        finishing = self.make_batch_task(finished=True)
        logged: list[str] = []

        with mock.patch(
            "atlasserver.taskrunner.main.send_result_email",
            side_effect=smtplib.SMTPRecipientsRefused({"m@example.com": (550, b"nope")}),
        ):
            taskrunner_main.send_email_if_needed(task=finishing, logfunc=logged.append)

        assert any("could not send email" in line for line in logged), logged

    def test_a_transient_send_failure_leaves_the_batch_to_the_maintenance(self) -> None:
        # The marker of the batch is set before the send. The maintenance sends only the batches
        # with no marker, and thus the email of a batch with a kept marker never goes.
        errors: list[Exception] = [
            smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
            TimeoutError("timed out"),
            ConnectionRefusedError(61, "Connection refused"),
            smtplib.SMTPResponseException(421, b"Service not available"),
            smtplib.SMTPRecipientsRefused({"m@example.com": (450, b"Mailbox busy")}),
            # an error of the connection step, for example a refused login
            taskrunner_main.MailServerRefusal("(535, b'Authentication failed')"),
            # the daily limit of the mail account, in the reply to the recipient and to the message
            smtplib.SMTPRecipientsRefused({"m@example.com": (550, b"5.4.5 Daily user sending limit exceeded")}),
            smtplib.SMTPDataError(550, b"5.4.5 Daily user sending limit exceeded"),
        ]
        for error in errors:
            with self.subTest(error=repr(error)):
                Task.objects.all().delete()
                django_mail.outbox.clear()
                first = self.make_batch_task(finished=True)
                # a marker that a different call set: this call must not remove it
                earlier = self.make_batch_task(finished=True)
                Task.objects.filter(pk=earlier.pk).update(email_sent=True)
                finishing = self.make_batch_task(finished=True)
                logged: list[str] = []

                with mock.patch.object(taskrunner_main, "send_result_email", side_effect=error):
                    sent = taskrunner_main.send_email_if_needed(task=finishing, logfunc=logged.append)

                assert sent is False
                assert any("could not send email" in line for line in logged), logged
                marked = dict(Task.objects.values_list("pk", "email_sent"))
                assert marked == {first.pk: False, earlier.pk: True, finishing.pk: False}, marked

                assert taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None) == 1
                assert len(django_mail.outbox) == 1, "the maintenance did not send the email again"

    def test_an_attachment_that_went_does_not_stop_the_slot(self) -> None:
        # The file can go between the check and the attachment. The error then stopped the slot
        # process with the marker set, and the email never went.
        finishing = self.make_batch_task(finished=True)
        logged: list[str] = []

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir)),
            mock.patch.object(taskrunner_main.EmailMessage, "attach_file", side_effect=FileNotFoundError(2, "gone")),
        ):
            Path(tmpdir, taskrunner_main.jobfilename(finishing.id, ".txt")).write_text("###MJD uJy\n", encoding="utf-8")
            sent = taskrunner_main.send_email_if_needed(task=finishing, logfunc=logged.append)

        assert sent is False
        assert not django_mail.outbox
        assert any("could not send email" in line for line in logged), logged
        assert Task.objects.get(pk=finishing.pk).email_sent is False, "the maintenance does not try again"

    def test_a_permanent_refusal_is_not_sent_again(self) -> None:
        # each new try gets the same refusal, and the maintenance runs each hour
        for error in (
            smtplib.SMTPRecipientsRefused({"m@example.com": (550, b"No such user")}),
            smtplib.SMTPDataError(552, b"Message size exceeds the limit"),
            # smtplib gives the size with the sender address, and the mail server can refuse it there
            smtplib.SMTPSenderRefused(552, b"5.3.4 Message size exceeds the limit", "atlas@example.com"),
        ):
            with self.subTest(error=repr(error)):
                Task.objects.all().delete()
                finishing = self.make_batch_task(finished=True)
                logged: list[str] = []

                with mock.patch.object(taskrunner_main, "send_result_email", side_effect=error) as send:
                    taskrunner_main.send_email_if_needed(task=finishing, logfunc=logged.append)
                    taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)

                assert send.call_count == 1, send.call_count
                assert Task.objects.get(pk=finishing.pk).email_sent is True
                assert any("could not send email" in line for line in logged), logged

    def make_batches(self, count: int) -> None:
        """Make this number of finished batches, each of which waits for its email."""
        for index in range(count):
            task = self.make_batch_task(finished=True)
            Task.objects.filter(pk=task.pk).update(timestamp=self.stamp + dt.timedelta(minutes=index))

    def test_the_errors_of_the_send(self) -> None:
        # the maintenance blocks the main loop, and each try can upload 22 MB
        limit = b"5.4.5 Daily user sending limit exceeded"
        address = b"5.7.1 The address 192.5.4.5 is on a list"
        refused = smtplib.SMTPRecipientsRefused
        # (step, error, tries for three batches, whether the batches keep their marker)
        cases: list[tuple[str, Exception, int, bool]] = [
            # each error of the connection step concerns the server or the account
            ("open", smtplib.SMTPConnectError(554, b"No service"), 1, False),
            ("open", smtplib.SMTPConnectError(421, b"Busy"), 1, False),
            ("open", smtplib.SMTPHeloError(550, b"No"), 1, False),
            ("open", smtplib.SMTPResponseException(501, b"No STARTTLS"), 1, False),
            ("open", smtplib.SMTPNotSupportedError("STARTTLS extension not supported by server."), 1, False),
            ("open", smtplib.SMTPAuthenticationError(535, b"Authentication failed"), 1, False),
            ("open", smtplib.SMTPServerDisconnected("Connection unexpectedly closed: timed out"), 1, False),
            ("open", ConnectionRefusedError(61, "Connection refused"), 1, False),
            ("open", TimeoutError("timed out"), 1, False),
            ("open", socket.gaierror(8, "Name not known"), 1, False),
            # the replies to the send that concern the server or the account
            ("send_messages", smtplib.SMTPHeloError(550, b"No"), 1, False),
            ("send_messages", smtplib.SMTPSenderRefused(550, b"No such sender", "atlas@example.com"), 1, False),
            ("send_messages", refused({"m@example.com": (550, limit)}), 1, False),
            ("send_messages", smtplib.SMTPDataError(550, limit), 1, False),
            # the errors of one email that get a new try
            ("send_messages", smtplib.SMTPServerDisconnected("Server not connected"), 3, False),
            ("send_messages", refused({"m@example.com": (450, b"Mailbox busy")}), 3, False),
            ("send_messages", smtplib.SMTPDataError(451, b"Try later"), 3, False),
            # the permanent refusals of one email
            ("send_messages", refused({"m@example.com": (550, b"No such user")}), 3, True),
            ("send_messages", smtplib.SMTPSenderRefused(552, b"Too large", "atlas@example.com"), 3, True),
            ("send_messages", smtplib.SMTPDataError(552, b"Too large"), 3, True),
            ("send_messages", smtplib.SMTPDataError(550, address), 3, True),
        ]
        for step, error, tries, keepsmarker in cases:
            with self.subTest(step=step, error=repr(error)):
                Task.objects.all().delete()
                self.make_batches(3)
                with mock.patch(f"django.core.mail.backends.locmem.EmailBackend.{step}", side_effect=error) as call:
                    assert taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None) == 0

                assert call.call_count == tries, call.call_count
                assert Task.objects.filter(email_sent=True).count() == (3 if keepsmarker else 0)

    def test_an_error_of_the_database_does_not_replace_the_stop(self) -> None:
        self.make_batches(1)
        update = models.QuerySet.update

        def failing_update(queryset: models.QuerySet, **kwargs: t.Any) -> int:
            if kwargs == {"email_sent": False}:
                raise OperationalError(2006, "Server has gone away")
            return update(queryset, **kwargs)

        with (
            mock.patch.object(taskrunner_main, "send_result_email", side_effect=SystemExit(0)),
            mock.patch.object(models.QuerySet, "update", failing_update),
            self.assertRaises(SystemExit),  # noqa: PT027
        ):
            taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)

    def test_an_email_that_was_off_before_the_attempt_does_not_stop_the_batch(self) -> None:
        first = self.make_batch_task(finished=True)
        last = self.make_batch_task(finished=True)
        Task.objects.filter(pk=last.pk).update(send_email=False)

        # the slot reads the task after the user turned the email off
        taskrunner_main.notify_finished(task=Task.objects.get(pk=last.pk), logfunc=lambda _msg: None)

        assert len(django_mail.outbox) == 1
        assert f"Task {first.id}:" in str(django_mail.outbox[0].body)

    def test_a_stop_during_the_send_keeps_the_email(self) -> None:
        # the signal handler of the main process raises SystemExit
        self.make_batches(1)
        with mock.patch.object(taskrunner_main, "send_result_email", side_effect=SystemExit(0)):
            try:
                taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None)
            except SystemExit:
                stopped = True
            else:
                stopped = False

        assert stopped
        assert taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None) == 1

    def test_the_last_task_with_its_email_off_sends_the_email_of_the_others(self) -> None:
        first = self.make_batch_task(finished=True)
        last = self.make_batch_task(finished=True)
        Task.objects.filter(pk=last.pk).update(send_email=False)

        taskrunner_main.notify_finished(task=last, logfunc=lambda _msg: None)

        assert len(django_mail.outbox) == 1
        body = str(django_mail.outbox[0].body)
        assert f"Task {first.id}:" in body, body
        assert f"Task {last.id}:" not in body, body

        # no task of the batch requests an email
        Task.objects.update(send_email=False, email_sent=False)
        taskrunner_main.notify_finished(task=last, logfunc=lambda _msg: None)
        assert len(django_mail.outbox) == 1

    def test_the_email_shows_the_error_of_a_task(self) -> None:
        task = self.make_batch_task(finished=True)
        Task.objects.filter(pk=task.pk).update(error_msg="No data returned")

        assert taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None) == 1

        assert "error: No data returned" in str(django_mail.outbox[0].body)

    def test_an_api_task_of_the_same_second_is_not_in_the_batch(self) -> None:
        # an API task gets no email, so a web batch must not wait for it
        finishing = self.make_batch_task(finished=True)
        apitask = self.make_batch_task(finished=False)
        Task.objects.filter(pk=apitask.pk).update(from_api=True)

        assert taskrunner_main.send_pending_batch_emails(logfunc=lambda _msg: None) == 1
        Task.objects.filter(pk=finishing.pk).update(email_sent=False)
        assert taskrunner_main.send_email_if_needed(task=finishing, logfunc=lambda _msg: None)

        for message in django_mail.outbox:
            assert f"Task {finishing.id}:" in str(message.body)
            assert f"Task {apitask.id}:" not in str(message.body)

    def test_the_email_goes_to_the_address_at_the_finish(self) -> None:
        finishing = self.make_batch_task(finished=True)
        User.objects.filter(pk=self.user.pk).update(email="new@example.com")

        taskrunner_main.notify_finished(task=finishing, logfunc=lambda _msg: None)

        assert [message.to for message in django_mail.outbox] == [["new@example.com"]]

    def test_the_email_does_not_list_a_task_that_its_user_deleted(self) -> None:
        # a deleted finished task stays as an archived row, with its comment and a link to a page
        # that does not show it
        from atlasserver.taskrunner import main as taskrunner_main

        deleted = Task.objects.create(
            user=self.user,
            ra=3.0,
            dec=4.0,
            timestamp=self.stamp,
            send_email=True,
            finishtimestamp=timezone.now(),
            comment="secret note",
        )
        deleted.delete()
        assert Task.objects.get(pk=deleted.pk).is_archived
        finishing = self.make_batch_task(finished=True)
        logged: list[str] = []

        taskrunner_main.send_email_if_needed(task=finishing, logfunc=logged.append)

        body = str(django_mail.outbox[0].body)
        assert f"Task {finishing.id}:" in body, body
        assert f"Task {deleted.id}:" not in body, body
        assert "secret note" not in body, body
        assert "containing 1 tasks" in " ".join(logged), logged


class LogoutTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="leaver", email="l@example.com", password="pw12345678")

    def test_logout_link_is_a_post_form(self) -> None:
        # Django's LogoutView has only accepted POST since 5.0, so a plain link returns HTTP 405
        self.client.force_login(self.user)
        body = self.client.get(reverse("task-list"), HTTP_ACCEPT="text/html").content.decode()

        assert 'action="/logout/" method="post"' in body, "the log out control must be a POST form"
        assert self.client.get(reverse("logout")).status_code == 405

    def test_logout_returns_to_the_index_page(self) -> None:
        # a "next" field would win over LOGOUT_REDIRECT_URL and bounce the anonymous user to a login form
        self.client.force_login(self.user)

        response = self.client.post(reverse("logout"), follow=True)

        assert response.redirect_chain == [(reverse("index"), 302)], response.redirect_chain
        assert not response.wsgi_request.user.is_authenticated


class ApiGuideTests(TestCase):
    def test_documented_code_blocks_are_valid_python(self) -> None:
        # users copy these snippets straight out of the page
        import ast
        import html as htmlmodule
        import re

        page = Path(settings.BASE_DIR, "atlasserver/forcephot/templates/apiguide.html").read_text(encoding="utf-8")
        # <pre[^>]*>, because the blocks carry a class that copycode.js and main.css key off
        blocks = re.findall(r"<pre[^>]*><code>(.*?)</code></pre>", page, flags=re.DOTALL)
        assert blocks, "no code blocks found in the API guide"

        for index, block in enumerate(blocks):
            source = htmlmodule.unescape(block)
            try:
                ast.parse(source)
            except SyntaxError as exc:
                msg = f"API guide code block {index} does not parse: {exc}"
                raise AssertionError(msg) from exc

    def test_the_documented_download_keeps_the_task_until_the_result_is_saved(self) -> None:
        # a delete after a failed download removes the only copy of the result
        import html as htmlmodule
        import re

        page = Path(settings.BASE_DIR, "atlasserver/forcephot/templates/apiguide.html").read_text(encoding="utf-8")
        blocks = [
            htmlmodule.unescape(block)
            for block in re.findall(r"<pre[^>]*><code>(.*?)</code></pre>", page, flags=re.DOTALL)
        ]
        downloads = [block for block in blocks if "s.delete(task_url" in block]
        assert len(downloads) == 1, downloads

        block = downloads[0]
        assert "['error_msg']" in block, "the example does not stop for a task that failed"
        deleteat = block.index("s.delete(task_url")
        assert block.index("raise_for_status()") < deleteat, "the delete is not after the download check"
        assert block.index("f.write(textdata)") < deleteat, "the delete is not after the result is saved"

    @staticmethod
    def example_sources() -> dict[str, str]:
        """Return the two API examples: the script in static/ and the code blocks of the guide.

        The blocks of the guide run as one script, from the imports to the download.
        """
        import html as htmlmodule

        page = Path(settings.BASE_DIR, "atlasserver/forcephot/templates/apiguide.html").read_text(encoding="utf-8")
        blocks = [
            htmlmodule.unescape(block)
            for block in re.findall(r"<pre[^>]*><code>(.*?)</code></pre>", page, flags=re.DOTALL)
        ]
        lastblock = next(index for index, block in enumerate(blocks) if "s.delete(task_url" in block)
        return {
            "apiexample.py": Path(settings.BASE_DIR, "static/apiexample.py").read_text(encoding="utf-8"),
            "apiguide.html": "\n".join(blocks[: lastblock + 1]),
        }

    @staticmethod
    def run_example(source: str, responses: dict[str, list[t.Any]]) -> tuple[t.Any, list[float], int]:
        """Run an API example against a fake requests module.

        `responses` gives the answers to each HTTP method in order. The last answer repeats.
        Return the exit status (0 for a normal end), the sleep times, and the number of requests.
        """
        import types

        calls = dict.fromkeys(responses, 0)

        def respond(method: str) -> t.Any:
            answers = responses[method]
            answer = answers[min(calls[method], len(answers) - 1)]
            calls[method] += 1
            return answer

        class Session:
            def __enter__(self) -> t.Self:
                return self

            def __exit__(self, *args: object) -> None:
                pass

            def post(self, *_args: object, **_kwargs: object) -> t.Any:
                return respond("POST")

            def get(self, *_args: object, **_kwargs: object) -> t.Any:
                return respond("GET")

            def delete(self, *_args: object, **_kwargs: object) -> t.Any:
                return respond("DELETE")

        fakerequests = types.ModuleType("requests")
        fakerequests.__dict__.update(Session=Session, post=lambda *_args, **_kwargs: respond("POST"))

        sleeps: list[float] = []
        status: t.Any = 0
        # Only the entry of requests changes. mock.patch.dict(sys.modules) also removes the
        # modules that the example imports, and numpy cannot load a second time in one process.
        realrequests = sys.modules.get("requests")
        sys.modules["requests"] = fakerequests
        try:
            with (
                tempfile.TemporaryDirectory() as workdir,
                contextlib.chdir(workdir),
                contextlib.redirect_stdout(io.StringIO()),
                mock.patch.dict(os.environ),
                mock.patch("time.sleep", side_effect=sleeps.append),
            ):
                # with no stored token, the script logs in first, as the guide does
                os.environ.pop("ATLASFORCED_SECRET_KEY", None)
                try:
                    exec(compile(source, "example", "exec"), {"__name__": "__main__"})  # noqa: S102
                except SystemExit as exc:
                    status = exc.code
        finally:
            if realrequests is None:
                del sys.modules["requests"]
            else:
                sys.modules["requests"] = realrequests
        return status, sleeps, sum(calls.values())

    @staticmethod
    def fake_response(status: int, body: t.Any = None, headers: dict[str, str] | None = None) -> t.Any:
        import types

        def raise_for_status() -> None:
            if status >= 400:
                msg = f"HTTP {status}"
                raise RuntimeError(msg)

        return types.SimpleNamespace(
            status_code=status,
            headers=headers or {},
            text=body if isinstance(body, str) else json.dumps(body),
            json=lambda: body,
            raise_for_status=raise_for_status,
        )

    def example_responses(self, polls: list[t.Any]) -> dict[str, list[t.Any]]:
        """Answer a login, a submission, the given polls, then a finished task and its result."""
        taskbody = {"id": 5, "timestamp": "2026-01-01T00:00:00Z", "starttimestamp": None}
        taskbody |= {"finishtimestamp": None, "error_msg": None, "result_url": None}
        finished = taskbody | {
            "starttimestamp": "2026-01-01T00:01:00Z",
            "finishtimestamp": "2026-01-01T00:02:00Z",
            "result_url": "https://example.com/result.txt",
        }
        return {
            "POST": [
                self.fake_response(200, {"token": "secrettoken"}),
                self.fake_response(201, {"url": "https://example.com/queue/5/"}),
            ],
            "GET": [
                *polls,
                self.fake_response(200, finished),
                self.fake_response(200, "###MJD m\n59000.0 18.0\n"),
            ],
            "DELETE": [self.fake_response(204, "")],
        }

    def test_the_examples_wait_and_poll_again_after_a_throttle_or_a_server_error(self) -> None:
        throttled = self.fake_response(429, {"detail": "Request was throttled."}, {"Retry-After": "7"})
        servererror = self.fake_response(503, "<html>Service Unavailable</html>")

        for name, source in self.example_sources().items():
            with self.subTest(example=name):
                status, sleeps, _ = self.run_example(source, self.example_responses([throttled, servererror]))

                assert status == 0, f"the example stopped with status {status!r}"
                assert 7 in sleeps, "the example did not wait for the time that Retry-After gives"

    def test_the_examples_give_up_after_many_server_errors_in_a_row(self) -> None:
        servererror = self.fake_response(500, "<html>Server Error</html>")
        responses = self.example_responses([])
        responses["GET"] = [servererror]

        for name, source in self.example_sources().items():
            with self.subTest(example=name):
                status, _, requestcount = self.run_example(source, responses)

                assert status == 1, f"the example stopped with status {status!r}"
                assert requestcount < 100, "the example did not give up"

    def test_the_examples_exit_with_an_error_status_on_an_error(self) -> None:
        refused = self.fake_response(400, {"detail": "Bad request."})
        notfound = self.fake_response(404, {"detail": "Not found."})
        loggedin = self.fake_response(200, {"token": "secrettoken"})

        for name, source in self.example_sources().items():
            for error, postanswers in (("login", [refused]), ("submit", [loggedin, refused])):
                responses = self.example_responses([])
                responses["POST"] = postanswers
                with self.subTest(example=name, error=error):
                    status, _, _ = self.run_example(source, responses)
                    assert status == 1, f"the example stopped with status {status!r}"

            with self.subTest(example=name, error="poll"):
                status, _, _ = self.run_example(source, self.example_responses([notfound]))
                assert status == 1, f"the example stopped with status {status!r}"


class ContentNegotiationTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="apiclient", email="a@example.com", password=None)
        self.client.force_login(self.user)

    def test_wildcard_accept_gets_json(self) -> None:
        # a script that sets no Accept header sends */*, and used to receive an HTML page
        response = self.client.get(reverse("task-list"), HTTP_ACCEPT="*/*")
        assert response.status_code == 200
        assert response["Content-Type"].startswith("application/json"), response["Content-Type"]

    def test_wildcard_accept_keeps_validation_errors(self) -> None:
        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": "notanumber", "dec": 11}),
            content_type="application/json",
            HTTP_ACCEPT="*/*",
        )
        assert response.status_code == 400
        assert "ra" in response.json(), response.content

    def test_browser_still_gets_html(self) -> None:
        response = self.client.get(
            reverse("task-list"),
            HTTP_ACCEPT="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        )
        assert response.status_code == 200
        assert response["Content-Type"].startswith("text/html"), response["Content-Type"]


class AllowedHostsTests(TestCase):
    def test_unknown_host_is_rejected(self) -> None:
        # django.contrib.sites is not installed, so the password reset email takes its domain from
        # the Host header: accepting any host hands an attacker the reset link
        User.objects.create_user(username="victim", email="victim@example.com", password="pw12345678")

        # Django logs a rejected Host with a traceback, through a logger of its own; captured for
        # the same reason as the failed sends above
        with self.assertLogs("django.security.DisallowedHost", level="ERROR"):
            response = self.client.post(
                reverse("password_reset"), {"email": "victim@example.com"}, HTTP_HOST="evil.example.com"
            )

        assert response.status_code == 400, response.status_code
        assert not django_mail.outbox


class PasswordResetLinkOriginTests(TestCase):
    """The mailed reset link must name SITE_ORIGIN, not the Host header.

    django.contrib.sites is not installed, so Django builds the link from the request. Restricting
    ALLOWED_HOSTS is not enough on its own: it legitimately holds wildcard entries, so a host that
    passes validation is not necessarily one this site is served from. Anyone who can serve a
    subdomain of qub.ac.uk could otherwise have this mail a victim a valid link to their own
    server, which discloses the token when the victim opens it.

    verification.absolute_url applies this rule to the mail the project sends itself. The reset
    mail is the one Django owns, and it was left out.
    """

    def setUp(self) -> None:
        User.objects.create_user(username="victim3", email="victim3@example.com", password="pw12345678")
        django_mail.outbox.clear()
        # the one-mail-per-address interval of the reset view; both tests mail the same address
        caches["throttle"].clear()

    @override_settings(SITE_ORIGIN="https://fallingstar-data.com")
    def test_a_wildcard_host_does_not_reach_the_link(self) -> None:
        # .qub.ac.uk is in ALLOWED_HOSTS, so Django accepts this host and only the pinned origin
        # keeps it out of the mail
        response = self.client.post(
            reverse("password_reset"), {"email": "victim3@example.com"}, HTTP_HOST="takeover.qub.ac.uk"
        )

        assert response.status_code == 302, response.status_code
        body = str(django_mail.outbox[0].body)
        assert "https://fallingstar-data.com/" in body, body
        assert "takeover.qub.ac.uk" not in body, body

    @override_settings(SITE_ORIGIN="")
    def test_an_unset_origin_falls_back_to_the_request(self) -> None:
        # what development and the tests want; settings.py makes the variable mandatory when DEBUG
        # is off. Set explicitly, because CI exports ATLASSERVER_SITE_ORIGIN for its deploy check.
        response = self.client.post(
            reverse("password_reset"), {"email": "victim3@example.com"}, HTTP_HOST="fallingstar-data.com"
        )

        assert response.status_code == 302, response.status_code
        assert "fallingstar-data.com" in str(django_mail.outbox[0].body)


@override_settings(DEBUG=False)
class BrokenLinkEmailTests(TestCase):
    """A 404 must never mail the managers, whatever the referrer.

    DEBUG is forced off because that is the only mode in which BrokenLinkEmailsMiddleware would
    send anything, so with DEBUG on these would pass even if it were installed again.
    """

    def test_internal_referer_is_not_reported(self) -> None:
        # a link to a result the retention sweep has since deleted, which is not an admin's problem
        response = self.client.get("/queue/999999/data.txt", HTTP_REFERER="http://testserver/queue/")

        assert response.status_code == 404, response.status_code
        assert not django_mail.outbox, django_mail.outbox[0].subject


class AddressIsPublicTests(SimpleTestCase):
    """The callback sender and the GeoIP lookup share this definition of a public address."""

    def test_public_unicast_addresses_are_public(self) -> None:
        for address in ("93.184.216.34", "2606:2800:220:1:248:1893:25c8:1946"):
            assert netaddr.address_is_public(address), address

    def test_other_addresses_are_not_public(self) -> None:
        for address in (
            "10.0.0.1",
            "192.168.1.1",
            "127.0.0.1",
            "::1",
            "169.254.169.254",
            "fe80::1",
            "0.0.0.0",  # noqa: S104 (an address under test, not one to bind)
            "::",
            "224.0.0.1",
            "239.1.1.1",
            "ff02::1",
            "ff0e::1",
        ):
            assert not netaddr.address_is_public(address), address


class CallbackUrlResolutionTests(TestCase):
    """The resolution of the caller's hostname blocks a request thread, so it has to be bounded.

    socket.getaddrinfo takes no timeout of its own, and one submission validates the same URL once
    per row and then once more per row: a radeclist copies callback_url into every row,
    splitradeclist validates each row, and views.create validates the whole list again. Answered
    once per request, that is one lookup for a 100-line request rather than 200, on a site with
    four single-threaded workers.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="cbcost", email="cbc@example.com", password=None)

    def test_a_multi_target_submission_resolves_the_name_once(self) -> None:
        self.client.force_login(self.user)
        radeclist = "\n".join(f"{ra}.0 2.0" for ra in range(1, 21))

        with mock.patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]
        ) as resolve:
            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"radeclist": radeclist, "callback_url": "https://example.com/hook"}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 201, response.content
        assert Task.objects.filter(user_id=self.user.pk).count() == 20
        assert resolve.call_count == 1, f"{resolve.call_count} lookups for one submission"

    def test_a_resolver_that_never_answers_does_not_hold_the_request(self) -> None:
        def never_answers(*args: t.Any, **kwargs: t.Any) -> t.Any:
            time.sleep(5)
            msg = "the caller should have given up long before this"
            raise AssertionError(msg)

        with (
            mock.patch("socket.getaddrinfo", side_effect=never_answers),
            mock.patch.object(webhooks, "CALLBACK_RESOLVE_TIMEOUT_SECONDS", 0.1),
        ):
            started = time.monotonic()
            try:
                validate_callback_url("https://slow.example.com/hook")
            except CallbackUrlError:
                elapsed = time.monotonic() - started
            else:
                msg = "a resolver that never answers was allowed through"
                raise AssertionError(msg)

        assert elapsed < 2.0, f"the request waited {elapsed:.1f}s on the resolver"

    def test_a_fault_of_this_server_is_not_reported_as_a_bad_address(self) -> None:
        # getaddrinfo raises a plain OSError when the process is out of file descriptors. Reporting
        # that as "your hostname could not be resolved" rejects a perfectly good webhook with a 400
        # and tells the operators nothing, so anything that is not about the address propagates.
        with mock.patch("socket.getaddrinfo", side_effect=OSError(24, "Too many open files")):
            try:
                validate_callback_url("https://example.com/hook")
            except CallbackUrlError as ex:
                msg = f"a server fault was reported to the caller as a bad address: {ex}"
                raise AssertionError(msg) from ex
            except OSError:
                pass

    def test_an_answer_lives_only_within_its_request(self) -> None:
        # the check made before the request is sent is the one that has to notice a name that has
        # moved since the task was submitted, so it must never be served from a submission's answer,
        # and one submission must not inherit the answer of another
        url = "https://example.com/hook"
        public = [(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]

        with mock.patch("socket.getaddrinfo", return_value=public) as resolve:
            with webhooks.callback_urls_validated_once():
                validate_callback_url(url)
                validate_callback_url(url)
            assert resolve.call_count == 1, "a repeat within one submission was resolved again"

            validate_callback_url(url)
            assert resolve.call_count == 2, "the send path took a submission's answer"
            validate_callback_url(url)
            assert resolve.call_count == 3, "the send path remembered its own answer"

            with webhooks.callback_urls_validated_once():
                validate_callback_url(url)
            assert resolve.call_count == 4, "a second submission inherited the first one's answer"

    def test_a_refused_url_is_not_remembered_as_validated(self) -> None:
        # only a URL that passed every check is answered from; a private address that was refused
        # once must be refused again by the next row
        private = [(socket.AF_INET, None, None, "", ("10.0.0.5", 443))]

        with (
            override_settings(DEBUG=False),
            mock.patch("socket.getaddrinfo", return_value=private),
            webhooks.callback_urls_validated_once(),
        ):
            for _ in range(2):
                try:
                    validate_callback_url("https://internal.example.com/hook")
                except CallbackUrlError:
                    continue
                msg = "a refused URL was answered from its earlier refusal"
                raise AssertionError(msg)

    def test_abandoned_resolver_threads_are_bounded(self) -> None:
        # a resolver that never answers leaves its thread behind; a caller who names such a host on
        # every submission must not be able to grow one thread per attempt
        release = threading.Event()

        def stuck(*args: t.Any, **kwargs: t.Any) -> t.Any:
            release.wait(5)
            return []

        with (
            mock.patch("socket.getaddrinfo", side_effect=stuck) as resolve,
            mock.patch.object(webhooks, "CALLBACK_RESOLVE_TIMEOUT_SECONDS", 0.1),
            mock.patch.object(webhooks, "_resolver_slots", threading.BoundedSemaphore(1)),
        ):
            try:
                for _ in range(3):
                    try:
                        validate_callback_url("https://slow.example.com/hook")
                    except CallbackUrlError:
                        continue
                    msg = "a stuck resolver was allowed through"
                    raise AssertionError(msg)
            finally:
                release.set()

        assert resolve.call_count == 1, f"{resolve.call_count} resolver threads for one stuck host"

    def submit_with_callback(self) -> t.Any:
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0, "callback_url": "https://slow.example.com/hook"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_a_user_whose_resolves_time_out_is_refused_without_a_resolve(self) -> None:
        # Each timeout holds a web worker. One account must not hold all the workers.
        self.client.force_login(self.user)
        caches["throttle"].clear()
        self.addCleanup(caches["throttle"].clear)
        release = threading.Event()

        def stuck(*args: t.Any, **kwargs: t.Any) -> t.Any:
            release.wait(5)
            return []

        with (
            mock.patch("socket.getaddrinfo", side_effect=stuck) as resolve,
            mock.patch.object(webhooks, "CALLBACK_RESOLVE_TIMEOUT_SECONDS", 0.1),
            mock.patch.object(webhooks, "_resolver_slots", threading.BoundedSemaphore(8)),
        ):
            try:
                for _ in range(webhooks.CALLBACK_RESOLVE_TIMEOUT_LIMIT):
                    timedout = self.submit_with_callback()
                    assert timedout.status_code == 400, timedout.content
                    assert "could not be resolved within" in timedout.content.decode(), timedout.content
                resolves = resolve.call_count

                refused = self.submit_with_callback()
            finally:
                release.set()

        assert resolves == webhooks.CALLBACK_RESOLVE_TIMEOUT_LIMIT, resolves
        assert refused.status_code == 400, refused.content
        assert "too many callback URLs" in refused.content.decode(), refused.content
        assert resolve.call_count == resolves, "a user over the budget started a resolve"
        assert not Task.objects.filter(user=self.user).exists()

    def test_full_resolver_slots_refuse_at_once_and_spend_no_budget(self) -> None:
        # The threads of other users can hold the slots, so this refusal is not a timeout of this user.
        self.client.force_login(self.user)
        caches["throttle"].clear()
        self.addCleanup(caches["throttle"].clear)
        slots = threading.BoundedSemaphore(1)
        slots.acquire()

        with (
            mock.patch("socket.getaddrinfo") as resolve,
            mock.patch.object(webhooks, "_resolver_slots", slots),
        ):
            started = time.monotonic()
            responses = [self.submit_with_callback() for _ in range(webhooks.CALLBACK_RESOLVE_TIMEOUT_LIMIT + 1)]
            elapsed = time.monotonic() - started

        assert elapsed < 1.0, f"{len(responses)} refusals took {elapsed:.1f}s"
        for response in responses:
            assert response.status_code == 400, response.content
            assert "could not be resolved within" in response.content.decode(), response.content
        resolve.assert_not_called()


@override_settings(DEBUG=False)
class CallbackUrlValidationTests(TestCase):
    """The callback URL is user-supplied and the server fetches it, so this is an SSRF boundary.

    DEBUG is forced off because the validator deliberately relaxes both the scheme and the address
    checks in development, where the callback target is usually on the developer's own machine.
    """

    def assert_rejected(self, url: str) -> None:
        try:
            validate_callback_url(url)
        except CallbackUrlError:
            return
        msg = f"callback_url should have been rejected: {url!r}"
        raise AssertionError(msg)

    def test_public_https_url_is_accepted(self) -> None:
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]):
            assert validate_callback_url("https://example.com/hook") == "https://example.com/hook"

    def test_plain_http_is_rejected(self) -> None:
        self.assert_rejected("http://example.com/hook")

    def test_a_url_with_other_than_ascii_characters_is_rejected(self) -> None:
        # http.client writes the request line in ASCII. A host name has an xn-- form for the client.
        with mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]):
            for url in ("https://example.com/h\u00f6\u00f6k", "https://ex\u00e4mple.com/hook"):
                self.assert_rejected(url)
            assert validate_callback_url("https://example.com/h%C3%B6k")
            assert validate_callback_url("https://xn--mller-kva.example/hook")

    def test_non_http_schemes_are_rejected(self) -> None:
        for url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://example.com/", "javascript:alert(1)"):
            self.assert_rejected(url)

    def test_embedded_credentials_are_rejected(self) -> None:
        self.assert_rejected("https://user:password@example.com/hook")

    def test_loopback_is_rejected(self) -> None:
        for host in ("localhost", "127.0.0.1", "[::1]"):
            self.assert_rejected(f"https://{host}/hook")

    def test_private_addresses_are_rejected(self) -> None:
        # the classic SSRF targets: internal services and the cloud instance metadata endpoint
        for address in ("10.0.0.5", "192.168.1.1", "172.16.0.1", "169.254.169.254"):
            self.assert_rejected(f"https://{address}/hook")

    def test_a_public_name_resolving_to_a_private_address_is_rejected(self) -> None:
        # the check is on the resolved address, not on the name
        with mock.patch(
            "socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("169.254.169.254", 443))]
        ):
            self.assert_rejected("https://sneaky.example.com/hook")

    def test_unresolvable_host_is_rejected(self) -> None:
        with mock.patch("socket.getaddrinfo", side_effect=socket.gaierror("nope")):
            self.assert_rejected("https://does-not-exist.example/hook")

    def test_an_invalid_port_is_rejected_rather_than_raised(self) -> None:
        # urlsplit resolves the port lazily and raises ValueError for one out of range, and
        # Django's URLValidator accepts it -- so without a guard this was a 500 and an admin
        # email rather than a message naming the field
        for url in ("https://example.com:99999/hook", "https://example.com:abc/hook"):
            with self.subTest(url=url):
                self.assert_rejected(url)

    def test_overlong_url_is_rejected(self) -> None:
        self.assert_rejected("https://example.com/" + "a" * 600)

    def test_empty_url_is_rejected(self) -> None:
        self.assert_rejected("")

    def test_the_api_rejects_a_bad_callback_url(self) -> None:
        user = User.objects.create_user(username="cb", email="cb@example.com", password=None)
        self.client.force_login(user)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0, "callback_url": "http://169.254.169.254/latest/meta-data/"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.content
        assert "callback_url" in response.json(), response.content
        assert not Task.objects.filter(user_id=user.pk).exists()


class CallbackSendingTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="cbsend", email="cbs@example.com", password=None)

    def make_task(self, **kwargs):
        return Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), from_api=True, **kwargs
        )

    def test_no_callback_url_sends_nothing(self) -> None:
        with mock.patch("urllib.request.OpenerDirector.open") as opener:
            assert send_task_callback(task=self.make_task(), logfunc=lambda _msg: None) is False
        opener.assert_not_called()

    def test_successful_callback_posts_the_task_result(self) -> None:
        task = self.make_task(callback_url="https://example.com/hook")
        response = mock.MagicMock()
        response.status = 200
        response.__enter__.return_value = response

        with (
            mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]),
            mock.patch("urllib.request.OpenerDirector.open", return_value=response) as opener,
        ):
            assert send_task_callback(task=task, logfunc=lambda _msg: None) is True

        request = opener.call_args.args[0]
        assert request.method == "POST"
        assert request.full_url == "https://example.com/hook"
        payload = json.loads(request.data)
        assert payload["task_id"] == task.id
        assert payload["success"] is True

    def test_a_failing_endpoint_does_not_raise(self) -> None:
        # the task is already finished and recorded by the time this runs, so a callback failure
        # must never propagate and take the worker down with it
        task = self.make_task(callback_url="https://example.com/hook")
        logged: list[str] = []

        with (
            mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=urllib.error.URLError("refused")),
        ):
            assert send_task_callback(task=task, logfunc=logged.append) is False

        assert any("failed" in line for line in logged), logged

    def test_a_url_that_became_private_is_not_fetched(self) -> None:
        # the URL passed validation at submission time, but DNS can change afterwards
        task = self.make_task(callback_url="https://example.com/hook")
        logged: list[str] = []

        with (
            mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("127.0.0.1", 443))]),
            mock.patch("urllib.request.OpenerDirector.open") as opener,
        ):
            assert send_task_callback(task=task, logfunc=logged.append) is False

        opener.assert_not_called()
        assert any("public address" in line for line in logged), logged

    def capture_callback_payload(self, task: Task) -> dict:
        """Run notify_finished() against a stubbed endpoint and return the JSON it posted."""
        captured: dict = {}

        def fake_open(request, timeout=None):
            captured["payload"] = json.loads(request.data)
            response = mock.MagicMock()
            response.status = 200
            response.__enter__.return_value = response
            return response

        with (
            mock.patch("socket.getaddrinfo", return_value=[(socket.AF_INET, None, None, "", ("93.184.216.34", 443))]),
            mock.patch("urllib.request.OpenerDirector.open", side_effect=fake_open),
        ):
            taskrunner_main.notify_finished(task=task, logfunc=lambda _msg: None)

        return captured["payload"]

    def test_a_change_of_the_url_during_the_run_has_an_effect(self) -> None:
        # the slot process read the task at the start of the attempt
        task = self.make_task(callback_url="https://example.com/old")
        for url in ("https://example.com/new", None):
            with self.subTest(url=url), mock.patch.object(taskrunner_main, "send_task_callback") as send:
                Task.objects.filter(pk=task.pk).update(callback_url=url)
                task.callback_url = "https://example.com/old"

                taskrunner_main.notify_finished(task=task, logfunc=lambda _msg: None)

                sent = [call.kwargs["task"].callback_url for call in send.call_args_list]
                assert sent == ([url] if url else []), sent

    def test_a_database_error_does_not_stop_the_callback(self) -> None:
        task = self.make_task(callback_url="https://example.com/old")
        with (
            mock.patch.object(taskrunner_main.Task.objects, "select_related", side_effect=OperationalError("gone")),
            mock.patch.object(taskrunner_main, "send_task_callback") as send,
        ):
            taskrunner_main.notify_finished(task=task, logfunc=lambda _msg: None)
        send.assert_called_once()

    def test_a_finished_task_reports_success_and_a_finish_time(self) -> None:
        # do_task() records the result with a queryset update, which leaves the in-memory instance
        # untouched. The callback is built from that instance, so until mark_finished() applied the
        # same values to it, every callback said finishtimestamp: null and success: true.
        task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, from_api=True, callback_url="https://example.com/hook"
        )

        taskrunner_main.mark_finished(task=task, error_msg=None)
        payload = self.capture_callback_payload(task)

        assert payload["success"] is True
        assert payload["error_msg"] is None
        assert payload["finishtimestamp"] is not None
        task.refresh_from_db()
        assert task.finishtimestamp is not None
        assert task.queuepos_relative is None

    def test_a_failed_task_reports_the_failure(self) -> None:
        task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, from_api=True, callback_url="https://example.com/hook"
        )

        taskrunner_main.mark_finished(task=task, error_msg="No data returned")
        payload = self.capture_callback_payload(task)

        assert payload["success"] is False, payload
        assert payload["error_msg"] == "No data returned"
        assert payload["finishtimestamp"] is not None
        assert Task.objects.get(id=task.id).error_msg == "No data returned"

    def test_notify_finished_still_emails_when_the_callback_fails(self) -> None:
        task = Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            finishtimestamp=timezone.now(),
            from_api=False,
            send_email=True,
            callback_url="https://example.com/hook",
        )
        django_mail.outbox.clear()

        with mock.patch("atlasserver.taskrunner.main.send_task_callback", side_effect=RuntimeError("boom")):
            taskrunner_main.notify_finished(task=task, logfunc=lambda _msg: None)

        assert len(django_mail.outbox) == 1, "an exploding callback must not suppress the result email"


class QueuePositionsEndpointTests(TestCase):
    """The cheap endpoint the queue page can poll instead of re-fetching the whole task list."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="qp", email="qp@example.com", password=None)
        self.other = User.objects.create_user(username="qpother", email="qp2@example.com", password=None)

    def test_requires_login(self) -> None:
        # a DRF view: an anonymous caller is refused, and not redirected to a login page that a
        # script cannot use
        response = self.client.get(reverse("queuepositions"))
        assert response.status_code in {401, 403}, response.status_code

    def test_a_token_authenticates_like_the_rest_of_the_api(self) -> None:
        # the API guide documents this endpoint for scripts, which send a token and no session
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, queuepos_relative=0)
        token = Token.objects.create(user=self.user)

        response = self.client.get(reverse("queuepositions"), HTTP_AUTHORIZATION=f"Token {token.key}")

        assert response.status_code == 200, response.content
        assert str(task.id) in response.json()["queuepositions"]

    def test_reports_positions_matching_the_task_list(self) -> None:
        # the other user's tasks are interleaved by the round robin, so this user's positions are
        # not simply 0..n and must agree with what the task list itself would report
        other_task = Task.objects.create(user=self.other, ra=1.0, dec=2.0)
        mine = [Task.objects.create(user=self.user, ra=1.0, dec=2.0) for _ in range(2)]
        calculate_queue_positions()
        self.client.force_login(self.user)

        data = self.client.get(reverse("queuepositions")).json()

        assert set(data["queuepositions"]) == {str(task.id) for task in mine}, data
        assert str(other_task.id) not in data["queuepositions"], "another user's task must not be reported"
        for task in mine:
            task.refresh_from_db()  # the positions were assigned after these instances were built
            assert data["queuepositions"][str(task.id)] == task.queuepos

    def test_reports_what_each_queued_task_is(self) -> None:
        # dispatch runs one task per user at a time, so the queue page waits through these in
        # series and needs to know which of them is a quarter of an hour and which is a minute
        fptask = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        imgtask = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=fptask)
        calculate_queue_positions()
        self.client.force_login(self.user)

        data = self.client.get(reverse("queuepositions")).json()

        assert data["queuedtypes"][str(fptask.id)] == "FP"
        assert data["queuedtypes"][str(imgtask.id)] == "IMGZIP"
        assert set(data["queuedtypes"]) == set(data["queuepositions"]), "every position needs its type"

    def test_finished_tasks_are_omitted(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        queued = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        calculate_queue_positions()
        self.client.force_login(self.user)

        data = self.client.get(reverse("queuepositions")).json()

        assert list(data["queuepositions"]) == [str(queued.id)]

    def test_a_renumbering_between_two_reads_gives_no_negative_position(self) -> None:
        """MariaDB reads each statement of a READ COMMITTED transaction from a new snapshot.

        A renumbering can thus commit after a read of the offset and before the read of the
        positions. The mock commits such a renumbering: the task moves in front of the old front.
        """
        mine = Task.objects.create(user=self.user, ra=1.0, dec=2.0, queuepos_relative=6)
        Task.objects.create(user=self.other, ra=1.0, dec=2.0, queuepos_relative=5)
        self.client.force_login(self.user)
        real_min = Task.min_queuepos_relative

        def renumber_after_the_read() -> int:
            offset = real_min()
            Task.objects.filter(id=mine.id).update(queuepos_relative=4)
            return offset

        with mock.patch.object(Task, "min_queuepos_relative", side_effect=renumber_after_the_read):
            data = self.client.get(reverse("queuepositions")).json()

        position = data["queuepositions"][str(mine.id)]
        assert position >= 0, data
        # the offset and the position come from one snapshot
        assert position + data["queueoffset"] == Task.objects.get(id=mine.id).queuepos_relative, data

    def test_a_front_that_is_newer_than_the_row_gives_position_zero(self) -> None:
        """The task list reads the front of the queue and the rows in two statements.

        A renumbering between them makes the front larger than the position of a row.
        """
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, queuepos_relative=4)

        assert task.queuepos_from(5) == 0
        assert task.queuepos_from(4) == 0
        assert task.queuepos_from(1) == 3

    def test_is_cheaper_than_the_task_list(self) -> None:
        for _ in range(6):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        calculate_queue_positions()
        self.client.force_login(self.user)

        with CaptureQueriesContext(connection) as positions:
            assert self.client.get(reverse("queuepositions")).status_code == 200
        with CaptureQueriesContext(connection) as tasklist:
            assert self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json").status_code == 200

        assert len(positions) < len(tasklist), (len(positions), len(tasklist))


class TaskRunnerStatusTests(TestCase):
    """The task runner and the view read STATUS_PATH through atlasserver.taskrunner.status.

    The view must not import atlasserver.taskrunner.main (which runs django.setup() and pulls in
    pandas), so patching the shared module is what makes one patch cover both sides.
    """

    def setUp(self) -> None:
        # the medians are cached for five minutes in a cache the per-test transaction rollback does
        # not touch, so without this a test that populates them decides what a later one sees
        caches["usagestats"].clear()
        taskqueue.clear_typical_runtime_memo()

    def status_response(self, **write_status_kwargs: t.Any) -> t.Any:
        """Have the runner write a status file, then read it back through the endpoint.

        Patching the shared `status` module is what makes one patch cover both sides; see the class
        docstring.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(numslots=runnerstatus.NUMSLOTS, **write_status_kwargs)
                return self.client.get(reverse("taskrunnerstatus"))

    def test_the_response_counts_the_tasks_of_the_signed_in_reader(self) -> None:
        """RenderInto shows the queue counts to a reader who waits on the queue.

        This field is how a page that is not the queue page knows it. The response is
        Cache-Control private, and thus no shared cache serves one reader the count of another.
        """
        user = User.objects.create_user(username="statuscount", email="sc@example.com", password=None)
        Task.objects.create(user=user, ra=1.0, dec=2.0)

        assert self.status_response(procs_taskids={}).json()["user_queued_task_count"] == 0, "anonymous"

        self.client.force_login(user)
        assert self.status_response(procs_taskids={}).json()["user_queued_task_count"] == 1

    def test_the_response_gives_the_usage_of_the_signed_in_reader(self) -> None:
        user = User.objects.create_user(username="statususage", email="su@example.com", password=None)
        FairShareQueueTests.add_usage(user, hours=2.5)
        # run time of one half-life ago counts half
        FairShareQueueTests.add_usage(user, hours=5, days_ago=taskqueue.USAGE_HALF_LIFE_DAYS)

        assert self.status_response(procs_taskids={}).json()["user_usage_hours"] is None, "anonymous"

        self.client.force_login(user)
        answer = self.status_response(procs_taskids={}).json()

        assert answer["user_usage_hours"] == 5.0, answer
        assert answer["usage_half_life_days"] == taskqueue.USAGE_HALF_LIFE_DAYS
        assert answer["max_user_slots"] == runnerstatus.MAX_USER_SLOTS

    def test_a_browser_with_the_current_version_gets_304_and_no_body(self) -> None:
        """The ETag names the write of the status file, and it holds for one write interval.

        A 304 comes before the medians and the count, and thus a revalidation costs no query and
        no cache read.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(numslots=runnerstatus.NUMSLOTS, procs_taskids={})

                first = self.client.get(reverse("taskrunnerstatus"))
                etag = first["ETag"]
                again = self.client.get(reverse("taskrunnerstatus"), HTTP_IF_NONE_MATCH=etag)

        assert first.status_code == 200
        assert etag.startswith('"')
        assert again.status_code == 304
        assert not again.content

    def test_a_different_reader_does_not_get_304_for_the_version_of_the_first_reader(self) -> None:
        # the body has the count of queued tasks and the usage of the reader
        readers = [
            User.objects.create_user(username=name, email=f"{name}@example.com", password=None)
            for name in ("etagfirst", "etagsecond")
        ]
        FairShareQueueTests.add_usage(readers[1], hours=2)
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(numslots=runnerstatus.NUMSLOTS, procs_taskids={})

                self.client.force_login(readers[0])
                etag = self.client.get(reverse("taskrunnerstatus"))["ETag"]
                self.client.force_login(readers[1])
                second = self.client.get(reverse("taskrunnerstatus"), HTTP_IF_NONE_MATCH=etag)

        assert second.status_code == 200, second.status_code
        assert second.json()["user_usage_hours"] == 2.0
        assert second["ETag"] != etag

    def test_an_outage_response_has_no_etag(self) -> None:
        # The tag is the write time of the file, which stands still while the runner is gone: a
        # browser holding it would revalidate into a 304 and go on showing the outage from cache.
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            response = self.client.get(reverse("taskrunnerstatus"))

        assert "ETag" not in response.headers

    def test_a_status_is_cacheable_for_one_write_interval(self) -> None:
        """Each page asks for this status at load, and thus several tabs ask several times.

        The interval is the time in which the task runner writes the file again. The header gives
        no stale-while-revalidate. runnerstatus.js asks again when a hidden tab becomes visible,
        and that reader must not get the answer from before the tab became hidden.
        """
        response = self.status_response(procs_taskids={})

        assert response.status_code == 200
        assert response["Cache-Control"] == "private, max-age=15"

    def test_an_outage_is_cacheable_too(self) -> None:
        # The same reason. In an outage each page of the site asks at the same time.
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            response = self.client.get(reverse("taskrunnerstatus"))

        assert "max-age=15" in response["Cache-Control"]
        assert "stale-while-revalidate" not in response["Cache-Control"]

    def test_fresh_status_file_reports_running(self) -> None:
        user = User.objects.create_user(username="statuser", email="st@example.com", password=None)
        Task.objects.create(user=user, ra=1.0, dec=2.0)

        response = self.status_response(procs_taskids={0: 42})

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["running"] is True
        assert body["stale"] is False
        assert body["slots_busy"] == 1
        assert body["running_taskids"] == [42]
        assert body["numslots"] == runnerstatus.NUMSLOTS
        assert body["maintenance"] is False
        assert body["queued_task_count"] == 1
        assert body["oldest_queued_task_time"] is not None

    def test_a_maintenance_snapshot_is_reported_as_such(self) -> None:
        # written by the sweep's heartbeat: the slot fields are frozen while the sweep blocks the
        # runner's loop, so the flag is what tells a reader not to trust them
        response = self.status_response(procs_taskids={0: 42}, maintenance=True)

        assert response.status_code == 200, response.content
        body = response.json()
        assert body["running"] is True
        assert body["maintenance"] is True

    def test_the_queue_figures_the_wait_estimate_needs(self) -> None:
        # distinct_queued_users bounds how fast the queue drains, since one user has a maximum
        # number of slots -- so it counts users, not their tasks
        user = User.objects.create_user(username="queuedone", email="q1@example.com", password=None)
        other = User.objects.create_user(username="queuedtwo", email="q2@example.com", password=None)
        inslot = User.objects.create_user(username="queuedthree", email="q3@example.com", password=None)
        retrying = User.objects.create_user(username="queuedfour", email="q4@example.com", password=None)
        for _ in range(3):
            Task.objects.create(user=user, ra=1.0, dec=2.0)
        Task.objects.create(user=other, ra=3.0, dec=4.0)
        running = Task.objects.create(user=inslot, ra=5.0, dec=6.0)
        failed = Task.objects.create(user=retrying, ra=7.0, dec=8.0)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(running)
            # the only task of this user waits for a new attempt, and thus the user fills no slot
            taskrunner_main.mark_started(failed)
            taskrunner_main.record_attempt_end(failed.pk, failed.user_id, 5.0)
        calculate_queue_positions(running_taskids={running.pk})

        body = self.status_response(procs_taskids={0: running.pk}).json()

        assert body["queued_task_count"] == 6
        assert body["distinct_queued_users"] == 3
        assert body["retry_wait_task_count"] == 1

    def test_the_queue_composition_the_wait_estimate_prices_passes_by(self) -> None:
        # dispatch orders one global queue across every request type, so a wait is priced by what
        # is actually ahead rather than by the type of the task doing the waiting
        user = User.objects.create_user(username="mixedqueue", email="mq@example.com", password=None)
        for _ in range(3):
            Task.objects.create(user=user, ra=1.0, dec=2.0)
        parent = Task.objects.create(user=user, ra=3.0, dec=4.0)
        Task.objects.create(user=user, ra=3.0, dec=4.0, request_type="IMGZIP", parent_task=parent)
        # A task in a slot counts. Two image requests wait for a new attempt after a failure:
        # they are in no pass, and they must not make the passes shorter or longer.
        running = Task.objects.create(user=user, ra=5.0, dec=6.0)
        failed = [
            Task.objects.create(user=user, ra=7.0, dec=8.0, request_type="IMGZIP", parent_task=parent) for _ in range(2)
        ]
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(running)
            for task in failed:
                taskrunner_main.mark_started(task)
                taskrunner_main.record_attempt_end(task.pk, task.user_id, 5.0)
        calculate_queue_positions(running_taskids={running.pk})

        body = self.status_response(procs_taskids={0: running.pk}).json()

        assert body["queued_by_request_type"] == {"FP": 5, "IMGZIP": 1}
        assert body["queued_task_count"] == 8, "the count of the status sentence has all unfinished tasks"

    def test_an_empty_queue_is_composed_of_nothing(self) -> None:
        body = self.status_response(procs_taskids={}).json()

        assert body["queued_by_request_type"] == {}

    def _finished_tasks(self, *runtimes: float) -> None:
        """Create one finished task per run time given, so the medians have something to report."""
        # one user for the whole test rather than one per call: auth_user.email carries a unique
        # index (migration 0005), so a second call with a fixed address is an IntegrityError
        user, _ = User.objects.get_or_create(username="ranbefore", defaults={"email": "rb@example.com"})
        finished = timezone.now() - dt.timedelta(minutes=5)
        for seconds in runtimes:
            Task.objects.create(
                user=user,
                ra=1.0,
                dec=2.0,
                timestamp=finished - dt.timedelta(seconds=seconds + 1),
                starttimestamp=finished - dt.timedelta(seconds=seconds),
                finishtimestamp=finished,
            )

    def test_typical_runtimes_ride_along_when_the_runner_is_alive(self) -> None:
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)

        body = self.status_response(procs_taskids={}).json()

        assert body["typical_runtime_seconds"]["FP"] == 30.0

    def test_a_stale_runner_offers_no_wait_estimate(self) -> None:
        """The queue page discards the figure when the runner is stale, so the view must not pay for it.

        The fixture matters: with no finished tasks the medians are empty anyway and the assertion
        would hold whether or not the short-circuit exists.
        """
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            stale_written = timezone.now() - dt.timedelta(hours=1)
            statuspath.write_text(json.dumps({"written": stale_written.isoformat(), "slots_busy": 0}), encoding="utf-8")

            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                response = self.client.get(reverse("taskrunnerstatus"))

        assert response.status_code == 200
        assert response.json()["stale"] is True
        assert response.json()["typical_runtime_seconds"] == {}

    def test_an_unreadable_status_file_still_answers_with_the_same_shape(self) -> None:
        # both failure branches carry the key, so a reader can subscript it without first working
        # out which kind of failure it got
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            statuspath.write_text("half a fi", encoding="utf-8")

            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                response = self.client.get(reverse("taskrunnerstatus"))

        assert response.json()["typical_runtime_seconds"] == {}

    def test_an_outage_is_answered_with_a_success_code(self) -> None:
        """An outage is an answer, and thus it must not be dressed as a failure to answer.

        The status code is about this endpoint, not about the runner it reports on. A 5xx body is
        the body an intermediary is free to replace with an error page of its own, and this site is
        behind a reverse proxy. runnerstatus.js cannot parse such a page, and a request it cannot
        read tells it nothing about the runner, so it draws no sentence and the box collapses: the
        outage renders as though nothing were wrong. The healthy path always answered 200, so this
        could only ever go wrong while the runner was down -- the one time the box has a job.

        Both outage branches are covered: a file that is readable but old, and no file at all.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            written = timezone.now() - dt.timedelta(hours=1)
            statuspath.write_text(json.dumps({"written": written.isoformat(), "slots_busy": 0}), encoding="utf-8")

            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                old = self.client.get(reverse("taskrunnerstatus"))

            with mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")):
                missing = self.client.get(reverse("taskrunnerstatus"))

        for description, response in (("stale file", old), ("no file", missing)):
            assert response.status_code == 200, f"{description}: {response.status_code}"
            assert response["Content-Type"] == "application/json", description
            # the state is in the body, which is where a caller reads it and where no intermediary
            # rewrites it
            assert response.json()["stale"] is True, description
            assert response.json()["running"] is False, description

    def test_unusable_status_files_report_stale_rather_than_raising(self) -> None:
        # this endpoint exists to say that the runner is in trouble, so it must not be the thing
        # that raises. Every one of these used to be a 500 (and an email to the admins).
        unusable = {
            "no written key": json.dumps({"pid": 1, "slots_busy": 0}),
            "naive written": json.dumps({"written": "2026-07-31T10:00:00"}),
            "unparseable written": json.dumps({"written": "the other day"}),
            "not an object": json.dumps([1, 2, 3]),
            "not json at all": "half a fi",
        }

        for description, contents in unusable.items():
            with tempfile.TemporaryDirectory() as tmpdir:
                statuspath = Path(tmpdir, "taskrunner_status.json")
                statuspath.write_text(contents, encoding="utf-8")

                with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                    response = self.client.get(reverse("taskrunnerstatus"))

            assert response.status_code == 200, f"{description}: {response.content!r}"
            assert response.json()["stale"] is True, description
            assert response.json()["running"] is False, description


class TypicalRuntimeTests(TestCase):
    """The median run times the queue page multiplies by the number of tasks ahead."""

    def setUp(self) -> None:
        # the figure is cached for five minutes, and the cache outlives one test within the process
        caches["usagestats"].clear()
        taskqueue.clear_typical_runtime_memo()
        self.user = User.objects.create_user(username="runtimeuser", email="rt@example.com", password=None)
        # how many tasks this test has made so far, which sets how long ago each one finished; see
        # _finished_task
        self.created = 0

    def _finished_task(self, runtime_seconds: float, request_type: str = "FP", **kwargs: t.Any) -> Task:
        """Create one finished task, more recent than the one before it.

        The finish times are staggered a second apart in creation order rather than all landing on
        `now`, so that a test relying on which completions are the most recent -- the sample limit
        is applied in that order -- states its intent by the order it creates them in. Milliseconds
        rather than seconds, so that a test creating thousands of tasks still lands them all in the
        past.
        """
        self.created += 1
        finished = timezone.now() - dt.timedelta(hours=1) + dt.timedelta(milliseconds=self.created)
        started = finished - dt.timedelta(seconds=runtime_seconds)
        return Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            request_type=request_type,
            # submitted before it started, which the default of `now` would not be: these tasks
            # finish in the past, so the default leaves every one of them with a wait of minus an
            # hour for anything that reads waittime()
            timestamp=started - dt.timedelta(seconds=1),
            starttimestamp=started,
            finishtimestamp=finished,
            **kwargs,
        )

    def _finished_tasks(self, *runtimes: float, request_type: str = "FP") -> None:
        """Create one finished task per run time given, so a test states only its own fixture."""
        for runtime_seconds in runtimes:
            self._finished_task(runtime_seconds, request_type=request_type)

    def test_the_median_is_reported_per_request_type(self) -> None:
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)
        self._finished_tasks(100.0, 200.0, 300.0, 400.0, 500.0, request_type="IMGZIP")

        typical = taskqueue.typical_runtime_seconds()

        assert typical["FP"] == 30.0
        assert typical["IMGZIP"] == 300.0

    def test_one_stuck_task_does_not_drag_every_estimate_up(self) -> None:
        """The reason this is a median and not the mean the stats page uses.

        A task may run for TASK_MAXTIME_SECONDS (four hours) before it is killed. Against a mean,
        one of those would add most of an hour to the figure shown to every waiting user; the
        median does not move.
        """
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 4 * 60 * 60)

        assert taskqueue.typical_runtime_seconds()["FP"] == 30.0

    def test_a_type_with_too_few_samples_is_omitted(self) -> None:
        # below the threshold nothing is reported for the type, and the queue page shows no
        # estimate at all rather than one drawn from two tasks
        self._finished_tasks(10.0, 20.0)

        assert "FP" not in taskqueue.typical_runtime_seconds()

    def test_no_finished_tasks_at_all_is_an_empty_answer(self) -> None:
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        assert taskqueue.typical_runtime_seconds() == {}

    def test_tasks_outside_the_window_are_not_counted(self) -> None:
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)

        # finished longer ago than TYPICAL_RUNTIME_WINDOW_HOURS, so out of scope however many
        # there are
        old = timezone.now() - dt.timedelta(hours=taskqueue.TYPICAL_RUNTIME_WINDOW_HOURS + 1)
        Task.objects.filter(user=self.user).update(finishtimestamp=old)

        assert taskqueue.typical_runtime_seconds() == {}

    def test_a_backlogged_queue_still_reports_its_completions(self) -> None:
        """The window is on completion, not submission.

        A queue backlogged for longer than the window has nothing finishing that was submitted
        inside it — which is exactly when a waiting user most wants the estimate.
        """
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)
        long_ago = timezone.now() - dt.timedelta(hours=taskqueue.TYPICAL_RUNTIME_WINDOW_HOURS + 5)
        Task.objects.filter(user=self.user).update(timestamp=long_ago)

        assert taskqueue.typical_runtime_seconds()["FP"] == 30.0

    def test_a_busy_type_does_not_crowd_out_a_quiet_one(self) -> None:
        """The sample limit is per request type, not shared across them.

        The IMGZIP tasks are created first, so they are the *oldest* completions: under one shared
        cap the newest TYPICAL_RUNTIME_SAMPLE_LIMIT rows are all FP and IMGZIP falls below the
        minimum. Created last they would sit at the front of a shared sample too, and the test
        would pass either way.
        """
        self._finished_tasks(100.0, 200.0, 300.0, 400.0, 500.0, request_type="IMGZIP")
        self._finished_tasks(*([10.0] * (taskqueue.TYPICAL_RUNTIME_SAMPLE_LIMIT + 50)))

        typical = taskqueue.typical_runtime_seconds()

        assert typical["FP"] == 10.0
        assert typical["IMGZIP"] == 300.0

    def test_an_unfinished_task_contributes_nothing(self) -> None:
        self._finished_tasks(10.0, 20.0, 30.0, 40.0, 50.0)
        # started but not finished: subtracting a null finishtimestamp would raise, so this is the
        # case the query's isnull filters exist for
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, starttimestamp=timezone.now())

        assert taskqueue.typical_runtime_seconds()["FP"] == 30.0


class TaskTimingSerializerTests(TestCase):
    """waittime and runtime, which the model has always computed and nothing ever showed."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="timinguser", email="tm@example.com", password="pw")
        self.client.force_login(self.user)

    def test_a_finished_task_reports_both(self) -> None:
        submitted = timezone.now() - dt.timedelta(seconds=170)
        task = Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            timestamp=submitted,
            starttimestamp=submitted + dt.timedelta(seconds=40),
            finishtimestamp=submitted + dt.timedelta(seconds=170),
        )

        body = self.client.get(reverse("task-detail", args=[task.id])).json()

        assert body["waittime"] == 40.0
        assert body["runtime"] == 130.0

    def test_an_unstarted_task_reports_null_rather_than_nan(self) -> None:
        """A float sentinel for "not applicable" cannot cross this boundary.

        NaN is not part of JSON: the renderer writes it as a bare `NaN` token, which JSON.parse
        rejects — so one queued task would fail the whole response in the browser rather than
        leaving a single field empty.
        """
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        response = self.client.get(reverse("task-detail", args=[task.id]))

        assert b"NaN" not in response.content, response.content
        body = response.json()
        assert body["waittime"] is None
        assert body["runtime"] is None

    def test_a_task_list_of_queued_tasks_is_still_parseable_json(self) -> None:
        # the list is what the queue page actually fetches, and one unparseable row takes the page
        # down rather than one field
        for _ in range(3):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        response = self.client.get(reverse("task-list"), {"format": "json"})

        assert response.status_code == 200
        assert b"NaN" not in response.content, response.content
        assert all(task["runtime"] is None for task in response.json()["results"])

    def test_neither_field_can_be_set_by_a_client(self) -> None:
        # both are derived from the timestamps the runner writes, so a submitted value must be
        # ignored rather than stored or echoed back
        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 1.0, "dec": 2.0, "waittime": 999.0, "runtime": 999.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 201, response.content
        created = response.json()
        assert created["waittime"] is None
        assert created["runtime"] is None
        assert Task.objects.get(id=created["id"]).starttimestamp is None


class TaskAttemptCountTests(TestCase):
    """The retries that leave a task unfinished and get it dispatched again."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="retryuser", email="ru@example.com", password=None)

    def test_each_attempt_is_counted_from_zero(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        for expected in (1, 2, 3):
            taskrunner_main.mark_started(task)
            task.refresh_from_db()
            assert task.attempt_count == expected

    def test_the_run_time_measures_the_attempt_that_produced_the_result(self) -> None:
        """Not the whole history of them; the count is what carries that. See mark_started."""
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        Task.objects.filter(pk=task.id).update(starttimestamp=timezone.now() - dt.timedelta(minutes=10))

        taskrunner_main.mark_started(task)
        taskrunner_main.mark_finished(task=task, error_msg=None)

        task.refresh_from_db()
        runtime = task.runtime()
        assert runtime is not None
        assert runtime < 60, "the run time should cover the last attempt, not the ten minutes before it"
        assert task.attempt_count == 1

    def test_the_instance_carries_the_attempt_as_well_as_the_row(self) -> None:
        # `task` is a copy read when the queue was scanned, and do_task logs model_to_dict(task)
        # straight after starting it -- so a database-only write leaves every task log reporting
        # the previous attempt's values
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        taskrunner_main.mark_started(task)

        assert task.starttimestamp is not None
        assert task.attempt_count == 1

    def test_the_count_reaches_the_api(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        taskrunner_main.mark_started(task)
        taskrunner_main.mark_started(task)
        self.client.force_login(self.user)

        body = self.client.get(reverse("task-detail", args=[task.id])).json()

        assert body["attempt_count"] == 2


def import_atlaswebserver() -> t.Any:
    """Import the CLI module with a project path its module body will accept.

    That body rejects a path containing a space, which a checkout may well have; the override
    exists for exactly that case and has to be in the environment before the first import.
    """
    os.environ.setdefault("ATLASSERVER_PATH", "/tmp/atlasserver-clitest")
    from atlasserver import atlaswebserver

    return atlaswebserver


class WebserverStartTests(SimpleTestCase):
    """A start empties the page cache, so that the new code builds every stats page itself."""

    def test_a_start_empties_the_page_cache(self) -> None:
        atlaswebserver = import_atlaswebserver()
        caches["usagestats"].set("page", "built by the earlier code")
        self.addCleanup(caches["usagestats"].clear)

        atlaswebserver.clear_page_cache()

        assert caches["usagestats"].get("page") is None

    def test_a_failed_setup_does_not_start_apache(self) -> None:
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=None),
            # start() changes the mode of the .env file there
            mock.patch.object(atlaswebserver, "ATLASSERVERPATH", Path(tempfile.mkdtemp())),
            mock.patch.object(atlaswebserver, "APACHEPATH", Path(tempfile.mkdtemp())),
            mock.patch.object(atlaswebserver, "run_command", return_value=1) as runcommand,
            mock.patch.object(atlaswebserver, "clear_page_cache"),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            try:
                atlaswebserver.start()
            except SystemExit as exc:
                exitcode = exc.code
            else:
                exitcode = None

        assert exitcode == 1, exitcode
        commands = [call.args[0] for call in runcommand.call_args_list]
        assert len(commands) == 1, commands
        assert commands[0][:2] == ["mod_wsgi-express", "setup-server"], commands


class WebserverStopTests(SimpleTestCase):
    """Stopping the server when apachectl cannot run.

    apachectl reaches the shutdown by parsing the generated config, which loads mod_wsgi, which
    names its interpreter by absolute path -- so moving that interpreter leaves a running server
    with no way to stop it through the normal route.
    """

    def test_a_server_that_apachectl_stops_is_not_also_signalled(self) -> None:
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=4242),
            mock.patch.object(atlaswebserver, "run_command", return_value=0) as runcommand,
            mock.patch.object(atlaswebserver, "our_httpd_process") as ourprocess,
        ):
            atlaswebserver.stop()

        assert runcommand.call_count == 1
        assert not ourprocess.called, "the normal route worked, so nothing should be signalled"

    def test_a_server_apachectl_cannot_stop_is_signalled_instead(self) -> None:
        atlaswebserver = import_atlaswebserver()
        process = mock.Mock()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=4242),
            mock.patch.object(atlaswebserver, "run_command", return_value=1),
            mock.patch.object(atlaswebserver, "our_httpd_process", return_value=process) as ourprocess,
        ):
            atlaswebserver.stop()

        # identified again after the blocking command, not trusted from before it
        ourprocess.assert_called_once_with(4242)
        # the signal httpd -k graceful-stop sends: finish the current requests, then exit
        process.send_signal.assert_called_once_with(signal.SIGWINCH)

    def test_a_pid_reused_while_apachectl_ran_is_not_signalled(self) -> None:
        # apachectl blocks, so the server can exit and its number be handed to something else
        # between the check that found it and the fallback that would signal it
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=4242),
            mock.patch.object(atlaswebserver, "run_command", return_value=1),
            mock.patch.object(atlaswebserver, "our_httpd_process", return_value=None),
            mock.patch.object(atlaswebserver, "signal_graceful_stop") as signalstop,
        ):
            atlaswebserver.stop()

        assert not signalstop.called, "a pid that is no longer this server must not be signalled"

    def test_a_server_that_is_not_running_is_neither_stopped_nor_signalled(self) -> None:
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=None),
            mock.patch.object(atlaswebserver, "run_command") as runcommand,
            mock.patch.object(atlaswebserver.psutil, "Process") as process,
        ):
            atlaswebserver.stop()

        assert not runcommand.called
        assert not process.called

    def test_a_process_that_exits_before_the_signal_is_not_an_error(self) -> None:
        # the pid is read, then checked, then signalled, and the server can finish stopping in
        # between -- which is the outcome being asked for, not a failure
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=4242),
            mock.patch.object(atlaswebserver, "run_command", return_value=1),
            mock.patch.object(atlaswebserver, "our_httpd_process", return_value=None),
        ):
            gone = mock.Mock()
            gone.send_signal.side_effect = psutil.NoSuchProcess(4242)
            assert atlaswebserver.signal_graceful_stop(gone) is True
            atlaswebserver.stop()

    def test_a_pid_that_now_belongs_to_something_else_is_not_the_server(self) -> None:
        """A pid file outlives an unclean exit, and its number can be reused.

        Without an identity check the fallback signals whatever inherited the pid, and restart then
        waits forever for an unrelated process to exit.
        """
        atlaswebserver = import_atlaswebserver()

        with mock.patch.object(atlaswebserver.psutil, "Process") as process:
            process.return_value.cmdline.return_value = ["/usr/bin/some-other-daemon", "--serve"]

            assert atlaswebserver.our_httpd_process(4242) is None

    def test_a_pid_running_this_server_is_the_server(self) -> None:
        atlaswebserver = import_atlaswebserver()
        conf = str(atlaswebserver.APACHEPATH / "httpd.conf")

        with mock.patch.object(atlaswebserver.psutil, "Process") as process:
            process.return_value.cmdline.return_value = ["httpd (mod_wsgi-express)", "-f", conf, "-DFOO"]

            # the object that was checked, so psutil can refuse it later if the pid is reused
            assert atlaswebserver.our_httpd_process(4242) is process.return_value

    def test_a_process_that_cannot_be_inspected_is_not_assumed_to_be_ours(self) -> None:
        atlaswebserver = import_atlaswebserver()

        # a dead pid and one belonging to another user both arrive as psutil.Error
        for failure in (psutil.NoSuchProcess(4242), psutil.AccessDenied(4242)):
            with mock.patch.object(atlaswebserver.psutil, "Process", side_effect=failure):
                assert atlaswebserver.our_httpd_process(4242) is None, failure

    def test_a_stale_pid_file_is_removed_rather_than_believed(self) -> None:
        atlaswebserver = import_atlaswebserver()

        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "httpd.pid")
            pidfile.write_text("4242\n", encoding="utf-8")

            with (
                mock.patch.object(atlaswebserver, "APACHEPATH", Path(tmpdir)),
                mock.patch.object(atlaswebserver, "our_httpd_process", return_value=None),
                mock.patch.object(atlaswebserver.psutil, "Process", side_effect=psutil.NoSuchProcess(4242)),
            ):
                assert atlaswebserver.get_httpd_pid() is None

            assert not pidfile.exists(), "a pid file whose process is gone should not be kept"

    def test_a_pid_file_of_a_reused_pid_is_removed(self) -> None:
        """The httpd command reads the same file, and for a live process of this user it starts nothing.

        `httpd -k start` then reports "already running" for the unrelated process, so each start
        and restart fails until somebody removes the file.
        """
        atlaswebserver = import_atlaswebserver()

        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "httpd.pid")
            pidfile.write_text("4242\n", encoding="utf-8")

            with (
                mock.patch.object(atlaswebserver, "APACHEPATH", Path(tmpdir)),
                mock.patch.object(atlaswebserver.psutil, "Process") as process,
                # the pid is live: a process of this user that is not this server
                mock.patch.object(atlaswebserver.psutil, "pid_exists", return_value=True),
            ):
                process.return_value.cmdline.return_value = ["/usr/bin/ssh", "atlas"]
                assert atlaswebserver.get_httpd_pid() is None

            assert not pidfile.exists(), "a pid file of a process that is not this server was kept"

    def test_a_live_process_that_cannot_be_inspected_keeps_its_pid_file(self) -> None:
        """Deleting it would throw away the only pointer to a running server.

        get_httpd_pid then reports nothing running, so start() tries to bind a port that is already
        held and retries for as long as it is left to.
        """
        atlaswebserver = import_atlaswebserver()

        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "httpd.pid")
            pidfile.write_text("4242\n", encoding="utf-8")

            with (
                mock.patch.object(atlaswebserver, "APACHEPATH", Path(tmpdir)),
                mock.patch.object(atlaswebserver.psutil, "Process", side_effect=psutil.AccessDenied(4242)),
            ):
                assert atlaswebserver.get_httpd_pid() is None

            assert pidfile.exists(), "a live process we merely cannot inspect must keep its pid file"

    def test_an_unreadable_pid_file_is_reported_rather_than_raised(self) -> None:
        # every command begins by asking whether the server is up, so raising here makes the tool
        # unusable until the file is removed by hand
        atlaswebserver = import_atlaswebserver()

        with tempfile.TemporaryDirectory() as tmpdir:
            pidfile = Path(tmpdir, "httpd.pid")
            pidfile.write_text("", encoding="utf-8")  # truncated by an unclean exit

            with mock.patch.object(atlaswebserver, "APACHEPATH", Path(tmpdir)):
                assert atlaswebserver.get_httpd_pid() is None

            # httpd refuses to start while the file is corrupt
            assert not pidfile.exists(), "the unreadable pid file was kept"

    def test_a_process_owned_by_somebody_else_reports_rather_than_raising(self) -> None:
        atlaswebserver = import_atlaswebserver()

        with (
            mock.patch.object(atlaswebserver, "get_httpd_pid", return_value=4242),
            mock.patch.object(atlaswebserver, "run_command", return_value=1),
            mock.patch.object(atlaswebserver, "our_httpd_process", return_value=None),
        ):
            denied = mock.Mock(pid=4242)
            denied.send_signal.side_effect = psutil.AccessDenied(4242)
            assert atlaswebserver.signal_graceful_stop(denied) is False


class OpenApiSchemaTests(TestCase):
    def get_schema(self) -> dict[str, t.Any]:
        import yaml

        return yaml.safe_load(self.client.get(reverse("schema")).content)

    def test_schema_describes_the_queue_endpoint(self) -> None:
        schema = self.get_schema()

        assert "/queue/" in schema["paths"], sorted(schema["paths"])
        properties = schema["components"]["schemas"]["ForcePhotTask"]["properties"]
        for field in ("ra", "dec", "mjd_min", "mjd_max", "callback_url"):
            assert field in properties, sorted(properties)

    def test_the_owner_fields_are_nullable_in_the_schema(self) -> None:
        # the serializer empties these for a reader who is not the owner or staff, so a client
        # generated from the schema must accept null for each of them
        properties = self.get_schema()["components"]["schemas"]["ForcePhotTask"]["properties"]

        for field in ForcePhotTaskSerializer.OWNER_ONLY_FIELDS:
            assert properties[field].get("nullable") is True, (field, properties[field])


class AtlasCommandTests(TestCase):
    """The remote shell command is assembled by string concatenation and run over ssh.

    Nothing else checks it, and a mistake here is only visible in production, so the pieces that
    have needed a comment to get right are pinned: the 0-valued MJD bound that truthiness used to
    drop, and the SSOSTACK site list whose quoting decides whether the remote shell sees one
    argument or five.
    """

    codefile = Path("~/atlasserver/results/job00001.code")

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="cmd", email="cmd@example.com", password=None)

    def make_task(self, **kwargs: t.Any) -> Task:
        kwargs.setdefault("ra", 100.0)
        kwargs.setdefault("dec", -20.0)
        return Task.objects.create(user=self.user, **kwargs)

    def fp_command(self, task: Task) -> str:
        return taskrunner_main.build_fp_command(
            task, remoteresultfile=Path("~/atlasserver/results/job00001.txt"), codefile=self.codefile
        )

    def test_coordinates_are_passed_as_floats(self) -> None:
        command = self.fp_command(self.make_task(mjd_min=None))
        assert "/atlas/bin/force.sh 100.0 -20.0" in command
        assert "dodb=1 parallel=4" in command

    def test_mpc_name_uses_the_solar_system_script(self) -> None:
        command = self.fp_command(self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=None))
        assert "/atlas/bin/ssforce.sh 'Makemake'" in command
        assert "force.sh" not in command.replace("ssforce.sh", "")

    def test_zero_mjd_min_is_still_passed(self) -> None:
        # a falsy-but-present bound used to be dropped, silently widening the request
        assert " m0=0.0" in self.fp_command(self.make_task(mjd_min=0))

    def test_absent_mjd_bounds_are_omitted(self) -> None:
        command = self.fp_command(self.make_task(mjd_min=None, mjd_max=None))
        assert " m0=" not in command
        assert " m1=" not in command

    def test_reduced_images_set_both_the_flag_and_the_image_mode(self) -> None:
        command = self.fp_command(self.make_task(use_reduced=True, mjd_min=None))
        assert " red=1" in command
        assert command.split(" || ")[-2].endswith(" red")

    def test_difference_images_are_the_default(self) -> None:
        command = self.fp_command(self.make_task(mjd_min=None))
        assert " red=1" not in command
        assert command.split(" || ")[-2].endswith(" diff")

    def test_proper_motion_is_only_sent_when_set(self) -> None:
        plain = self.fp_command(self.make_task(mjd_min=None))
        assert "pmra=" not in plain
        assert "epoch=" not in plain

        moving = self.fp_command(
            self.make_task(mjd_min=None, radec_epoch_year=2015.5, propermotion_ra=12.5, propermotion_dec=-3.25)
        )
        assert " epoch=2015.5" in moving
        assert " pmra=12.5" in moving
        assert " pmdec=-3.25" in moving

    def test_tdo_is_only_added_for_test_users(self) -> None:
        task = self.make_task(mjd_min=None)
        assert " tdo=1" not in self.fp_command(task)

        # the task runner imports the settings module directly rather than django.conf.settings,
        # so override_settings does not reach it (as in TaskRunnerResultFileTests)
        with mock.patch.object(taskrunner_main.settings, "TEST_USERS", [self.user.pk]):
            assert " tdo=1" in self.fp_command(task)

    def ssostack_command(self, task: Task) -> str:
        return taskrunner_main.build_ssostack_command(
            task,
            remoteresultfile=Path("~/atlasserver/results/job00001.fits"),
            remotedatafile=Path("~/atlasserver/results/job00001.txt"),
            remotetaskdir=Path("~/atlasserver/results/task00001"),
            codefile=self.codefile,
        )

    def test_ssostack_mjds_are_integers(self) -> None:
        # stack_rock.sh does not accept floating point MJDs
        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=59000.4, mjd_max=59100.6)
        command = self.ssostack_command(task)
        assert "stack_rock.sh 'Makemake' 59000 59101" in command, command

    def test_ssostack_mjd_range_contains_the_requested_range(self) -> None:
        # a rounding to the nearest day can remove up to half a day at each end of the range
        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=59000.6, mjd_max=59100.4)
        assert "stack_rock.sh 'Makemake' 59000 59101 " in self.ssostack_command(task)

        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=None, mjd_max=None)
        with mock.patch.object(taskrunner_main, "mjdnow", return_value=60000.2):
            assert "stack_rock.sh 'Makemake' 0 60001 " in self.ssostack_command(task)

    def test_ssostack_site_list_is_a_single_shell_word(self) -> None:
        # the whole command is handed to one remote shell, so escaped quotes would leave literal
        # characters behind and split the site list into five separate arguments
        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=59000.0, mjd_max=59100.0)
        with mock.patch.object(taskrunner_main.settings, "TEST_USERS", [self.user.pk]):
            command = self.ssostack_command(task)

        assert " sites='hko mlo chl sth tdo'" in command, command
        assert "\\'" not in command, command

    def test_uv_starts_the_scripts(self) -> None:
        # the python3 command of sc01 is too old for the scripts, and only uv reads their blocks
        fp = self.fp_command(self.make_task(mjd_min=None))
        assert "; timeout --kill-after=30s 300s uv run --quiet --script ~/atlas_gettaskimage.py " in fp, fp

        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=59000.0, mjd_max=59100.0)
        sso = self.ssostack_command(task)
        assert "; timeout --kill-after=30s 300s uv run --quiet --script ~/atlas_gettaskimage_ssostack.py " in sso, sso

    def test_ssostack_cleans_up_the_remote_directory(self) -> None:
        task = self.make_task(ra=None, dec=None, mpc_name="Makemake", mjd_min=59000.0, mjd_max=59100.0)
        command = self.ssostack_command(task)
        assert command.endswith(" rm -rf ~/atlasserver/results/task00001"), command

    def test_result_filename_depends_on_the_request_type(self) -> None:
        fptask = self.make_task()
        imgzip = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=fptask)
        ssostack = self.make_task(ra=None, dec=None, mpc_name="Makemake", request_type="SSOSTACK")

        assert taskrunner_main.remote_result_filename(fptask) == f"job{fptask.id:05d}.txt"
        # named for the image request itself: the remote script names the zip after the data
        # file it is given, which the runner uploads under the request's own name
        assert taskrunner_main.remote_result_filename(imgzip) == f"job{imgzip.id:05d}.zip"
        assert taskrunner_main.remote_result_filename(ssostack) == f"job{ssostack.id:05d}.fits"

    def test_unknown_request_type_has_no_result_file(self) -> None:
        task = self.make_task()
        task.request_type = "NONSENSE"
        assert taskrunner_main.remote_result_filename(task) is None


class RunRsyncTests(TestCase):
    def test_a_timeout_reports_no_exit_code(self) -> None:
        # without a timeout an rsync against a wedged host holds the worker slot forever;
        # subprocess.run kills and reaps the process at the timeout
        logged: list[str] = []

        with mock.patch.object(
            taskrunner_main.subprocess, "run", side_effect=subprocess.TimeoutExpired(cmd="rsync", timeout=1)
        ) as run:
            result = taskrunner_main.run_rsync(["rsync", "a", "b"], logged.append)

        assert result is None
        assert run.call_args.kwargs["timeout"] == taskrunner_main.TASK_MAXTIME_SECONDS
        assert any("timed out" in line for line in logged), logged

    def test_nonzero_exit_is_reported(self) -> None:
        finished = subprocess.CompletedProcess(args=[], returncode=12, stdout="", stderr="connection closed")
        logged: list[str] = []

        with mock.patch.object(taskrunner_main.subprocess, "run", return_value=finished):
            result = taskrunner_main.run_rsync(["rsync", "a", "b"], logged.append)

        assert result == 12
        assert any("exited with code 12" in line for line in logged), logged
        assert "STDERR: connection closed" in logged, logged

    def test_only_an_absent_remote_file_has_the_code_of_an_absent_file(self) -> None:
        # rsync gives the code 23 for many errors. Only an absent file permits the task to finish
        # without that file.
        absent = 'rsync: [sender] link_stat "/home/yoda/job00001.jpg" failed: No such file or directory (2)'
        for stderr, code in (
            (absent, taskrunner_main.RSYNC_ABSENT_FILE_CODE),
            ('rsync: [sender] send_files failed to open "/home/yoda/job00001.jpg": Permission denied (13)', 23),
            ('rsync: [receiver] mkstemp "/x/.job00001.jpg.a" failed: No such file or directory (2)', 23),
        ):
            finished = subprocess.CompletedProcess(args=[], returncode=23, stdout="", stderr=stderr)
            with (
                self.subTest(stderr=stderr),
                mock.patch.object(taskrunner_main.subprocess, "run", return_value=finished),
            ):
                assert taskrunner_main.run_rsync(["rsync", "a", "b"], lambda _msg: None) == code

    def test_a_copy_that_is_not_complete_gives_a_new_attempt(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main, "run_rsync", return_value=23),
        ):
            copies = [(Path("~/results/job.fits"), Path(tmpdir, "job.fits"))]
            assert not taskrunner_main.download_task_files(copies, "a" * 32, lambda _msg: None, [], None)

    def test_the_ssh_options_go_to_rsync_as_one_argument(self) -> None:
        finished = subprocess.CompletedProcess(args=[], returncode=0, stdout="", stderr="")

        with mock.patch.object(taskrunner_main.subprocess, "run", return_value=finished) as run:
            taskrunner_main.run_rsync(["rsync", "a", "b"], lambda _msg: None, ["-oX=1", "-oY=2"])

        assert run.call_args.args[0] == ["rsync", "-e", "ssh -oX=1 -oY=2", "a", "b"], run.call_args


class SshOptionsTests(TestCase):
    """The ssh connection that the commands of a slot use."""

    def options(self, slotid: int | None, homedir: str) -> list[str]:
        with mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)):
            return taskrunner_main.ssh_options(slotid)

    def controlpath(self, slotid: int, homedir: str) -> str:
        (path,) = (x for x in self.options(slotid, homedir) if x.startswith("-oControlPath="))
        return path

    def test_the_slots_of_one_group_have_the_same_socket(self) -> None:
        # sshd refuses the sessions above its limit for one connection, so a socket has a
        # maximum number of slots
        persocket = taskrunner_main.SSH_SLOTS_PER_CONNECTION
        with tempfile.TemporaryDirectory() as homedir:
            paths = [self.controlpath(slotid, homedir) for slotid in range(taskrunner_main.runnerstatus.NUMSLOTS)]

        assert paths[0] == paths[persocket - 1], paths
        assert paths[persocket - 1] != paths[persocket], paths
        assert max(paths.count(path) for path in paths) <= persocket, paths

    def test_each_group_has_a_different_socket_for_the_stops(self) -> None:
        with (
            tempfile.TemporaryDirectory() as homedir,
            mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)),
        ):
            tasks = taskrunner_main.ssh_options(0)
            stops = taskrunner_main.ssh_options(0, stop=True)
            nextgroup = taskrunner_main.ssh_options(taskrunner_main.SSH_SLOTS_PER_CONNECTION, stop=True)

        assert "-oControlPath=~/.ssh/atlasserver/atlas-0" in tasks, tasks
        assert "-oControlPath=~/.ssh/atlasserver/atlas-0-stop" in stops, stops
        assert "-oControlPath=~/.ssh/atlasserver/atlas-1-stop" in nextgroup, nextgroup
        # only the stops use the stop connection, so it stays open for longer than the longest task
        assert f"-oControlPersist={taskrunner_main.SSH_CONTROL_PERSIST}" in tasks, tasks
        assert "-oControlPersist=5h" in stops, stops
        assert [x for x in tasks if "Control" not in x] == [x for x in stops if "Control" not in x]

    def test_a_client_makes_no_connection_of_its_own(self) -> None:
        # sshd refused the sessions on the shared connections, and each ssh then connected to sc01
        # again. sc01 then reset all new connections, also an "ssh atlas" of a person.
        with tempfile.TemporaryDirectory() as homedir:
            for stop in (False, True):
                options = self.options_for(0, homedir, stop=stop)
                assert taskrunner_main.SSH_NO_OWN_CONNECTION in options, options

    @skipUnless(shutil.which("ssh"), "needs the ssh command")
    def test_a_client_with_no_master_fails_at_once_and_does_not_connect(self) -> None:
        # A listener on the loopback address takes the place of sc01. A name that does not resolve
        # is not sufficient: ssh then also exits with 255 at once, with or without the option.
        with tempfile.TemporaryDirectory() as homedir, socket.create_server(("127.0.0.1", 0)) as listener:
            options = [
                f"-oControlPath={homedir}/atlas-0" if option.startswith("-oControlPath=") else option
                for option in self.options_for(0, homedir)
            ]
            port = listener.getsockname()[1]
            started = time.perf_counter()
            done = subprocess.run(
                [
                    "ssh",
                    "-F",
                    "/dev/null",
                    "-oBatchMode=yes",
                    "-oConnectTimeout=5",
                    f"-p{port}",
                    *options,
                    "127.0.0.1",
                    "true",
                ],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            listener.setblocking(False)
            with contextlib.suppress(BlockingIOError):
                listener.accept()[0].close()
                self.fail("ssh made a connection of its own")

        assert done.returncode == taskrunner_main.SSH_CONNECTION_FAILED, (done.returncode, done.stderr)
        assert time.perf_counter() - started < 10, "ssh waited for a connection"

    def options_for(self, slotid: int, homedir: str, *, stop: bool = False) -> list[str]:
        with mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)):
            return taskrunner_main.ssh_options(slotid, stop=stop)

    def test_the_directory_of_the_sockets_is_made_and_is_private(self) -> None:
        # ssh exits with status 255 when the directory of the socket does not exist
        with tempfile.TemporaryDirectory() as homedir:
            self.options(0, homedir)
            controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)

            assert controldir.is_dir()
            assert controldir.stat().st_mode & 0o077 == 0, oct(controldir.stat().st_mode)

    def test_a_directory_that_other_users_can_write_to_is_not_used(self) -> None:
        # a different user can put a socket or a link there, and a new mode does not remove it
        for mode in (0o777, 0o770, 0o702):
            with self.subTest(mode=oct(mode)), tempfile.TemporaryDirectory() as homedir:
                controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)
                controldir.mkdir(parents=True)
                controldir.chmod(mode)
                logged: list[str] = []

                with mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)):
                    options = taskrunner_main.ssh_options(0, logged.append)

                assert options == []
                assert any("not a private directory" in line for line in logged), logged

    def test_a_directory_that_only_the_account_can_write_to_is_used(self) -> None:
        with tempfile.TemporaryDirectory() as homedir:
            controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)
            controldir.mkdir(parents=True)
            controldir.chmod(0o755)

            assert self.options(0, homedir)

    def test_a_directory_of_a_different_user_is_not_used(self) -> None:
        with (
            tempfile.TemporaryDirectory() as homedir,
            mock.patch.object(taskrunner_main.os, "getuid", return_value=os.getuid() + 1),
        ):
            assert self.options(0, homedir) == []

    def test_a_link_to_a_directory_is_not_used(self) -> None:
        with tempfile.TemporaryDirectory() as homedir, tempfile.TemporaryDirectory() as elsewhere:
            controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)
            controldir.parent.mkdir(parents=True)
            controldir.symlink_to(elsewhere, target_is_directory=True)

            assert self.options(0, homedir) == []

    def test_no_option_contains_a_space(self) -> None:
        # rsync divides the value of -e at each space
        with tempfile.TemporaryDirectory() as homedir:
            options = self.options(0, homedir)

        assert options
        assert not any(" " in option for option in options), options

    def test_the_master_goes_to_the_background(self) -> None:
        # a cancelled task sends SIGTERM to its ssh process. If that process is the master, the
        # sessions of the other slots end too.
        with tempfile.TemporaryDirectory() as homedir:
            options = self.options(0, homedir)

        assert "-oControlMaster=auto" in options, options
        assert any(option.startswith("-oControlPersist=") for option in options), options

    def test_there_are_no_options_when_the_directory_cannot_be_made(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            notadirectory = Path(tmpdir, "file")
            notadirectory.write_text("", encoding="utf-8")

            assert self.options(0, str(notadirectory)) == []

    def test_a_task_gets_the_slot_of_its_process(self) -> None:
        # without the slot, each command uses a connection of its own and nothing shows an error
        user = User.objects.create_user(username="sshslot", email="sshslot@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0)

        with (
            mock.patch.object(taskrunner_main, "runtask", return_value=(None, "No data returned")) as runtask,
            mock.patch.object(taskrunner_main, "log_general"),
            mock.patch.object(taskrunner_main, "notify_finished"),
        ):
            taskrunner_main.do_task(Task.objects.get(pk=task.pk), slotid=17)

        assert runtask.call_args.kwargs["slotid"] == 17, runtask.call_args

    def test_there_are_no_options_without_a_slot(self) -> None:
        with tempfile.TemporaryDirectory() as homedir:
            assert self.options(None, homedir) == []
            assert not Path(homedir, taskrunner_main.SSH_CONTROL_DIR).exists()


class OpenSshMasterTests(TestCase):
    """One slot opens the connection of a group, and the other slots wait for it."""

    OPTIONS: t.ClassVar[list[str]] = ["-oControlMaster=auto", "-oControlPath=~/x/atlas-0"]

    def open_master(
        self,
        returncodes: list[int | Exception],
        slotid: int = 0,
        *,
        stop: bool = False,
        options: list[str] | None = None,
    ) -> tuple[list[list[str]], list[str]]:
        commands, logged, _isopen = self.open_master_result(returncodes, slotid, stop=stop, options=options)
        return commands, logged

    def open_master_result(
        self,
        returncodes: list[int | Exception],
        slotid: int = 0,
        *,
        stop: bool = False,
        options: list[str] | None = None,
    ) -> tuple[list[list[str]], list[str], bool]:
        """Run open_ssh_master with an ssh that gives `returncodes`. Return the commands and the log."""
        commands: list[list[str]] = []
        logged: list[str] = []
        self.locked: list[bool] = []
        results = iter(returncodes)

        def fake_run(command: list[str], **_kwargs: t.Any) -> mock.Mock:
            commands.append(command)
            # flock gives an error to a second open file of the same process, as it does to a
            # different process
            lockfile = Path(self.homedir, taskrunner_main.SSH_CONTROL_DIR, f"{self.lockname}.lock")
            with lockfile.open("w", encoding="utf-8") as second:
                try:
                    fcntl.flock(second, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    self.locked.append(True)
                else:
                    self.locked.append(False)
            result = next(results)
            if isinstance(result, Exception):
                raise result
            return mock.Mock(returncode=result, stderr="Connection reset by peer\n")

        self.lockname = taskrunner_main.ssh_connection_name(slotid, stop=stop)
        with tempfile.TemporaryDirectory() as homedir:
            self.homedir = homedir
            Path(homedir, taskrunner_main.SSH_CONTROL_DIR).mkdir(parents=True)
            with (
                mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)),
                mock.patch.object(taskrunner_main.subprocess, "run", side_effect=fake_run),
            ):
                isopen = taskrunner_main.open_ssh_master(slotid, options or self.OPTIONS, logged.append, stop=stop)

        return commands, logged, isopen

    def test_an_open_connection_needs_no_new_connection(self) -> None:
        commands, logged = self.open_master([0])

        assert commands == [["ssh", "-O", "check", *self.OPTIONS, "atlas"]], commands
        assert logged == []

    def test_a_closed_connection_is_opened_with_the_options_of_the_slot(self) -> None:
        commands, logged = self.open_master([255, 0])

        assert len(commands) == 2, commands
        assert commands[1][: 1 + len(self.OPTIONS)] == ["ssh", *self.OPTIONS], commands[1]
        assert commands[1][-2:] == ["atlas", "true"], commands[1]
        assert logged == []

    def test_only_the_master_makes_a_connection(self) -> None:
        # the clients have SSH_NO_OWN_CONNECTION, and the master needs a connection
        options = [*self.OPTIONS, taskrunner_main.SSH_NO_OWN_CONNECTION]
        commands, _logged = self.open_master([255, 0], options=options)

        assert taskrunner_main.SSH_NO_OWN_CONNECTION in commands[0], commands[0]
        assert taskrunner_main.SSH_NO_OWN_CONNECTION not in commands[1], commands[1]
        assert commands[1][-2:] == ["atlas", "true"], commands[1]

    def test_the_lock_of_the_group_is_held_for_the_check_and_for_the_connection(self) -> None:
        # without the lock, each slot that finds no socket opens a connection of its own
        self.open_master([255, 0], slotid=taskrunner_main.SSH_SLOTS_PER_CONNECTION)

        assert self.locked == [True, True], self.locked

    def test_the_result_says_whether_the_connection_is_open(self) -> None:
        # runtask starts no remote command without the two connections of the slot
        cases: list[tuple[list[int | Exception], bool]] = [
            ([0], True),
            ([255, 0], True),
            ([255, 255], False),
            ([255, subprocess.TimeoutExpired(cmd="ssh", timeout=60)], False),
        ]
        for returncodes, expected in cases:
            with self.subTest(returncodes=returncodes):
                assert self.open_master_result(returncodes)[2] is expected

    def test_the_stop_connection_has_a_lock_of_its_own(self) -> None:
        # a slot that opens the connection of the tasks does not make a stop wait
        self.open_master([255, 0], stop=True)

        assert self.lockname == "atlas-0-stop", self.lockname
        assert self.locked == [True, True], self.locked

    def test_a_failed_connection_is_logged_and_does_not_stop_the_task(self) -> None:
        commands, logged = self.open_master([255, 255])

        assert len(commands) == 2, commands
        assert any("Connection reset by peer" in line for line in logged), logged

    def test_a_connection_that_does_not_return_is_logged_and_does_not_stop_the_task(self) -> None:
        _, logged = self.open_master([255, subprocess.TimeoutExpired(cmd="ssh", timeout=60)])

        assert any("did not open the connection" in line for line in logged), logged

    def test_a_lock_file_that_is_a_link_is_not_opened(self) -> None:
        # an open for writing follows a link and removes the content of its target
        logged: list[str] = []
        with tempfile.TemporaryDirectory() as homedir:
            controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)
            controldir.mkdir(parents=True)
            target = Path(homedir, "target")
            target.write_text("content", encoding="utf-8")
            Path(controldir, "atlas-0.lock").symlink_to(target)

            with (
                mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)),
                mock.patch.object(taskrunner_main.subprocess, "run") as run,
            ):
                taskrunner_main.open_ssh_master(0, self.OPTIONS, logged.append)

            assert target.read_text(encoding="utf-8") == "content"

        run.assert_not_called()
        assert any("did not open the connection" in line for line in logged), logged

    def test_a_lock_file_keeps_its_content(self) -> None:
        with tempfile.TemporaryDirectory() as homedir:
            controldir = Path(homedir, taskrunner_main.SSH_CONTROL_DIR)
            controldir.mkdir(parents=True)
            lockfile = Path(controldir, "atlas-0.lock")
            lockfile.write_text("content", encoding="utf-8")

            with (
                mock.patch.object(taskrunner_main.pwd, "getpwuid", return_value=mock.Mock(pw_dir=homedir)),
                mock.patch.object(taskrunner_main.subprocess, "run", return_value=mock.Mock(returncode=0)),
            ):
                taskrunner_main.open_ssh_master(0, self.OPTIONS, lambda _msg: None)

            assert lockfile.read_text(encoding="utf-8") == "content"

    def run_slot_attempt(self, *, options: list[str], opened: list[bool]) -> tuple[t.Any, mock.Mock, mock.Mock]:
        """Run runtask in slot 3. Return the result, the Popen mock, and the run_rsync mock."""
        user, _ = User.objects.get_or_create(username="nomaster", email="nomaster@example.com")
        task = Task.objects.create(user=user, ra=1.0, dec=2.0)
        taskrunner_main.connection_failed = False
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main, "ssh_options", return_value=options),
            mock.patch.object(taskrunner_main, "open_ssh_master", side_effect=opened),
            mock.patch.object(taskrunner_main, "run_rsync", return_value=0) as rsync,
            mock.patch("subprocess.Popen") as popen,
        ):
            result = taskrunner_main.runtask(task, logfunc=lambda _msg: None, slotid=3)

        return result, popen, rsync

    def test_a_slot_without_options_starts_no_command(self) -> None:
        # an ssh with no options can open a connection of its own, and many slots then make sc01
        # reset all new connections
        result, popen, rsync = self.run_slot_attempt(options=[], opened=[])

        assert result == (None, None), result
        popen.assert_not_called()
        rsync.assert_not_called()
        assert taskrunner_main.connection_failed, "the slot does not wait before its next task"

    def test_a_slot_without_its_stop_connection_starts_no_command(self) -> None:
        # a cancel or a restart cannot stop that remote command, and it keeps its session
        for opened in ([False, True], [True, False]):
            with self.subTest(opened=opened):
                result, popen, rsync = self.run_slot_attempt(options=["-oX=1"], opened=opened)

                assert result == (None, None), result
                popen.assert_not_called()
                rsync.assert_not_called()
                assert taskrunner_main.connection_failed


def silent(_msg: object) -> None:
    """Swallow a log line: for a sweep whose output is not what the test is about."""


class RemoveOldTasksTests(TestCase):
    """The hourly maintenance sweep, which now writes once per batch rather than once per task."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="sweeper", email="sw@example.com", password=None)

    def make_old_task(self, days: int, **kwargs: t.Any) -> Task:
        return Task.objects.create(
            user=self.user,
            ra=1.0,
            dec=2.0,
            finishtimestamp=timezone.now() - dt.timedelta(days=days),
            **kwargs,
        )

    def make_imagerequest(self, parent: Task, *, days: int = 0) -> Task:
        """Return a finished image request of the parent, finished the given number of days ago."""
        child = parent.new_imagerequest(user=self.user, from_api=parent.from_api)
        child.finishtimestamp = timezone.now() - dt.timedelta(days=days)
        child.save()
        return child

    @staticmethod
    def write_results(
        staticroot: str | Path, task: Task, suffixes: tuple[str, ...], *, use_parent: bool = False
    ) -> Path:
        """Write a result file per suffix under the task's name, and return the prefix path."""
        prefix = Path(staticroot, task.localresultfileprefix(use_parent=use_parent))
        prefix.parent.mkdir(parents=True, exist_ok=True)
        for suffix in suffixes:
            prefix.with_suffix(suffix).write_text("results")
        return prefix

    @staticmethod
    def files_left(prefix: Path) -> list[str]:
        return sorted(path.name for path in prefix.parent.iterdir())

    def test_old_tasks_are_archived_and_recent_ones_are_left_alone(self) -> None:
        old = self.make_old_task(days=200)
        recent = self.make_old_task(days=1)

        taskrunner_main.remove_old_tasks(days_ago=183, request_type="FP", logfunc=lambda _msg: None)

        old.refresh_from_db()
        recent.refresh_from_db()
        assert old.is_archived
        assert not recent.is_archived

    def test_hard_delete_removes_the_rows(self) -> None:
        self.make_old_task(days=200, is_archived=True, from_api=True)
        keep = self.make_old_task(days=1, from_api=True)

        taskrunner_main.remove_old_tasks(
            days_ago=7, harddeleterecord=True, is_archived=True, from_api=True, logfunc=lambda _msg: None
        )

        assert list(Task.objects.values_list("id", flat=True)) == [keep.id]

    def test_a_batch_does_not_scale_its_queries_with_its_size(self) -> None:
        """A batch is read with select_related and one prefetch, so it costs a few queries.

        Each path asks something of the rows' relations: a hard delete reclaims the files of the
        children it cascades to, an archive gives a queued request its input copy, and a batch of
        image requests whose parents stay asks which siblings remain. Without the prefetch each was
        one query per row.
        """

        def hard_delete_pair() -> None:
            parent = self.make_old_task(days=200, request_type="FP", from_api=True)
            child = self.make_imagerequest(parent)
            Task.objects.filter(pk=child.pk).update(is_archived=True)

        def archive_pair() -> None:
            parent = self.make_old_task(days=200, request_type="FP")
            self.make_imagerequest(parent)
            self.write_results(settings.STATIC_ROOT, parent, (".txt",))

        def imagerequest_of_a_kept_parent() -> None:
            # a web-submitted parent that the API sweep does not select, with an API child it does
            parent = self.make_old_task(days=200, request_type="FP", is_archived=True)
            child = parent.new_imagerequest(user=self.user, from_api=True)
            child.finishtimestamp = timezone.now() - dt.timedelta(days=200)
            child.save()

        def api_hard_delete() -> None:
            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)

        def fp_archive() -> None:
            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=False, request_type="FP", logfunc=silent)

        def sweep_queries(count: int, make: t.Callable[[], None], sweep: t.Callable[[], None]) -> int:
            for _ in range(count):
                make()
            with CaptureQueriesContext(connection) as queries:
                sweep()
            return len(queries)

        scenarios = [
            ("hard delete", hard_delete_pair, api_hard_delete),
            ("archive", archive_pair, fp_archive),
            ("image requests of kept parents", imagerequest_of_a_kept_parent, api_hard_delete),
        ]
        for name, make, sweep in scenarios:
            with (
                self.subTest(scenario=name),
                tempfile.TemporaryDirectory() as tmpdir,
                override_settings(STATIC_ROOT=tmpdir),
            ):
                small = sweep_queries(1, make, sweep)
                large = sweep_queries(6, make, sweep)

                # a constant number of statements per batch, so five more rows must not add
                # anything like five more queries
                assert large - small <= 2, f"{name}: {small} queries for one, {large} for six"

    def test_a_hard_delete_leaves_no_file_behind(self) -> None:
        """Every file of a deleted row goes, whichever rows the batch brought in together.

        The delete of a parent deletes its children by cascade, and the cascade does not call
        delete_result_files(). A child that the sweep selects together with its
        parent must not keep a file for it, and two children of one parent must not keep a file for
        each other. The removal of the files uses one fixed set of the rows that go. Thus the
        reason for which a row is in the set does not change the result.
        """

        def api_sweep() -> None:
            # selects the parent, and only cascades to its child
            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)

        def widest_sweep() -> None:
            # names no request_type, so it selects the parent and the child alike
            taskrunner_main.remove_old_tasks(days_ago=183, harddeleterecord=True, logfunc=silent)

        # (name, children, days since the children finished, whether they are archived, sweep): a
        # recent child is not selected by the sweep, so the parent's deletion cascades to it
        shapes = [
            ("cascaded archived child", 1, 0, True, api_sweep),
            ("child selected beside its parent", 1, 200, False, widest_sweep),
            ("archived child selected beside its parent", 1, 200, True, widest_sweep),
            ("two children", 2, 200, False, widest_sweep),
        ]
        for name, childcount, childdays, archived, sweep in shapes:
            with (
                self.subTest(shape=name),
                tempfile.TemporaryDirectory() as tmpdir,
                override_settings(STATIC_ROOT=tmpdir),
            ):
                parent = self.make_old_task(days=200, request_type="FP", from_api=True)
                for _ in range(childcount):
                    # each child has a zip of its own, and the parent a legacy one under its name
                    child = self.make_imagerequest(parent, days=childdays)
                    Task.objects.filter(pk=child.pk).update(is_archived=archived)
                    self.write_results(tmpdir, child, (".zip",))
                prefix = self.write_results(tmpdir, parent, (".txt", ".jpg", ".zip"))

                sweep()

                assert not Task.objects.exists(), f"{name}: the rows survived the sweep"
                left = self.files_left(prefix)
                assert not left, f"{name}: files left behind with no row that can ever name them: {left}"

    def test_a_hard_delete_keeps_a_parent_with_a_live_image_request(self) -> None:
        # the cascade would remove an image request that waits, runs, or has a new result
        parent = self.make_old_task(days=200, request_type="FP", from_api=True, is_archived=True)
        waiting = parent.new_imagerequest(user=self.user, from_api=False)
        waiting.save()

        taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)
        assert set(Task.objects.values_list("id", flat=True)) == {parent.id, waiting.id}

        Task.objects.filter(pk=waiting.pk).update(is_archived=True, finishtimestamp=timezone.now())
        taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)
        assert not Task.objects.exists()

    def test_an_image_request_that_never_finishes_goes_with_its_parent(self) -> None:
        # such a request fails at each attempt, and it uses a slot again and again
        for old, finished in ((True, False), (False, False), (True, True)):
            with self.subTest(old=old, finished=finished):
                Task.objects.all().delete()
                parent = self.make_old_task(days=200, request_type="FP", from_api=True)
                child = parent.new_imagerequest(user=self.user, from_api=False)
                child.save()
                days = taskrunner_main.IMAGEREQUEST_MAX_AGE_DAYS + (1 if old else -1)
                Task.objects.filter(pk=child.pk).update(
                    timestamp=timezone.now() - dt.timedelta(days=days),
                    finishtimestamp=timezone.now() if finished else None,
                )

                taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)

                left = set(Task.objects.values_list("id", flat=True))
                assert left == (set() if old and not finished else {parent.id, child.id}), left

    def test_a_request_made_before_the_lock_keeps_its_parent(self) -> None:
        parent = self.make_old_task(days=200, request_type="FP", from_api=True)
        other = self.make_old_task(days=200, request_type="FP", from_api=True)
        real = taskrunner_main.prefetch_related_objects

        def request_arrives(tasks: t.Any, *lookups: t.Any) -> None:
            # after the select of the batch and before the read of the image requests
            if not Task.objects.filter(parent_task=parent).exists():
                parent.new_imagerequest(user=self.user, from_api=False).save()
            real(tasks, *lookups)

        with mock.patch.object(taskrunner_main, "prefetch_related_objects", side_effect=request_arrives):
            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, from_api=True, logfunc=silent)

        assert Task.objects.filter(pk=parent.pk).exists()
        assert Task.objects.filter(parent_task=parent).count() == 1
        assert not Task.objects.filter(pk=other.pk).exists()

    def test_a_task_whose_files_cannot_be_deleted_stays_alone(self) -> None:
        # an error for one such file must not stop the later steps of the maintenance
        for harddelete in (False, True):
            with self.subTest(harddelete=harddelete), mock.patch.object(taskrunner_main, "MAINTENANCE_BATCH_SIZE", 2):
                Task.objects.all().delete()
                tasks = [self.make_old_task(days=200, request_type="FP") for _ in range(5)]
                parent = tasks[0]
                child = self.make_imagerequest(parent, days=200)
                Task.objects.filter(pk=child.pk).update(is_archived=True)
                stuck = child if harddelete else parent
                logged: list[str] = []
                real = Task.delete_result_files

                def delete_files(task: Task, stuck: Task = stuck, real: t.Any = real, **kwargs: t.Any) -> None:
                    if task.pk == stuck.pk:
                        msg = "not permitted"
                        raise PermissionError(msg)
                    real(task, **kwargs)

                with mock.patch.object(Task, "delete_result_files", delete_files):
                    taskrunner_main.remove_old_tasks(
                        days_ago=183, harddeleterecord=harddelete, request_type=None, logfunc=logged.append
                    )

                left = set(Task.live().values_list("id", flat=True))
                assert left == {parent.id}, left
                assert Task.objects.filter(pk=child.pk).exists()
                assert any(f"files of task {stuck.pk}" in line for line in logged), logged
                assert not any("stopped after" in line for line in logged), logged

    def test_an_archived_task_has_the_time_of_the_write(self) -> None:
        # a user can change a task during the sweep, and the ETag of the list uses the newest time
        task = self.make_old_task(days=200)
        during: list[dt.datetime] = []

        with mock.patch.object(Task, "delete_result_files", side_effect=lambda **_kw: during.append(timezone.now())):
            taskrunner_main.remove_old_tasks(days_ago=183, logfunc=silent)

        task.refresh_from_db()
        assert task.is_archived
        assert task.task_modified_datetime > during[0]

    def test_a_deleted_parent_takes_its_data_file_while_the_image_request_keeps_its_copy(self) -> None:
        """The image request reads its own copy, so the parent's file need not outlive the parent.

        The parent's .txt used to be kept while a live image request existed, at a static path the
        web server serves without Django, so a deleted task's data stayed readable by any link that
        was published before. It now goes with the row, and the request runs from the copy made
        when it was created.
        """
        parent = self.make_old_task(days=200, request_type="FP")
        child = parent.new_imagerequest(user=self.user, from_api=False)
        child.save()

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
        ):
            prefix = Path(tmpdir, parent.localresultfileprefix())
            prefix.parent.mkdir(parents=True, exist_ok=True)
            prefix.with_suffix(".txt").write_text("observations")
            assert child.copy_parent_datafile()

            parent.delete()

            assert not prefix.with_suffix(".txt").exists(), "the parent's data file outlived the parent"
            assert child.inputfile().read_text() == "observations", "the image request lost its input"

            inputcopy = child.inputfile()
            child.delete()
            assert not inputcopy.exists(), "the input copy outlived the image request"

    def test_the_plot_cache_is_dropped_only_once_the_row_is_written(self) -> None:
        # a reader that arrives between the two finds no cache entry, reads a data file that is
        # still there, and keeps the plot for thirty days; so the drop has to follow the write
        archived = self.make_old_task(days=200, request_type="FP")
        removed = self.make_old_task(days=200, request_type="FP", from_api=True, is_archived=True)
        rowstate: dict[int, str] = {}
        original = Task.forget_derived_cache

        def spy(task: Task) -> None:
            row = Task.objects.filter(id=task.id).values_list("is_archived", flat=True).first()
            rowstate[task.id] = "gone" if row is None else ("archived" if row else "LIVE")
            original(task)

        with mock.patch.object(Task, "forget_derived_cache", spy):
            taskrunner_main.remove_old_tasks(days_ago=183, request_type="FP", logfunc=lambda _msg: None)
            taskrunner_main.remove_old_tasks(
                days_ago=7, harddeleterecord=True, is_archived=True, from_api=True, logfunc=lambda _msg: None
            )

        assert rowstate == {archived.id: "archived", removed.id: "gone"}, rowstate

    def test_a_batch_of_image_requests_does_not_query_once_per_parent(self) -> None:
        """The parents stay, so each child asks its parent which siblings remain.

        A parent reached through select_related carries nothing from prefetch_imagerequests, so
        without a prefetch through the parent that question was one query per row.
        """

        def sweep_queries(pairs: int) -> int:
            for _ in range(pairs):
                # a web-submitted parent that the API sweep does not select, with an API child it does
                parent = self.make_old_task(days=200, request_type="FP", is_archived=True)
                child = parent.new_imagerequest(user=self.user, from_api=True)
                child.finishtimestamp = timezone.now() - dt.timedelta(days=200)
                child.save()

            with CaptureQueriesContext(connection) as queries:
                taskrunner_main.remove_old_tasks(
                    days_ago=31, harddeleterecord=True, from_api=True, logfunc=lambda _msg: None
                )

            return len(queries)

        small = sweep_queries(1)
        large = sweep_queries(6)

        assert large - small <= 2, f"{small} queries for one image request, {large} for six"

    def test_each_image_request_owns_its_own_zip(self) -> None:
        # every image request of one parent used to write, and delete, the same job{parent}.zip,
        # so the delete of one removed a live sibling's output. A zip named for the parent, from
        # before requests had their own, still serves a request without one, and a request that
        # has its own leaves it to that sibling.
        parent = self.make_old_task(days=200, request_type="FP")
        own, other, legacy_child = [self.make_imagerequest(parent) for _ in range(3)]

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            ownzip = self.write_results(tmpdir, own, (".zip",)).with_suffix(".zip")
            otherzip = self.write_results(tmpdir, other, (".zip",)).with_suffix(".zip")
            legacyzip = self.write_results(tmpdir, parent, (".zip",)).with_suffix(".zip")
            assert other.localresultimagezipfile == Path(other.localresultfileprefix() + ".zip")
            assert legacy_child.localresultimagezipfile == Path(parent.localresultfileprefix() + ".zip")

            own.delete()

            assert not ownzip.exists(), "the deleted request left its zip behind"
            assert otherzip.is_file(), "the delete of one request removed the other's output"
            assert legacyzip.is_file(), "a request with its own zip reclaimed the one its sibling is served from"

    def test_a_legacy_zip_goes_with_the_last_request_served_from_it(self) -> None:
        """A zip named for the parent used to stay at its static path until the parent went.

        It goes when the last live request without a zip of its own goes: deleted one by one, or
        archived together by one sweep, where both rows are still live while the batch reclaims
        files and each would otherwise see the other as still served.
        """
        with (
            self.subTest(how="deleted one by one"),
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
        ):
            parent = self.make_old_task(days=200, request_type="FP")
            first, second = [self.make_imagerequest(parent) for _ in range(2)]
            legacy = self.write_results(tmpdir, parent, (".zip",)).with_suffix(".zip")

            first.delete()
            assert legacy.is_file(), "the zip went while another request was still served from it"

            second.delete()
            assert not legacy.exists(), "the last request served from the legacy zip left it behind"

        with (
            self.subTest(how="archived by one sweep"),
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
        ):
            # the parent is recent, so the sweep selects the two requests alone
            parent = self.make_old_task(days=0, request_type="FP")
            for _ in range(2):
                self.make_imagerequest(parent, days=200)
            legacy = self.write_results(tmpdir, parent, (".zip",)).with_suffix(".zip")

            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=False, logfunc=lambda _msg: None)

            assert Task.objects.filter(parent_task=parent, is_archived=True).count() == 2
            assert not legacy.exists(), "the legacy zip outlived every request served from it"

    def test_a_batch_locks_its_rows_before_it_reads_their_children(self) -> None:
        # RequestImages holds the same lock on a parent while it creates an image request, so a
        # request created at the same time is either seen by the batch or refused
        if not connection.features.has_select_for_update:
            self.skipTest("this database has no SELECT ... FOR UPDATE")

        self.make_old_task(days=200, request_type="FP")

        with CaptureQueriesContext(connection) as queries:
            taskrunner_main.remove_old_tasks(days_ago=31, harddeleterecord=True, logfunc=lambda _msg: None)

        assert any("FOR UPDATE" in q["sql"] for q in queries), [q["sql"][:80] for q in queries]

    def test_unfinished_tasks_are_never_touched(self) -> None:
        queued = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        taskrunner_main.remove_old_tasks(days_ago=0, logfunc=lambda _msg: None)

        queued.refresh_from_db()
        assert not queued.is_archived

    def test_archiving_is_a_bounded_number_of_queries(self) -> None:
        # the old loop cost a query for the image request plus a full-row save() per task
        for _ in range(12):
            self.make_old_task(days=200)

        with CaptureQueriesContext(connection) as queries:
            taskrunner_main.remove_old_tasks(days_ago=183, request_type="FP", logfunc=lambda _msg: None)

        assert Task.objects.filter(is_archived=True).count() == 12
        # One batch: the count and the examples for the log, the read of the batch, its row lock,
        # the prefetch of its image requests, the update, and the read that finds no second batch.
        # Well under one write per task either way. The savepoints are the test transaction's.
        statements = [q["sql"] or "" for q in queries if "SAVEPOINT" not in (q["sql"] or "")]
        assert len(statements) <= 7, f"{len(statements)} queries:\n" + "\n".join(statements)

    def test_archiving_spans_several_batches(self) -> None:
        # the sweep takes one bounded batch at a time rather than reading every matching id into
        # memory, and relies on a processed task dropping out of the queryset so that the next
        # pass sees fresh rows. With the real batch size of 500 the loop only ever runs once.
        tasks = [self.make_old_task(days=200) for _ in range(10)]

        with mock.patch.object(taskrunner_main, "MAINTENANCE_BATCH_SIZE", 3):
            taskrunner_main.remove_old_tasks(days_ago=183, request_type="FP", logfunc=lambda _msg: None)

        for task in tasks:
            task.refresh_from_db()
            assert task.is_archived, f"task {task.id} was left behind by the batching"

    def test_hard_delete_spans_several_batches(self) -> None:
        for _ in range(10):
            self.make_old_task(days=200, is_archived=True, from_api=True)

        with mock.patch.object(taskrunner_main, "MAINTENANCE_BATCH_SIZE", 3):
            taskrunner_main.remove_old_tasks(
                days_ago=7, harddeleterecord=True, is_archived=True, from_api=True, logfunc=lambda _msg: None
            )

        assert not Task.objects.exists()

    def test_batching_does_not_loop_forever_if_a_task_stops_matching(self) -> None:
        # the pass limit is a safety net: if a write ever failed to take a row out of the queryset
        # the loop must give up and say so rather than spin
        for _ in range(6):
            self.make_old_task(days=200)
        logged: list[str] = []

        with (
            mock.patch.object(taskrunner_main, "MAINTENANCE_BATCH_SIZE", 2),
            # neutered, so no task ever leaves the queryset and every pass sees the same rows
            mock.patch.object(models.QuerySet, "update", return_value=0),
            mock.patch("atlasserver.forcephot.models.Task.delete_result_files"),
        ):
            taskrunner_main.remove_old_tasks(days_ago=183, request_type="FP", logfunc=logged.append)

        assert any("stopped after" in line for line in logged), logged

    def test_soft_delete_rejects_an_impossible_filter(self) -> None:
        try:
            taskrunner_main.remove_old_tasks(days_ago=1, harddeleterecord=False, is_archived=True)
        except ValueError:
            return
        msg = "archiving already-archived tasks is a no-op and must be rejected"
        raise AssertionError(msg)


class QueuePositionConcurrencyTests(TransactionTestCase):
    """calculate_queue_positions() holds a lock precisely to stop this from producing duplicates.

    TransactionTestCase rather than TestCase: the threads need to see each other's committed work,
    which the single shared transaction of a TestCase would prevent.
    """

    @skipUnless(connection.features.has_select_for_update, "select_for_update is not supported on this database")
    def test_concurrent_recalculations_do_not_produce_duplicate_positions(self) -> None:
        users = [
            User.objects.create_user(username=f"conc{i}", email=f"conc{i}@example.com", password=None) for i in range(4)
        ]
        for user in users:
            for _ in range(3):
                Task.objects.create(user=user, ra=1.0, dec=2.0)

        errors: list[BaseException] = []

        def recalculate() -> None:
            try:
                calculate_queue_positions()
            except BaseException as ex:  # noqa: BLE001 (this runs in a thread; anything it raises
                # has to reach the assertions rather than vanish into the thread's stack)
                errors.append(ex)
            finally:
                connection.close()  # each thread holds its own connection

        threads = [threading.Thread(target=recalculate) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert not errors, errors

        rawpositions = list(
            Task.objects.filter(finishtimestamp__isnull=True, is_archived=False).values_list(
                "queuepos_relative", flat=True
            )
        )
        assert None not in rawpositions, rawpositions

        positions = [pos for pos in rawpositions if pos is not None]
        assert len(set(positions)) == len(positions), f"duplicate queue positions: {sorted(positions)}"
        assert sorted(positions) == list(range(len(positions))), sorted(positions)


class QueuePositionLockTests(TestCase):
    """The lock of calculate_queue_positions() is on the primary key, in the order of the ids.

    Task.delete() locks the row before the entries of the row in the indexes. A lock through
    task_queue_idx has the opposite order, and the two then deadlock.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="lockuser", email="lock@example.com", password=None)
        self.tasks = [Task.objects.create(user=self.user, ra=1.0, dec=2.0) for _ in range(5)]

    @staticmethod
    def lock_statements(queries: CaptureQueriesContext) -> list[str]:
        """Return each statement that locks rows."""
        return [q["sql"] for q in queries if "FOR UPDATE" in q["sql"]]

    @classmethod
    def lock_conditions(cls, queries: CaptureQueriesContext) -> list[str]:
        """Return the WHERE clause of each statement that locks rows."""
        return [sql.partition(" WHERE ")[2] for sql in cls.lock_statements(queries)]

    @skipUnless(connection.features.has_select_for_update, "select_for_update is not supported on this database")
    def test_the_lock_selects_the_rows_by_primary_key_only(self) -> None:
        with CaptureQueriesContext(connection) as queries:
            calculate_queue_positions()

        conditions = self.lock_conditions(queries)
        assert len(conditions) == 1, conditions
        # a condition on a column of task_queue_idx lets the database lock through that index
        for column in ("finishtimestamp", "is_archived", "queuepos_relative"):
            assert column not in conditions[0], conditions[0]

    @skipUnless(connection.features.has_select_for_update, "select_for_update is not supported on this database")
    def test_the_lock_selects_whole_rows(self) -> None:
        # A statement that selects only the id can read a secondary index, and the database then
        # locks the entry of that index before the row. No index contains the column "comment".
        with CaptureQueriesContext(connection) as queries:
            calculate_queue_positions()

        statements = self.lock_statements(queries)
        assert len(statements) == 1, statements
        selected = statements[0].partition(" FROM ")[0]
        assert connection.ops.quote_name("comment") in selected, selected

    @skipUnless(connection.features.has_select_for_update, "select_for_update is not supported on this database")
    def test_the_lock_takes_the_ids_in_batches_in_ascending_order(self) -> None:
        with mock.patch.object(taskqueue, "QUEUE_LOCK_BATCH_SIZE", 2), CaptureQueriesContext(connection) as queries:
            calculate_queue_positions()

        conditions = self.lock_conditions(queries)
        assert len(conditions) == 3, conditions
        idlists = [re.search(r"IN \(([^)]*)\)", condition) for condition in conditions]
        lockedids = [int(taskid) for idlist in idlists if idlist is not None for taskid in idlist[1].split(",")]
        assert lockedids == sorted(task.id for task in self.tasks), lockedids

    def test_a_task_that_finishes_before_the_lock_keeps_its_row_as_it_is(self) -> None:
        finishes = self.tasks[2]
        Task.objects.filter(pk=finishes.pk).update(queuepos_relative=77)
        realqueued = Task.queued
        calls = 0

        def queued_then_finish() -> models.QuerySet[Task]:
            # The first call is the read of the ids. The task finishes after that read: this
            # queryset selects the rows by id, and thus it still returns the id of the task.
            nonlocal calls
            calls += 1
            if calls > 1:
                return realqueued()
            ids = list(realqueued().values_list("id", flat=True))
            Task.objects.filter(pk=finishes.pk).update(finishtimestamp=timezone.now())
            return Task.objects.filter(id__in=ids)

        with mock.patch.object(Task, "queued", staticmethod(queued_then_finish)):
            calculate_queue_positions()

        finishes.refresh_from_db()
        assert finishes.queuepos_relative == 77, finishes.queuepos_relative
        positions = sorted(
            position
            for position in Task.objects.filter(finishtimestamp__isnull=True).values_list(
                "queuepos_relative", flat=True
            )
            if position is not None
        )
        assert len(positions) == 4, positions
        assert positions == list(range(positions[0], positions[0] + 4)), positions

    def test_a_task_submitted_before_the_lock_is_in_the_same_pass(self) -> None:
        realqueued = Task.queued
        submitted: list[Task] = []

        def queued_then_submit() -> models.QuerySet[Task]:
            # The first call is the first read of the ids. A submission commits after that read,
            # with a provisional position that a task of this pass can get also.
            if submitted:
                return realqueued()
            ids = list(realqueued().values_list("id", flat=True))
            submitted.append(Task.objects.create(user=self.user, ra=1.0, dec=2.0, queuepos_relative=2))
            return Task.objects.filter(id__in=ids)

        with mock.patch.object(Task, "queued", staticmethod(queued_then_submit)):
            calculate_queue_positions()

        positions = sorted(Task.objects.values_list("queuepos_relative", flat=True), key=lambda pos: (pos is None, pos))
        assert None not in positions, positions
        assert len(set(positions)) == 6, f"duplicate queue positions: {positions}"

    def test_a_new_row_with_a_lower_id_than_a_locked_row_gets_no_lock(self) -> None:
        # Two submissions can commit in the opposite order of their ids. A lock on the lower id
        # after the higher id is out of order, so the task waits for the next pass.
        late = self.tasks[1]
        Task.objects.filter(pk=late.pk).update(queuepos_relative=77)
        realqueued = Task.queued
        calls = 0

        def queued_without_the_late_row_at_first() -> models.QuerySet[Task]:
            nonlocal calls
            calls += 1
            return realqueued().exclude(pk=late.pk) if calls == 1 else realqueued()

        with (
            mock.patch.object(Task, "queued", staticmethod(queued_without_the_late_row_at_first)),
            CaptureQueriesContext(connection) as queries,
        ):
            calculate_queue_positions()

        late.refresh_from_db()
        assert late.queuepos_relative == 77, late.queuepos_relative
        assert len(self.lock_statements(queries)) <= 1, self.lock_statements(queries)
        others = Task.objects.exclude(pk=late.pk).values_list("queuepos_relative", flat=True)
        assert len({position for position in others if position is not None}) == 4, list(others)


class ProcessTimeoutTests(TestCase):
    # time.sleep as the target rather than a helper defined here: the default start method on this
    # platform is spawn, and a child that re-imports this module dies on AppRegistryNotReady before
    # it can overrun, which would make the timeout test pass for the wrong reason

    def test_the_render_process_is_spawned_not_forked(self) -> None:
        """The live caller is a view inside a mod_wsgi worker thread.

        fork() there copies only the calling thread but all of the memory, so a lock another
        thread held at that instant is held forever in the child -- which then deadlocks on first
        touching whatever it guards, and for an import-heavy child that is the import machinery.
        The platform default hid this: macOS spawns and Linux uses forkserver.
        """
        captured = []

        with mock.patch.object(
            misc, "run_process_with_timeout", side_effect=lambda proc, _timeout: captured.append(proc)
        ):
            misc.make_pdf_plot(
                localresultfile=Path("/nonexistent/job00001.txt"),
                taskid=1,
                outputpath=Path("/nonexistent/job00001.pdf"),
            )

        assert len(captured) == 1, captured
        # the class, not the constant: this is what was actually handed to the runner
        assert type(captured[0]).__name__ == "SpawnProcess", type(captured[0]).__name__

    def test_a_process_that_finishes_reports_success(self) -> None:
        assert misc.run_process_with_timeout(Process(target=time.sleep, args=(0,)), timeout=30.0) is True

    def test_an_overrunning_process_is_killed_and_reports_failure(self) -> None:
        """The whole point: taskpdfplot forks matplotlib and used to join() it without a deadline.

        A result file that made plot_atlas_fp hang therefore held a mod_wsgi worker thread for as
        long as the process lived, and enough of them exhausted the pool.
        """
        proc = Process(target=time.sleep, args=(300,))

        started = time.monotonic()
        completed = misc.run_process_with_timeout(proc, timeout=0.5)
        elapsed = time.monotonic() - started

        assert completed is False
        assert elapsed < 30.0, f"took {elapsed:.1f}s, so it waited for the child rather than killing it"

        # run_process_with_timeout closed the handle, which Process.close() only permits once the
        # process has actually exited -- so a closed handle is the proof that the child was reaped
        try:
            proc.is_alive()
        except ValueError:
            return
        msg = "the process handle is still open, so the child was never reaped"
        raise AssertionError(msg)

    def test_a_process_that_dies_reports_neither_success_nor_a_timeout(self) -> None:
        # a child that a signal or an error ends can leave a truncated PDF, or no PDF from a good
        # data file. Neither of them is a result of the data file.
        assert misc.run_process_with_timeout(Process(target=os._exit, args=(1,)), timeout=30.0) is None

    def test_a_plotter_error_leaves_no_output_file(self) -> None:
        # the plotter can raise after it wrote a part of the PDF, and that part must not go public
        from atlasserver import plot_atlas_fp

        def partial_plot(outputpath: Path, error: Exception) -> mock.Mock:
            def plot() -> None:
                outputpath.write_bytes(b"%PDF-1.4 truncated")
                raise error

            return mock.Mock(plot=plot)

        with tempfile.TemporaryDirectory() as tmpdir:
            outputpath = Path(tmpdir, "job00001.pdf")

            with mock.patch.object(
                plot_atlas_fp, "plotter", side_effect=lambda **_kwargs: partial_plot(outputpath, ValueError("no rows"))
            ):
                misc.make_pdf_plot_worker(Path(tmpdir, "job00001.txt"), 1, outputpath)
            assert not outputpath.exists(), "the part of the PDF stayed after a plotter error"

            # a full disk is not a property of the data file, so the child must not exit with 0
            raised = False
            with mock.patch.object(
                plot_atlas_fp, "plotter", side_effect=lambda **_kwargs: partial_plot(outputpath, OSError("disk"))
            ):
                try:
                    misc.make_pdf_plot_worker(Path(tmpdir, "job00001.txt"), 1, outputpath)
                except OSError:
                    raised = True
            assert raised, "the worker hid an OSError, so the child exits with 0"
            assert not outputpath.exists(), "the part of the PDF stayed after an OSError"


def matplotlib_accepts(path: Path) -> bool:
    """Whether matplotlib would infer a usable format from this filename.

    plot_atlas_fp reaches savefig with whatever path it is handed, so the check that matters is
    the one matplotlib itself performs on the extension.
    """
    import matplotlib as mpl

    mpl.use("Agg")
    from matplotlib.figure import Figure

    return path.suffix.lstrip(".").lower() in Figure().canvas.get_supported_filetypes()


class PdfPlotViewTests(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create_user(username="pdfuser", email="pdf@example.com", password=None)
        self.task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        # the record of a failed render is in a locmem cache that outlives the rollback of the
        # database, and the task ids repeat between tests
        caches["taskderived"].clear()

    def tearDown(self) -> None:
        caches["taskderived"].clear()

    @contextlib.contextmanager
    def result_file(self):
        """Give the task a result file but no PDF, so the view has to generate one."""
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{self.task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.touch()
            yield

    def test_the_render_path_is_still_named_as_a_pdf(self) -> None:
        """plot_atlas_fp calls plt.savefig(path) with no explicit format.

        Matplotlib infers the format from the extension, so a private render path whose final
        suffix was not .pdf made it infer an unsupported one. The worker caught the resulting
        ValueError, the child exited cleanly, and the view answered 404 having rendered nothing --
        which no mocked test noticed, because the mock never reaches matplotlib.
        """
        captured = {}

        def capture(**kwargs):
            captured.update(kwargs)
            return False

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=capture):
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        outputpath = captured.get("outputpath")
        assert outputpath is not None, captured
        assert outputpath.suffix == ".pdf", outputpath
        # and matplotlib itself has to accept it, which is the property that actually broke
        assert matplotlib_accepts(outputpath), outputpath

    def test_the_render_path_is_unique_per_request(self) -> None:
        # two concurrent renders must not share a path, or one truncates the other's output
        seen = []

        def capture(**kwargs):
            seen.append(kwargs["outputpath"])
            return False

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=capture):
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            # without the record of the timeout, which prevents the second render
            caches["taskderived"].delete(misc.pdfplot_failed_cachekey(self.task.id))
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert len(seen) == 2, seen
        assert seen[0] != seen[1], seen

    def test_a_timed_out_render_returns_503_rather_than_404(self) -> None:
        # 404 would tell the client the plot does not exist, when in fact it is only slow, and
        # nothing retries a 404
        with self.result_file(), mock.patch.object(views, "make_pdf_plot", return_value=False):
            response = self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert response.status_code == 503, response.status_code
        assert response["Retry-After"] == str(views.PDF_PLOT_DIED_SECONDS)

    def test_the_answer_stays_503_until_a_new_render_is_permitted(self) -> None:
        # a script can read a 404 as final, and a later render can succeed
        url = reverse("taskpdfplot", args=[self.task.id])
        now = time.time()
        for completed in (False, None):
            with (
                self.subTest(completed=completed),
                self.result_file(),
                mock.patch.object(views, "make_pdf_plot", return_value=completed) as render,
                mock.patch.object(views.time, "time", return_value=now) as clock,
                self.assertLogs("atlasserver", level="WARNING"),
            ):
                first = self.client.get(url)
                clock.return_value = now + 100.0
                second = self.client.get(url)

                assert (first.status_code, second.status_code) == (503, 503)
                waits = [int(response["Retry-After"]) for response in (first, second)]
                assert waits == [views.PDF_PLOT_DIED_SECONDS, views.PDF_PLOT_DIED_SECONDS - 100], waits
                assert "still being generated" not in second.content.decode()
                assert render.call_count == 1, render.call_count

                # a plot that exists goes to the client, also with a record of a failure
                pdfpath = Path(settings.STATIC_ROOT, f"{self.task.localresultfileprefix()}.pdf")
                pdfpath.write_bytes(b"%PDF-1.4 complete")
                assert self.client.get(url).status_code in {200, 302}
                pdfpath.unlink()

                self.task.forget_derived_cache()
                assert self.client.get(url).status_code == 503
                assert render.call_count == 2, render.call_count
            caches["taskderived"].clear()

    def test_a_timed_out_render_is_not_repeated_immediately(self) -> None:
        # the view needs no credentials, and each render holds a worker until the time limit
        with self.result_file(), mock.patch.object(views, "make_pdf_plot", return_value=False) as render:
            for _ in range(3):
                self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert render.call_count == 1, render.call_count

    def test_the_render_limit_is_below_the_request_limit_of_the_web_server(self) -> None:
        # mod_wsgi-express stops a worker with a request of 60 seconds
        assert misc.PDF_PLOT_TIMEOUT_SECONDS + misc.TERMINATE_GRACE_SECONDS < 60

    def test_only_one_render_runs_at_a_time_for_a_task(self) -> None:
        """The queue page links a PDF for every finished task, so concurrent hits are routine.

        Without the lock each one forks its own matplotlib for the same missing file.
        """
        concurrent: list[int] = []

        def render_while_reentering(*_args: t.Any, **_kwargs: t.Any) -> bool:
            # a second request arriving while this one is rendering must not start its own
            concurrent.append(self.client.get(reverse("taskpdfplot", args=[self.task.id])).status_code)
            return False

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=render_while_reentering):
            response = self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert response.status_code == 503, response.status_code
        assert concurrent == [503], concurrent

    def test_the_lock_is_released_when_a_render_finishes(self) -> None:
        # a lock left behind would make the task's plot unavailable until it counted as abandoned
        with self.result_file(), mock.patch.object(views, "make_pdf_plot", return_value=False):
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        with locks.try_lock(f"pdfplot-lock-{self.task.id}") as held:
            assert held, "the per-task lock was left behind"

    def test_a_render_that_makes_no_file_is_not_repeated(self) -> None:
        """The view needs no credentials, and a render starts a new interpreter with matplotlib.

        A result file whose rows the plotter refuses gives no PDF each time. Without a record of
        the failure, each request for it starts a new render, and a loop of such requests keeps
        the render slots of the site busy.
        """
        renders: list[None] = []

        def render_nothing(**_kwargs: t.Any) -> bool:
            renders.append(None)
            return True

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=render_nothing):
            first = self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            second = self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert first.status_code == 404, first.status_code
        assert second.status_code == 404, second.status_code
        assert len(renders) == 1, f"{len(renders)} renders for one result file that gives no PDF"

    def test_forgetting_the_derived_cache_permits_a_new_render(self) -> None:
        renders: list[None] = []

        def render_nothing(**_kwargs: t.Any) -> bool:
            renders.append(None)
            return True

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=render_nothing):
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            self.task.forget_derived_cache()
            self.client.get(reverse("taskpdfplot", args=[self.task.id]))

        assert len(renders) == 2, renders

    def test_an_empty_render_is_not_published(self) -> None:
        # the web server serves a zero-byte PDF at the public path for ever, and no request renders it again
        def render_empty(**kwargs: t.Any) -> bool:
            kwargs["outputpath"].touch()
            return True

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=render_empty):
            response = self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            pdfpath = Path(settings.STATIC_ROOT, f"{self.task.localresultfileprefix()}.pdf")
            assert not pdfpath.exists(), "the view published the empty render"
            leftovers = list(pdfpath.parent.glob("*.partial.pdf"))

        assert response.status_code == 404, response.status_code
        assert not leftovers, leftovers

    def test_a_render_that_died_publishes_nothing_and_waits_only_a_short_time(self) -> None:
        """A child that a signal ended (for example the OOM killer) says nothing about the data file.

        The 24-hour record of a failed render would then refuse a good data file for a day. No
        record at all would start a new render on each anonymous request.
        """

        def render_and_die(**kwargs: t.Any) -> None:
            kwargs["outputpath"].write_bytes(b"%PDF-1.4 truncated")

        cache = caches["taskderived"]
        before = time.time()
        with (
            self.result_file(),
            mock.patch.object(views, "make_pdf_plot", side_effect=render_and_die),
            mock.patch.object(cache, "set", wraps=cache.set) as cacheset,
            self.assertLogs("atlasserver", level="WARNING") as logs,
        ):
            response = self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            pdfpath = Path(settings.STATIC_ROOT, f"{self.task.localresultfileprefix()}.pdf")
            assert not pdfpath.exists(), "the view published the render of a child that died"

        assert response.status_code == 503, response.status_code
        cacheset.assert_called_once_with(
            misc.pdfplot_failed_cachekey(self.task.id), mock.ANY, timeout=views.PDF_PLOT_DIED_SECONDS
        )
        wait = cacheset.call_args.args[1] - before
        assert views.PDF_PLOT_DIED_SECONDS <= wait < views.PDF_PLOT_DIED_SECONDS + 60, wait
        assert views.PDF_PLOT_DIED_SECONDS < views.PDF_PLOT_FAILURE_SECONDS
        assert any("died" in line for line in logs.output), logs.output

    def test_a_task_deleted_during_the_render_gets_no_pdf(self) -> None:
        """Task.delete removes the files before the render ends, and the web server serves results without Django.

        A rename after the delete would publish the plot of a deleted task at its static path.
        """

        def render_then_delete(**kwargs: t.Any) -> bool:
            kwargs["outputpath"].write_bytes(b"%PDF-1.4 complete")
            Task.objects.get(id=self.task.id).delete()
            return True

        with self.result_file(), mock.patch.object(views, "make_pdf_plot", side_effect=render_then_delete):
            response = self.client.get(reverse("taskpdfplot", args=[self.task.id]))
            pdfpath = Path(settings.STATIC_ROOT, f"{self.task.localresultfileprefix()}.pdf")
            assert not pdfpath.exists(), "the view published the plot of a deleted task"
            leftovers = list(pdfpath.parent.glob("*.partial.pdf"))

        assert response.status_code == 404, response.status_code
        assert not leftovers, leftovers
        assert not caches["taskderived"].get(misc.pdfplot_failed_cachekey(self.task.id))

    def test_a_stack_request_gets_no_render_and_no_plot_url(self) -> None:
        # the data file of a stack request is the output of the stack script, not a light curve
        stack = Task.objects.create(
            user=self.user, mpc_name="Ceres", request_type=Task.RequestType.IMGSTACK, finishtimestamp=timezone.now()
        )

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{stack.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.write_text("stack_rock.sh output\n", encoding="utf-8")
            with mock.patch.object(views, "make_pdf_plot") as render:
                response = self.client.get(reverse("taskpdfplot", args=[stack.id]))
            self.client.force_login(self.user)
            detail = self.client.get(reverse("task-detail", args=[stack.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 404, response.status_code
        render.assert_not_called()
        assert detail.json()["pdfplot_url"] is None, detail.json()["pdfplot_url"]


class RegistrationVerificationTests(TestCase):
    """Registration used to log the new account straight in without proving the address."""

    credentials = {"username": "newcomer", "password1": "a-long-test-password", "password2": "a-long-test-password"}

    def setUp(self) -> None:
        # the resend endpoint rate-limits per address through the throttle cache, and locmem is not
        # reset between tests, so without this one test's resend silently suppresses the next one's
        caches["throttle"].clear()

    def register(self, email: str = "newcomer@example.com") -> t.Any:
        return self.client.post(reverse("register"), {**self.credentials, "email": email})

    def password(self) -> dict[str, str]:
        """Return the form data of the activation: the password that the registrant chose."""
        return {"password": self.credentials["password1"]}

    def verification_link(self) -> str:
        assert len(django_mail.outbox) == 1, django_mail.outbox
        match = re.search(r"https?://\S+/verify/\S+", str(django_mail.outbox[0].body))
        assert match is not None, django_mail.outbox[0].body
        return match.group(0)

    def test_registering_creates_an_inactive_account_and_sends_a_link(self) -> None:
        response = self.register()

        assert response.status_code == 200, response.status_code
        user = User.objects.get(username="newcomer")
        assert user.is_active is False
        assert django_mail.outbox[0].to == ["newcomer@example.com"]

    def test_registering_no_longer_logs_you_straight_in(self) -> None:
        self.register()
        assert "_auth_user_id" not in self.client.session

    def test_an_unverified_account_cannot_log_in(self) -> None:
        self.register()

        loggedin = self.client.login(username="newcomer", password=self.credentials["password1"])

        assert loggedin is False

    def test_following_the_link_activates_and_logs_in(self) -> None:
        self.register()

        response = self.client.post(self.verification_link(), self.password())

        assert response.status_code == 302, response.status_code
        assert User.objects.get(username="newcomer").is_active is True
        assert "_auth_user_id" in self.client.session

    def test_a_link_cannot_be_used_twice(self) -> None:
        # is_active is part of the token hash, so activation invalidates the link with no state kept
        self.register()
        link = self.verification_link()
        self.client.post(link, self.password())
        self.client.logout()

        response = self.client.post(link, self.password())

        assert response.status_code == 400, response.status_code

    def test_a_decodable_but_non_numeric_uid_is_an_invalid_link_not_a_500(self) -> None:
        # "YWJj" is valid base64 and decodes cleanly to "abc"; it was the integer primary-key
        # lookup that then raised, outside the block guarding the decode
        response = self.client.post(reverse("verify_email", kwargs={"uidb64": "YWJj", "token": "aaa-bbb"}))

        assert response.status_code == 400, response.status_code

    def test_a_tampered_token_is_rejected(self) -> None:
        self.register()
        link = self.verification_link()

        response = self.client.post(link[:-4] + "beef/")

        assert response.status_code == 400, response.status_code
        assert User.objects.get(username="newcomer").is_active is False

    def test_a_verification_link_is_not_a_password_reset_link(self) -> None:
        # separate key salts, so a token issued for one purpose cannot be replayed for the other
        from django.contrib.auth.tokens import default_token_generator

        self.register()
        user = User.objects.get(username="newcomer")
        token = verification.token_generator.make_token(user)

        assert not default_token_generator.check_token(user, token)

    def test_resend_issues_a_fresh_link(self) -> None:
        self.register()
        django_mail.outbox.clear()

        response = self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        assert response.status_code == 200
        assert len(django_mail.outbox) == 1
        assert self.client.post(self.verification_link(), self.password()).status_code == 302

    def test_resend_says_the_same_thing_whether_or_not_the_account_exists(self) -> None:
        # whether an address has an account here is not something a stranger should be able to probe
        self.register()
        django_mail.outbox.clear()

        withaccount = self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})
        sentforknown = len(django_mail.outbox)
        django_mail.outbox.clear()

        noaccount = self.client.post(reverse("resend_verification"), {"email": "nobody@example.com"})

        assert withaccount.status_code == noaccount.status_code == 200
        assert "on its way" in withaccount.content.decode()
        assert "on its way" in noaccount.content.decode(), "the two responses must be indistinguishable"
        assert sentforknown == 1, "no link was sent to the address that does have an unverified account"
        assert not django_mail.outbox, "mail was sent for an address with no unverified account"

    def test_resend_is_rate_limited_per_address(self) -> None:
        # otherwise this endpoint mails any address with an unverified account as fast as it is
        # asked to, which makes the server an amplifier for flooding that inbox
        self.register()
        django_mail.outbox.clear()

        for _ in range(3):
            self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        assert len(django_mail.outbox) == 1, len(django_mail.outbox)

    def test_a_failed_resend_does_not_use_the_permit_of_the_address(self) -> None:
        self.register()
        django_mail.outbox.clear()

        with mock.patch.object(views, "send_verification_email", side_effect=OSError("no mail server")):
            failed = self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})
        second = self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        assert "on its way" in failed.content.decode()
        assert "on its way" in second.content.decode()
        assert len(django_mail.outbox) == 1, "the second request sent no mail"

    def test_a_rate_limited_resend_still_looks_the_same(self) -> None:
        self.register()
        self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        response = self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        assert response.status_code == 200
        assert "on its way" in response.content.decode()

    def test_resend_is_rate_limited_per_client_address(self) -> None:
        # Each posted address writes one entry to the throttle cache. A full cache deletes a third
        # of all its entries at random, and these include the login-failure counters.
        # The counter of the client address is common to each test that posts from 127.0.0.1.
        self.addCleanup(caches["throttle"].clear)
        limit = views.RESEND_VERIFICATION_WINDOW_LIMIT
        for number in range(limit):
            response = self.client.post(reverse("resend_verification"), {"email": f"probe{number}@example.com"})
            assert response.status_code == 200, response.status_code

        with mock.patch.object(views, "take_send_permit", wraps=views.take_send_permit) as permit:
            blocked = self.client.post(reverse("resend_verification"), {"email": "onemore@example.com"})

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(views.RESEND_VERIFICATION_WINDOW_SECONDS))
        assert "on its way" not in blocked.content.decode()
        assert "Too many verification requests" in blocked.content.decode()
        permit.assert_not_called()
        emailkey = hashlib.sha256(b"onemore@example.com").hexdigest()
        assert caches["throttle"].get(f"resendverification-{emailkey}") is None

    def test_the_registration_window_does_not_restart_on_each_attempt(self) -> None:
        """A fixed window, not a rolling one.

        cache.incr() rewrites the value with the cache's *default* timeout rather than the
        remaining one, so counting with it both shortened the window and renewed it on every
        attempt -- a client that kept trying kept extending its own block indefinitely.
        """
        # distinct usernames, because the limiter counts submissions that pass validation and a
        # repeated username fails on the second one
        for n in range(views.REGISTRATION_WINDOW_LIMIT):
            self.client.post(
                reverse("register"), {**self.credentials, "username": f"newcomer{n}", "email": f"a{n}@example.com"}
            )

        # the same key the view derives, so this reads what the view actually wrote
        clientkey = f"registration-{hashlib.sha256(b'127.0.0.1').hexdigest()}"
        count, started = caches["throttle"].get(clientkey)
        assert count == views.REGISTRATION_WINDOW_LIMIT, count

        # a further attempt counts, but must not move the window's start
        self.client.post(
            reverse("register"), {**self.credentials, "username": "another", "email": "another@example.com"}
        )
        count_after, started_after = caches["throttle"].get(clientkey)

        assert count_after == count + 1
        assert started_after == started, "the window restarted, so a persistent caller renews it"

    def test_a_window_from_another_boot_does_not_lock_the_client_out(self) -> None:
        """The stored start is a wall clock, and an impossible elapsed time restarts the window.

        It was time.monotonic(), whose epoch does not survive a reboot -- and the value goes into a
        file-based cache that does. A start from the previous boot reads as being in the future, so
        the timeout below was computed as the machine's former uptime and a shared address stayed
        blocked for as long as the host had been up.
        """
        clientkey = f"registration-{hashlib.sha256(b'127.0.0.1').hexdigest()}"
        # as a pre-reboot entry looks: a start far in the future, at the limit
        caches["throttle"].set(
            clientkey,
            (views.REGISTRATION_WINDOW_LIMIT, time.time() + 3_000_000),
            timeout=views.REGISTRATION_WINDOW_SECONDS,
        )

        response = self.client.post(reverse("register"), {**self.credentials, "email": "afterreboot@example.com"})

        assert "wait a few minutes" not in response.content.decode().lower(), "a stale window blocked a new client"
        count, started = caches["throttle"].get(clientkey)
        assert count == 1, count
        assert started <= time.time(), "the window still starts in the future"

    def test_the_taken_address_answer_is_rate_limited(self) -> None:
        """The "that address is already registered" reply is an enumeration oracle.

        The limiter used to sit inside `if form.is_valid():`, and RegistrationForm.clean_email is
        what makes the form invalid -- so the one reply worth probing for was the one reply that
        never spent the budget.
        """
        User.objects.create_user(username="already", email="taken@example.com", password=None)

        # the view reads the limit at call time, so three attempts prove the boundary that twenty
        # would, at a seventh of the cost
        with mock.patch.object(views, "REGISTRATION_ATTEMPT_LIMIT", 3):
            for attempt in range(3):
                response = self.register(email="taken@example.com")
                assert "already exists" in response.content.decode(), attempt

            blocked = self.register(email="taken@example.com")
        page = blocked.content.decode()

        assert "Too many registration attempts" in page, page
        assert "already exists" not in page, "the rate-limited page still answers the probe"

    def test_the_attempt_limit_answers_429_and_keeps_what_was_typed(self) -> None:
        # a 200 reads as an ordinary page render in the access log, and a blank form makes a
        # caller behind a shared institute address retype everything
        User.objects.create_user(username="already2", email="taken2@example.com", password=None)
        with mock.patch.object(views, "REGISTRATION_ATTEMPT_LIMIT", 3):
            for _ in range(3):
                self.register(email="taken2@example.com")

            blocked = self.register(email="taken2@example.com")
        page = blocked.content.decode()

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(views.REGISTRATION_WINDOW_SECONDS))
        assert "taken2@example.com" in page, "the address the caller typed was thrown away"
        assert "already exists" not in page, "the rate-limited page still answers the probe"

    def test_a_rejected_submission_does_not_spend_the_mail_budget(self) -> None:
        # the two budgets bound different things: one the outgoing mail, one the probes. A
        # mistyped password must not use up a colleague's registration.
        for _ in range(views.REGISTRATION_WINDOW_LIMIT + 1):
            self.client.post(reverse("register"), {**self.credentials, "password2": "mismatch", "email": "a@b.com"})

        response = self.register(email="fresh@example.com")

        assert "wait a few minutes" not in response.content.decode().lower()
        assert User.objects.filter(username="newcomer").exists()

    def test_losing_the_race_for_a_username_says_so(self) -> None:
        # username is unique too, and the handler used to report every integrity error as an email
        # collision -- telling the user an address they can still have is taken
        User.objects.create_user(username="newcomer", email="someoneelse@example.com", password=None)

        with mock.patch.object(views, "email_is_taken", return_value=False):
            response = self.client.post(reverse("register"), {**self.credentials, "email": "mine@example.com"})

        content = response.content.decode().lower()
        assert "username already exists" in content, content
        assert "email address already exists" not in content, "a username clash was blamed on the address"

    def test_a_failed_verification_email_creates_no_account(self) -> None:
        # the address and username would otherwise be taken by a row nobody can log into, verify
        # or recover, leaving the person unable even to register again
        # patched on views, not on verification: views imports the name directly, so patching it
        # at the definition site leaves the already-bound reference in place and the test passes
        # for the wrong reason
        with (
            mock.patch.object(views, "send_verification_email", side_effect=OSError("smtp down")),
            self.assertLogs("atlasserver.forcephot.views", level="ERROR"),
        ):
            response = self.client.post(reverse("register"), {**self.credentials, "email": "doomed@example.com"})

        assert response.status_code == 200, response.status_code
        assert not User.objects.filter(username="newcomer").exists(), "the account survived a failed send"
        assert "could not send the verification email" in response.content.decode().lower()

    def test_losing_the_race_for_an_address_says_so(self) -> None:
        """The race migration 0005 exists for, reported as what it is.

        clean_email() checks the address and the save happens later, so the loser used to be told
        the verification email could not be sent and to try again in a few minutes -- advice that
        can never succeed, because the address is now permanently taken.
        """
        User.objects.create_user(username="incumbent", email="contested@example.com", password=None)

        with mock.patch.object(views, "email_is_taken", return_value=False):
            response = self.client.post(reverse("register"), {**self.credentials, "email": "contested@example.com"})

        assert response.status_code == 200, response.status_code
        assert not User.objects.filter(username="newcomer").exists()
        content = response.content.decode().lower()
        assert "already exists" in content, content
        assert "could not send" not in content, "the duplicate was reported as a mail failure"

    def test_a_failed_confirmation_send_does_not_500(self) -> None:
        # an unreachable relay is temporary; it should not take a plain form post out as a 500
        user = User.objects.create_user(username="changer", email="changer@example.com", password="pw-for-the-test")
        self.client.force_login(user)

        with (
            mock.patch.object(views, "send_email_change_confirmation", side_effect=OSError("smtp down")),
            self.assertLogs("atlasserver.forcephot.views", level="ERROR"),
        ):
            response = self.client.post(
                reverse("email_change"), {"password": "pw-for-the-test", "new_email": "fresh@example.com"}
            )

        assert response.status_code == 200, response.status_code
        assert "could not send the confirmation email" in response.content.decode().lower()

    def test_resend_does_nothing_for_an_already_active_account(self) -> None:
        User.objects.create_user(username="active", email="active@example.com", password=None)
        django_mail.outbox.clear()

        self.client.post(reverse("resend_verification"), {"email": "active@example.com"})

        assert not django_mail.outbox

    @override_settings(SITE_ORIGIN="https://fallingstar-data.com")
    def test_the_link_ignores_the_host_header_when_an_origin_is_configured(self) -> None:
        """A link in this mail must not be built from the Host header.

        Pinning ALLOWED_HOSTS is not the protection it looks like: it holds wildcard entries, so
        every subdomain of qub.ac.uk and fallingstar-data.com passes validation. Anyone able to
        serve one of those could register with a victim's address, aim the Host at their own
        server, and be handed the victim's token when the victim opened the link.
        """
        self.client.post(
            reverse("register"),
            {**self.credentials, "email": "newcomer@example.com"},
            HTTP_HOST="evil.fallingstar-data.com",
        )

        body = str(django_mail.outbox[0].body)
        assert "https://fallingstar-data.com/" in body, body
        assert "evil.fallingstar-data.com" not in body, "the link followed the Host header"
        assert "evil.fallingstar-data.com" not in django_mail.outbox[0].subject

    @override_settings(SITE_ORIGIN="")
    def test_the_link_falls_back_to_the_request_without_a_configured_origin(self) -> None:
        # development runs without one and must keep working. Overridden rather than read from the
        # ambient settings: CI sets ATLASSERVER_SITE_ORIGIN for the deploy smoke test, so asserting
        # on what happens to be configured made this test depend on the environment running it.
        self.register()

        assert "http://testserver/" in str(django_mail.outbox[0].body)

    def test_no_analytics_on_pages_whose_url_carries_a_token(self) -> None:
        """gtag('config') reports a page view at the current location.

        On these pages that location is the link itself, so the bearer token would be handed to
        Google Analytics -- and anyone able to read that data could fetch the same URL, pick up a
        CSRF cookie and post the confirmation. Django's own password reset sidesteps this by moving
        its token out of the URL; these pages keep it there and opt out of analytics instead.
        """
        self.register()
        link = self.verification_link()

        for response, description in (
            (self.client.get(link), "the confirmation page"),
            (self.client.get(link[:-4] + "beef/"), "the invalid-link page"),
            (self.client.post(link[:-4] + "beef/"), "the invalid-link page on POST"),
        ):
            body = response.content.decode()
            assert "gtag(" not in body, f"{description} reports the token to analytics"
            assert "googletagmanager" not in body, f"{description} loads the analytics script"

    def test_ordinary_pages_still_report_analytics(self) -> None:
        # the opt-out has to be confined to the token pages, or it silently disables analytics
        body = self.client.get(reverse("index")).content.decode()

        assert "gtag(" in body
        assert "googletagmanager" in body

    def test_a_get_on_the_verification_link_activates_nothing(self) -> None:
        """Link scanners fetch every URL in an incoming message.

        If a GET activated the account, an attacker could register with someone else's address and
        have that person's own mail gateway complete the ownership proof for them -- then log in
        with the password the attacker chose.
        """
        self.register()
        link = self.verification_link()

        response = self.client.get(link)

        assert response.status_code == 200, response.status_code
        assert User.objects.get(username="newcomer").is_active is False, "a GET activated the account"
        assert "_auth_user_id" not in self.client.session, "a GET logged the fetcher in"

    def test_the_get_offers_a_form_that_completes_the_verification(self) -> None:
        # the page a scanner cannot use has to be one the person can
        self.register()
        link = self.verification_link()

        self.client.get(link)
        response = self.client.post(link, self.password())

        assert response.status_code == 302, response.status_code
        assert User.objects.get(username="newcomer").is_active is True

    def test_resend_will_not_reactivate_an_account_an_admin_disabled(self) -> None:
        """Unchecking is_active is how an account is disabled, not only how one awaits verification.

        Treating the two as one state would make verification a way back in for a disabled account.
        A PendingEmailVerification row is what tells them apart.
        """
        disabled = User.objects.create_user(username="banned", email="banned@example.com", password=None)
        disabled.last_login = timezone.now()
        disabled.is_active = False
        disabled.save()
        django_mail.outbox.clear()

        self.client.post(reverse("resend_verification"), {"email": "banned@example.com"})

        assert not django_mail.outbox, "a disabled account was sent a link that would reactivate it"

    def test_resend_will_not_reactivate_an_account_disabled_before_its_first_login(self) -> None:
        """The case the old last_login heuristic could not see.

        An account created by createsuperuser or in the admin, or one that only ever used an API
        token, has a null last_login while perfectly active. Disable it and the heuristic read it
        as merely unverified, so anyone holding that mailbox could ask for a link and undo the
        disable. It has no PendingEmailVerification row, because it never registered.
        """
        disabled = User.objects.create_user(username="madeinadmin", email="admin-made@example.com", password=None)
        assert disabled.last_login is None
        disabled.is_active = False
        disabled.save()
        django_mail.outbox.clear()

        self.client.post(reverse("resend_verification"), {"email": "admin-made@example.com"})

        assert not django_mail.outbox, "an account disabled before its first login was sent a link"

    def test_registering_records_that_the_account_is_awaiting_verification(self) -> None:
        # the marker is the whole state, so it has to exist for the flow to work at all
        self.register()

        user = User.objects.get(username="newcomer")
        assert PendingEmailVerification.objects.filter(user=user).exists()

    def test_activating_in_the_admin_also_clears_the_marker(self) -> None:
        """verify_email is not the only way an account becomes active.

        An administrator ticking is_active is the usual answer to "I never got the email". If that
        left the marker behind, disabling the account later would classify it as unverified again
        and the resend path would hand out a link that undoes the disable.
        """
        self.register()
        user = User.objects.get(username="newcomer")

        user.is_active = True
        user.save()

        assert not PendingEmailVerification.objects.filter(user=user).exists()

        # and the disable that follows must stick
        user.is_active = False
        user.save()
        django_mail.outbox.clear()
        self.client.post(reverse("resend_verification"), {"email": "newcomer@example.com"})

        assert not django_mail.outbox, "an admin-activated then disabled account was sent a link"

    def test_logging_in_does_not_disturb_the_marker(self) -> None:
        # login() saves with update_fields=["last_login"], and the handler skips those; an
        # unverified account cannot log in anyway, so the marker must survive an unrelated save
        self.register()
        user = User.objects.get(username="newcomer")

        user.save(update_fields=["last_login"])

        assert PendingEmailVerification.objects.filter(user=user).exists()

    def test_verifying_clears_the_marker(self) -> None:
        # leaving it behind would let a later resend issue links for an account that is already
        # active and verified
        self.register()
        self.client.post(self.verification_link(), self.password())

        user = User.objects.get(username="newcomer")
        assert user.is_active is True
        assert not PendingEmailVerification.objects.filter(user=user).exists()

    def test_the_token_url_referrer_policy_hides_the_token_but_not_the_origin(self) -> None:
        """Every response at a verification URL, whatever it turns out to be.

        Opting the page out of analytics stops it reporting its own location, but the page still
        carries the site navigation, and following any of it would send this URL as the Referer
        under the default same-origin policy -- to a page that does run analytics, where
        document.referrer would hand the token to somebody who could replay it. strict-origin trims
        the Referer to scheme and host, which the token never appears in.

        Exactly strict-origin, and in particular never no-referrer, which reads like a stronger
        spelling of the same protection but broke activation for every real browser: the referrer
        policy of the page hosting a form also governs the Origin header of its submission, and
        under no-referrer the Fetch spec serialises Origin as "null" even for a same-origin POST.
        Django's CSRF middleware matches a present Origin header against the trusted origins,
        which "null" never is, so the activation button answered 403. The test client does not
        emulate referrer policy -- it never sends the null Origin a browser would -- so this
        assertion on the served header is what stands in for that browser behaviour.
        """
        self.register()
        link = self.verification_link()

        offered = self.client.get(link)
        assert offered.status_code == 200, offered.status_code
        assert offered["Referrer-Policy"] == "strict-origin"

        confirmed = self.client.post(link, self.password())
        assert confirmed.status_code == 302, confirmed.status_code
        assert confirmed["Referrer-Policy"] == "strict-origin"

        # and the invalid-link page, which is served at the same URL once the link is spent
        spent = self.client.post(link, self.password())
        assert spent.status_code == 400, spent.status_code
        assert spent["Referrer-Policy"] == "strict-origin"

    def test_activation_passes_csrf_with_what_a_browser_sends_under_the_served_policy(self) -> None:
        """The confirmation POST survives CSRF middleware with the headers our own page dictates.

        The referrer policy served with the confirmation page governs more than the Referer: the
        Fetch spec derives the Origin header of the page's form submission from it too. This walks
        the flow the way a browser does -- CSRF enforced, and the POST carrying the Origin that
        the served policy makes a browser send -- so a policy that nulls the Origin, as
        no-referrer does even for a same-origin POST, fails here the way it failed in every real
        browser, instead of only in production.
        """
        self.register()
        link = self.verification_link()

        browser = Client(enforce_csrf_checks=True)
        offered = browser.get(link)
        assert offered.status_code == 200, offered.status_code

        # what the Fetch spec has a browser attach to this same-origin, no-downgrade form POST
        # under the policy the page arrived with: no-referrer serialises the origin as the
        # literal string "null"; every policy this site would plausibly serve sends it intact
        origin = "null" if offered["Referrer-Policy"] == "no-referrer" else "http://testserver"
        csrfinput = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', offered.content)
        assert csrfinput is not None, offered.content

        confirmed = browser.post(
            link, {"csrfmiddlewaretoken": csrfinput.group(1).decode(), **self.password()}, HTTP_ORIGIN=origin
        )

        assert confirmed.status_code == 302, confirmed.status_code
        assert User.objects.get(username="newcomer").is_active is True

    def test_a_link_consumed_by_a_parallel_request_is_refused(self) -> None:
        """Two POSTs carrying the same link cannot both activate the account and log in.

        What retires the token is the write, because the hash covers is_active, so the checks
        before the transaction only order sequential uses. The view repeats them against a locked
        row; this is that repeat, with the competing request landing in the gap.
        """
        self.register()
        link = self.verification_link()

        real = views.awaiting_verification
        calls: list[None] = []

        def consumed_after_the_first_check(candidate: t.Any) -> bool:
            calls.append(None)
            pending = real(candidate)
            if len(calls) == 1:
                # the competing request activates the account through its own instance, before
                # this one reaches its write. Its own instance, not this one: the token hashes
                # is_active, so mutating the object the view is holding would make the view's
                # first check refuse the link and there would be no race left to test.
                competitor = User.objects.get(pk=candidate.pk)
                competitor.is_active = True
                competitor.save(update_fields=["is_active"])
            return pending

        with mock.patch.object(views, "awaiting_verification", side_effect=consumed_after_the_first_check):
            response = self.client.post(link, self.password())

        assert response.status_code == 400, response.status_code
        assert "_auth_user_id" not in self.client.session
        assert len(calls) == 2, calls  # and it was the second check that refused it

    def test_a_disabled_account_cannot_be_reactivated_by_an_old_link(self) -> None:
        # the same rule a second time, for the check above: the activation view applies it, so a link
        # obtained by any other route is refused too
        self.register()
        link = self.verification_link()
        user = User.objects.get(username="newcomer")
        user.last_login = timezone.now()
        user.save()

        response = self.client.post(link, self.password())

        assert response.status_code == 400, response.status_code
        assert User.objects.get(pk=user.pk).is_active is False

    def test_activation_with_a_wrong_password_is_refused(self) -> None:
        """The link proves the mailbox, and the password proves that the same person made the account.

        A different person can register with this address and choose the password. Without the
        password check, the owner of the address activates that account and is signed in to it,
        and the other person also knows its password.
        """
        self.register()
        link = self.verification_link()

        response = self.client.post(link, {"password": "a-different-password"})

        assert response.status_code == 400, response.status_code
        assert User.objects.get(username="newcomer").is_active is False, "a wrong password activated the account"
        assert "_auth_user_id" not in self.client.session
        assert "password is not correct" in response.content.decode()

    def test_the_activation_password_has_a_budget(self) -> None:
        # the check of a password of one account, so the budget is for that account
        self.register()
        link = self.verification_link()

        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                assert self.client.post(link, {"password": "a-different-password"}).status_code == 400
            blocked = self.client.post(link, self.password())

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(throttles.LOGIN_FAILURE_WINDOW_SECONDS))
        assert User.objects.get(username="newcomer").is_active is False, "the right password worked over the budget"

    def test_a_new_registration_replaces_an_unverified_account_at_the_address(self) -> None:
        """An address that waits for its confirmation does not stay with the first registrant.

        Without this rule, a person who registers with the address of someone else holds it, and a
        resend every few days stops the sweep of unverified accounts from removing it.
        """
        self.client.post(
            reverse("register"),
            {
                "username": "squatter",
                "password1": "squatter-password",
                "password2": "squatter-password",
                "email": "newcomer@example.com",
            },
        )
        squatterlink = self.verification_link()
        django_mail.outbox.clear()

        response = self.register()

        assert response.status_code == 200, response.status_code
        assert "already exists" not in response.content.decode()
        assert not User.objects.filter(username="squatter").exists(), "the unverified account stayed"
        assert self.client.post(squatterlink, {"password": "squatter-password"}).status_code == 400
        assert self.client.post(self.verification_link(), self.password()).status_code == 302
        assert User.objects.get(username="newcomer").is_active is True

    def test_an_account_activated_during_the_replacement_stays(self) -> None:
        """The replacement reads is_active again under the row lock that verify_email also takes.

        Here the activation lands between the read of the candidates and the lock, as a
        concurrent verify_email can on MySQL. The account of the owner must stay.
        """
        self.client.post(
            reverse("register"),
            {
                "username": "firstcomer",
                "password1": "first-password-ok",
                "password2": "first-password-ok",
                "email": "newcomer@example.com",
            },
        )
        django_mail.outbox.clear()
        real = views.unverified_accounts_at

        def activated_after_the_read(email: str) -> t.Any:
            candidates = list(real(email))
            User.objects.filter(username="firstcomer").update(is_active=True)
            return User.objects.filter(pk__in=[user.pk for user in candidates])

        with mock.patch.object(views, "unverified_accounts_at", side_effect=activated_after_the_read):
            self.register()

        # The activation ran inside the transaction of the registration, and the address index
        # then refused the new account, so the rollback also undid the activation. What counts
        # is that the replacement did not delete the account.
        assert User.objects.filter(username="firstcomer").exists(), "the replacement deleted an activated account"
        assert not User.objects.filter(username="newcomer").exists()

    def test_the_replaced_accounts_are_locked(self) -> None:
        # SQLite has no row locks and Django emits nothing for it there; MySQL, which CI and
        # production use, does
        if not connection.features.has_select_for_update:
            self.skipTest("this database has no SELECT ... FOR UPDATE")

        self.client.post(
            reverse("register"),
            {
                "username": "firstcomer",
                "password1": "first-password-ok",
                "password2": "first-password-ok",
                "email": "newcomer@example.com",
            },
        )
        django_mail.outbox.clear()

        with CaptureQueriesContext(connection) as queries:
            self.register()

        assert any("FOR UPDATE" in query["sql"] and "auth_user" in query["sql"] for query in queries), [
            query["sql"] for query in queries
        ]

    def test_a_new_registration_can_reuse_the_username_of_the_replaced_account(self) -> None:
        # for example after the loss of the password that the first registration chose
        self.register()
        first = User.objects.get(username="newcomer")
        django_mail.outbox.clear()

        response = self.client.post(
            reverse("register"),
            {
                "username": "newcomer",
                "password1": "a-second-password",
                "password2": "a-second-password",
                "email": "newcomer@example.com",
            },
        )

        assert response.status_code == 200, response.status_code
        assert "already exists" not in response.content.decode()
        replacement = User.objects.get(username="newcomer")
        assert replacement.pk != first.pk
        assert replacement.check_password("a-second-password")

    def test_the_username_of_an_account_at_a_different_address_still_blocks(self) -> None:
        self.register(email="first@example.com")

        response = self.register(email="second@example.com")

        assert "already exists" in response.content.decode()
        assert User.objects.get(username="newcomer").email == "first@example.com"

    def test_the_activation_password_is_hidden_in_error_reports(self) -> None:
        from importlib import import_module

        from django.views.debug import SafeExceptionReporterFilter

        self.register()
        link = self.verification_link()
        request = RequestFactory().post(link, self.password())
        request.session = import_module("django.contrib.sessions.backends.db").SessionStore()
        captured: dict[str, t.Any] = {}
        original = views.account_password_failures_exceeded

        def capture(userpk: object) -> bool:
            captured["post"] = SafeExceptionReporterFilter().get_post_parameters(request)
            return original(userpk)

        match = resolve(urllib.parse.urlsplit(link).path)
        with mock.patch.object(views, "account_password_failures_exceeded", side_effect=capture):
            match.func(request, *match.args, **match.kwargs)

        assert captured["post"]["password"] != self.credentials["password1"], captured
        assert set(captured["post"]["password"]) == {"*"}, captured

    def test_a_verified_account_still_blocks_the_address(self) -> None:
        User.objects.create_user(username="incumbent", email="newcomer@example.com", password=None)

        response = self.register()

        assert "already exists" in response.content.decode()
        assert User.objects.filter(username="incumbent").exists()
        assert not User.objects.filter(username="newcomer").exists()

    def test_the_login_link_of_a_token_page_does_not_carry_the_token(self) -> None:
        """The login page runs analytics, and gtag reports the URL with its query string.

        A "next" that names the verification URL thus hands the token to Google Analytics, although
        the token page itself does not run analytics.
        """
        self.register()
        link = self.verification_link()
        token = link.rstrip("/").rsplit("/", 1)[-1]

        for response, description in (
            (self.client.get(link), "the confirmation page"),
            (self.client.post(link, {"password": "a-different-password"}), "the page of a wrong password"),
            (self.client.get(link[:-4] + "beef/"), "the invalid-link page"),
        ):
            body = response.content.decode()
            assert 'href="/login/"' in body or 'href="/forcedphot/login/"' in body, description
            assert token not in body, f"{description} puts the token in a link"
            assert "next=" not in body, f"{description} has a login link with next"


class EmailUniquenessConstraintTests(TransactionTestCase):
    """New accounts may not share an address; ones that already did when the index was added may.

    The form check is not enough on its own: it is bypassed by the admin, the shell and a race.

    TransactionTestCase because an IntegrityError aborts the surrounding transaction, which a
    TestCase would not be able to roll back cleanly.
    """

    @staticmethod
    def grandfathered_pair(address: str = "shared@example.com") -> tuple[User, User]:
        """Build the state migration 0005 leaves behind: two accounts on one address, the later exempt.

        The index already exists by the time these tests run, so the pair cannot simply be created
        sharing the address. The second account is made on a placeholder, licensed for the shared
        address, and only then moved onto it -- which is also why the licence is passed in rather
        than read off the row.
        """
        first = User.objects.create_user(username="old1", email=address, password=None)
        second = User.objects.create_user(username="old2", email="old2@example.com", password=None)

        with connection.cursor() as cursor:
            cursor.execute("UPDATE auth_user SET email_unique_exempt = %s WHERE id = %s", [address.lower(), second.pk])

        second.email = address
        second.save()

        return first, second

    def test_the_database_rejects_a_duplicate_created_outside_the_form(self) -> None:
        User.objects.create_user(username="first", email="dupe@example.com", password=None)

        try:
            User.objects.create_user(username="second", email="dupe@example.com", password=None)
        except IntegrityError:
            return
        msg = "a second account with the same email address was accepted"
        raise AssertionError(msg)

    def test_the_check_ignores_case(self) -> None:
        # email_is_taken() has always compared case-insensitively; the index has to agree, or the
        # form and the database disagree about what counts as a duplicate
        User.objects.create_user(username="lower", email="Mixed@Example.com", password=None)

        try:
            User.objects.create_user(username="upper", email="mixed@example.com", password=None)
        except IntegrityError:
            return
        msg = "an address differing only in case was accepted"
        raise AssertionError(msg)

    def test_blank_addresses_are_still_allowed_to_repeat(self) -> None:
        # User.email is blank=True, and accounts without one are not ambiguous for password reset
        User.objects.create_user(username="blank1", email="", password=None)
        User.objects.create_user(username="blank2", email="", password=None)

        assert User.objects.filter(email="").count() == 2

    def test_a_user_can_still_be_updated_without_changing_their_email(self) -> None:
        # a unique index on an expression can trip on an UPDATE that rewrites the same value
        user = User.objects.create_user(username="stable", email="stable@example.com", password=None)
        user.first_name = "Changed"
        user.save()

        assert User.objects.get(pk=user.pk).first_name == "Changed"

    def test_an_account_grandfathered_by_the_migration_keeps_its_shared_address(self) -> None:
        # the pairs that already existed when 0005 ran are kept, not merged or renamed
        first, _second = self.grandfathered_pair()

        assert User.objects.filter(email="shared@example.com").count() == 2
        assert User.objects.get(pk=first.pk).email == "shared@example.com"

    def test_a_new_account_still_cannot_take_a_grandfathered_address(self) -> None:
        """The oldest row of each set is left unexempt precisely so the address stays claimed.

        Exempting every row would have handed the address back to the next person to register it.
        """
        self.grandfathered_pair()

        try:
            User.objects.create_user(username="newcomer", email="shared@example.com", password=None)
        except IntegrityError:
            return
        msg = "a new account took an address that two grandfathered accounts already share"
        raise AssertionError(msg)

    def test_a_grandfathered_account_is_constrained_again_once_it_changes_address(self) -> None:
        """The licence covers one address, not the row for ever.

        Were it a flag, a grandfathered account that later moved -- through the confirmed
        email-change flow, or from the shell -- would stay outside the index and claim nothing, so
        its new address would still be free for a stranger to register.
        """
        _first, second = self.grandfathered_pair()

        # moving off the address it was pardoned for puts it back under the ordinary rule
        third = User.objects.create_user(username="other", email="elsewhere@example.com", password=None)
        second.email = "elsewhere@example.com"

        try:
            second.save()
        except IntegrityError:
            assert User.objects.get(pk=third.pk).email == "elsewhere@example.com"
            return
        msg = "a grandfathered account took another account's address after moving off its own"
        raise AssertionError(msg)

    def test_new_accounts_cannot_collide_with_each_other(self) -> None:
        # nothing created after the migration is ever exempt, so the ordinary rule applies to both
        User.objects.create_user(username="new1", email="fresh@example.com", password=None)

        try:
            User.objects.create_user(username="new2", email="FRESH@example.com", password=None)
        except IntegrityError:
            return
        msg = "two accounts created after the migration were allowed to share an address"
        raise AssertionError(msg)


class ApiTokenPageTests(TestCase):
    """Tokens never expire, and before this page there was no way for a user to rotate one."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="tokenuser", email="token@example.com", password=None)
        self.other = User.objects.create_user(username="tokenother", email="other@example.com", password=None)
        self.client.force_login(self.user)

    def test_requires_login(self) -> None:
        self.client.logout()
        response = self.client.get(reverse("apitoken"))
        assert response.status_code == 302, response.status_code
        assert "/login" in response["Location"], response["Location"]

    def test_a_user_with_no_token_is_offered_one(self) -> None:
        content = self.client.get(reverse("apitoken")).content.decode()
        assert "do not currently have an API token" in content

    def test_the_page_reports_nothing_to_analytics(self) -> None:
        # the token is in this page's DOM, and third-party script served from another origin runs
        # with this one's privileges, so a changed tag could read it
        body = self.client.get(reverse("apitoken")).content.decode()

        assert "gtag(" not in body
        assert "googletagmanager" not in body

    def test_the_page_is_not_cacheable(self) -> None:
        # it prints the token in the clear, so a history snapshot outlives the session: on a shared
        # browser, Back reaches it after logout without passing login_required
        response = self.client.get(reverse("apitoken"))

        assert "no-store" in response.headers.get("Cache-Control", ""), response.headers.get("Cache-Control")

    def test_create_then_view(self) -> None:
        response = self.client.post(reverse("apitoken"), data={"action": "create"})

        token = Token.objects.get(user=self.user)
        # the key is only recoverable from this response, so the create must render rather than
        # redirect, and it must show the key in full
        assert response.status_code == 200, response.status_code
        assert token.key in response.content.decode()

    def test_regenerate_replaces_the_key_and_invalidates_the_old_one(self) -> None:
        oldkey = Token.objects.create(user=self.user).key

        response = self.client.post(reverse("apitoken"), data={"action": "regenerate"})

        newkey = Token.objects.get(user=self.user).key
        assert newkey != oldkey
        assert newkey in response.content.decode()
        assert not Token.objects.filter(key=oldkey).exists(), "the old key still authenticates"

    def test_the_old_key_stops_authenticating_after_a_regenerate(self) -> None:
        oldkey = Token.objects.create(user=self.user).key
        self.client.post(reverse("apitoken"), data={"action": "regenerate"})

        self.client.logout()
        response = self.client.get(
            reverse("task-list"), HTTP_AUTHORIZATION=f"Token {oldkey}", HTTP_ACCEPT="application/json"
        )

        assert response.status_code == 401, response.status_code

    def test_delete_removes_the_token(self) -> None:
        Token.objects.create(user=self.user)

        response = self.client.post(reverse("apitoken"), data={"action": "delete"})

        # post/redirect/get, so that a reload does not repeat a destructive action
        assert response.status_code == 302, response.status_code
        assert not Token.objects.filter(user=self.user).exists()

    def test_an_unknown_action_is_rejected(self) -> None:
        response = self.client.post(reverse("apitoken"), data={"action": "elevate"})
        assert response.status_code == 400, response.status_code

    def test_a_user_only_ever_sees_and_touches_their_own_token(self) -> None:
        otherkey = Token.objects.create(user=self.other).key

        content = self.client.get(reverse("apitoken")).content.decode()
        assert otherkey not in content

        self.client.post(reverse("apitoken"), data={"action": "regenerate"})
        assert Token.objects.get(user=self.other).key == otherkey, "another user's token was replaced"

    def test_the_page_says_that_a_password_change_deletes_the_token(self) -> None:
        content = self.client.get(reverse("apitoken")).content.decode()

        assert "A change or a reset of your password deletes the token." in content


class ApiTokenPasswordChangeTests(TestCase):
    """The API token has no expiry, so a change or a reset of the password deletes it.

    A new hash that a login writes after a change of the hasher is not a change of the password.
    """

    oldpassword = "the-old-password-123"
    newpassword = "a-new-password-for-the-test"

    def setUp(self) -> None:
        self.user = User.objects.create_user(
            username="tokenowner", email="owner@example.com", password=self.oldpassword
        )
        self.other = User.objects.create_user(username="bystander", email="by@example.com", password=self.oldpassword)
        self.token = Token.objects.create(user=self.user)
        self.othertoken = Token.objects.create(user=self.other)
        caches["throttle"].clear()
        self.addCleanup(caches["throttle"].clear)

    def assert_token_deleted(self) -> None:
        assert not Token.objects.filter(user=self.user).exists(), "the token survived the new password"
        assert Token.objects.filter(pk=self.othertoken.pk).exists(), "the token of another user was deleted"

    def assert_token_kept(self) -> None:
        assert Token.objects.filter(pk=self.token.pk).exists(), "the token was deleted"

    def test_the_password_change_page_deletes_the_token(self) -> None:
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("password_change"),
            {"old_password": self.oldpassword, "new_password1": self.newpassword, "new_password2": self.newpassword},
        )

        assert response.status_code == 302, response.status_code
        self.assert_token_deleted()

    def test_a_password_reset_deletes_the_token(self) -> None:
        from django.contrib.auth.tokens import default_token_generator
        from django.utils.encoding import force_bytes
        from django.utils.http import urlsafe_base64_encode

        uidb64 = urlsafe_base64_encode(force_bytes(self.user.pk))
        link = reverse(
            "password_reset_confirm",
            kwargs={"uidb64": uidb64, "token": default_token_generator.make_token(self.user)},
        )
        # Django moves the token from the URL to the session, and redirects to a URL without it.
        setpasswordurl = self.client.get(link)["Location"]

        response = self.client.post(
            setpasswordurl, {"new_password1": self.newpassword, "new_password2": self.newpassword}
        )

        assert response.status_code == 302, response.status_code
        self.user.refresh_from_db()
        assert self.user.check_password(self.newpassword)
        self.assert_token_deleted()

    def test_the_admin_password_change_of_another_account_deletes_the_token(self) -> None:
        admin_user = User.objects.create_superuser(username="root", email="root@example.com", password=self.oldpassword)
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("admin:auth_user_password_change", args=[self.user.pk]),
            {"password1": self.newpassword, "password2": self.newpassword, "usable_password": "true"},
        )

        assert response.status_code == 302, response.content
        self.assert_token_deleted()

    def test_a_disabled_password_deletes_the_token(self) -> None:
        # an administrator disables the password to stop the use of the account
        admin_user = User.objects.create_superuser(username="root", email="root@example.com", password=self.oldpassword)
        self.client.force_login(admin_user)

        response = self.client.post(
            reverse("admin:auth_user_password_change", args=[self.user.pk]),
            {"password1": "", "password2": "", "usable_password": "false", "unset-password": "Disable"},
        )

        assert response.status_code == 302, response.content
        self.user.refresh_from_db()
        assert not self.user.has_usable_password()
        self.assert_token_deleted()

    def test_the_admin_password_change_of_the_own_account_deletes_the_token(self) -> None:
        self.user.is_staff = True
        self.user.save()
        self.client.force_login(self.user)

        response = self.client.post(
            reverse("admin:password_change"),
            {"old_password": self.oldpassword, "new_password1": self.newpassword, "new_password2": self.newpassword},
        )

        assert response.status_code == 302, response.content
        self.assert_token_deleted()

    def test_set_password_and_save_deletes_the_token(self) -> None:
        # for example, manage.py changepassword
        self.user.set_password(self.newpassword)
        self.user.save()

        self.assert_token_deleted()

    def test_a_save_with_no_new_password_keeps_the_token(self) -> None:
        self.user.email = "moved@example.com"
        self.user.save()
        self.client.login(username="tokenowner", password=self.oldpassword)

        self.assert_token_kept()

    def test_a_new_hash_from_a_login_keeps_the_token(self) -> None:
        # The stored hash is from MD5PasswordHasher. With PBKDF2PasswordHasher first in the list,
        # the login writes a new PBKDF2 hash of the same password.
        assert self.user.password.startswith("md5$"), self.user.password

        with override_settings(
            PASSWORD_HASHERS=[
                "django.contrib.auth.hashers.PBKDF2PasswordHasher",
                "django.contrib.auth.hashers.MD5PasswordHasher",
            ]
        ):
            loggedin = self.client.login(username="tokenowner", password=self.oldpassword)

        assert loggedin
        self.user.refresh_from_db()
        assert self.user.password.startswith("pbkdf2_sha256$"), "the login wrote no new hash"
        self.assert_token_kept()


class ReadThrottleTests(TestCase):
    """GET used to return True unconditionally, so reads were entirely unlimited.

    That is the traffic most likely to be hammered: the queue page polls, and task detail reads are
    public, so an anonymous caller could poll as fast as the server would answer.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="throttled", email="throttled@example.com", password=None)
        # the counters live in their own cache, not "default" -- see the "throttle" alias in
        # settings. locmem is not reset between tests, so one test's requests would otherwise
        # spend the next one's budget.
        caches["throttle"].clear()

    def tearDown(self) -> None:
        caches["throttle"].clear()

    # SimpleRateThrottle binds THROTTLE_RATES to the settings dict at class-definition time, so
    # override_settings(REST_FRAMEWORK=...) does not reach it and the tests silently see the real
    # rates. Patch the class attribute the throttle actually reads.
    @staticmethod
    def rates(**overrides: str) -> t.Any:
        return mock.patch.object(ForcedPhotRateThrottle, "THROTTLE_RATES", {"forcephottasks": "60/min", **overrides})

    def test_the_read_scope_is_configured(self) -> None:
        # a scope with no rate is not throttled at all, so a typo here would silently restore the
        # old "GET is exempt" behaviour
        assert "forcephotread" in ForcedPhotRateThrottle.THROTTLE_RATES

    def test_reads_are_throttled(self) -> None:
        self.client.force_login(self.user)

        with self.rates(forcephotread="3/min"):
            statuses = [
                self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json").status_code for _ in range(5)
            ]

        assert statuses[:3] == [200, 200, 200], statuses
        assert 429 in statuses, statuses

    def test_reads_and_writes_are_counted_separately(self) -> None:
        # a burst of polling must not use up the user's ability to submit
        self.client.force_login(self.user)

        with self.rates(forcephotread="1/min"):
            assert self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json").status_code == 200
            assert self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json").status_code == 429

            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"ra": 1.0, "dec": 2.0}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 201, response.content


class ClientNetworkTests(SimpleTestCase):
    """One IPv6 customer has a whole /64 network, so a limit applies to the network."""

    @staticmethod
    def key(address: str) -> str:
        return throttles.client_key(RequestFactory().get("/", REMOTE_ADDR=address))

    def test_the_addresses_of_one_ipv6_network_have_one_key(self) -> None:
        assert self.key("2001:db8:1:2::1") == self.key("2001:db8:1:2:ffff::9")
        assert self.key("2001:db8:1:2::1") != self.key("2001:db8:1:3::1")

    def test_an_ipv4_address_has_its_own_key(self) -> None:
        assert self.key("192.0.2.1") != self.key("192.0.2.2")
        assert self.key("192.0.2.1") == self.key("::ffff:192.0.2.1")

    def test_the_rate_of_an_anonymous_request_uses_the_same_rule(self) -> None:
        def ident(address: str) -> str:
            return ForcedPhotRateThrottle().get_ident(Request(RequestFactory().get("/", REMOTE_ADDR=address)))

        assert ident("2001:db8:1:2::1") == ident("2001:db8:1:2:ffff::9") == "2001:db8:1:2::/64"
        assert ident("192.0.2.1") == "192.0.2.1"
        assert ident("") == ""


class LoginLinkTests(TestCase):
    """The "Log in" link of the navigation bar."""

    def link(self, url: str) -> str:
        match = re.search(r'href="([^"]*)">Log in</a>', self.client.get(url).content.decode())
        assert match is not None, url
        return match[1]

    def test_the_link_on_the_login_page_keeps_the_original_destination(self) -> None:
        # the URL of the login page as the destination gives the person the login page after a login
        login = reverse("login")
        destination = f"{reverse('task-list')}?cursor=a&b=1"
        query = urllib.parse.urlencode({"next": destination})

        assert self.link(login) == login
        kept = self.link(f"{login}?{query}")
        assert urllib.parse.parse_qs(urllib.parse.urlsplit(kept).query) == {"next": [destination]}, kept
        assert self.link(f"{login}?next=https://evil.example.com/") == login

    def test_the_link_on_a_different_page_goes_back_to_that_page(self) -> None:
        assert self.link(reverse("faq")) == f"{reverse('login')}?next={reverse('faq')}"


class LoginThrottleTests(TestCase):
    """The endpoint that takes a password was the only unmetered one on the site.

    DRF's ObtainAuthToken sets throttle_classes = (), which overrides DEFAULT_THROTTLE_CLASSES
    entirely. A success returns a token that does not expire, so an unbounded guessing loop is
    worth more here than against a session cookie.
    """

    def setUp(self) -> None:
        User.objects.create_user(username="tokenuser", email="tokenuser@example.com", password="pw12345678")
        caches["throttle"].clear()

    def tearDown(self) -> None:
        caches["throttle"].clear()

    def test_the_login_scope_is_configured(self) -> None:
        # a scope with no rate is not throttled at all, so a typo here silently restores the old
        # unmetered behaviour
        assert "forcephotlogin" in ForcedPhotRateThrottle.THROTTLE_RATES

    def test_password_guessing_is_throttled_with_or_without_an_authorization_header(self) -> None:
        """DRF authenticates before it throttles, and BasicAuthentication is enabled site-wide.

        A wrong password in an Authorization header therefore answered 401 from the authenticator,
        before the throttle ran, so the counter never moved: one extra header turned the whole
        limit off. The view declares no authenticators of its own now, because it reads the
        credentials from the body and never looks at request.user.
        """
        basic = "Basic " + base64.b64encode(b"tokenuser:wrong").decode()

        for name, headers in (("no header", {}), ("a Basic header", {"Authorization": basic})):
            caches["throttle"].clear()
            # SimpleRateThrottle binds THROTTLE_RATES at class-definition time, so override_settings
            # does not reach it; patch the attribute the throttle actually reads
            with (
                self.subTest(name),
                mock.patch.object(ForcedPhotRateThrottle, "THROTTLE_RATES", {"forcephotlogin": "3/min"}),
            ):
                statuses = [
                    self.client.post(
                        reverse("api-token-auth"), {"username": "tokenuser", "password": "wrong"}, headers=headers
                    ).status_code
                    for _ in range(5)
                ]

                assert statuses[:3] == [400, 400, 400], statuses
                assert 429 in statuses, statuses

    def test_a_correct_password_still_returns_a_token(self) -> None:
        response = self.client.post(reverse("api-token-auth"), {"username": "tokenuser", "password": "pw12345678"})

        assert response.status_code == 200, response.content
        assert "token" in response.json()


class PdfPlotRenderSlotTests(TestCase):
    """A render holds a request thread for up to 50 seconds, and the site has four of them.

    The per-task lock stops a herd on one task and says nothing about requests for other tasks, so
    nothing bounded the total. taskpdfplot needs no credentials and is not a DRF view, so no
    throttle reaches it either: a few requests for distinct tasks with no .pdf yet could occupy
    every worker at once and stop the site answering anything, the login page included.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="pdfslot", email="ps@example.com", password=None)
        self.task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), request_type="FP"
        )
        # the slots this test holds, released by tearDown
        self.heldslots = contextlib.ExitStack()
        # a render that makes no file leaves a record in this cache, and the task ids repeat
        caches["taskderived"].clear()

    def tearDown(self) -> None:
        self.heldslots.close()
        caches["taskderived"].clear()

    def take_every_slot(self) -> None:
        for slot in range(views.PDF_PLOT_RENDER_SLOTS):
            assert self.heldslots.enter_context(locks.try_lock(f"pdfplot-slot-{slot}"))

    @staticmethod
    def free_slots() -> list[int]:
        free = []
        for slot in range(views.PDF_PLOT_RENDER_SLOTS):
            with locks.try_lock(f"pdfplot-slot-{slot}") as held:
                if held:
                    free.append(slot)
        return free

    def write_result_file(self, tmpdir: str) -> None:
        prefix = Path(tmpdir, self.task.localresultfileprefix())
        prefix.parent.mkdir(parents=True, exist_ok=True)
        prefix.with_suffix(".txt").write_text(RESULTFILE_HEADER + "\n")

    def request_plot(self) -> t.Any:
        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            self.write_result_file(tmpdir)
            with mock.patch.object(views, "make_pdf_plot", return_value=True) as render:
                return self.client.get(reverse("taskpdfplot", args=[self.task.id])), render

    def test_a_render_starts_while_a_slot_is_free(self) -> None:
        _response, render = self.request_plot()

        assert render.called, "no render was attempted with every slot free"

    def test_no_render_starts_when_every_slot_is_taken(self) -> None:
        self.take_every_slot()

        response, render = self.request_plot()

        assert not render.called, "a render started with no slot free"
        assert response.status_code == 503, response.status_code
        assert response["Retry-After"] == "30"

    def test_a_slot_is_released_once_the_render_is_done(self) -> None:
        self.request_plot()

        assert self.free_slots() == list(range(views.PDF_PLOT_RENDER_SLOTS)), "a slot is still held after the render"

    def test_the_per_task_lock_is_released_even_when_no_slot_is_free(self) -> None:
        # the lock is claimed before the slot, so an early return must still give it back or the
        # task cannot be rendered again until the lock counts as abandoned
        self.take_every_slot()

        self.request_plot()

        with locks.try_lock(f"pdfplot-lock-{self.task.id}") as held:
            assert held, "the per-task lock was left behind"


class LockFileTests(TestCase):
    """One lock per name: exactly one holder at a time, and a dead holder's lock is free at once."""

    def test_only_one_holder_at_a_time(self) -> None:
        with locks.try_lock("test-lock") as first, locks.try_lock("test-lock") as second:
            assert first, "the first taker did not get the lock"
            assert not second, "two takers held one lock at once"

    def test_the_lock_is_released_after_the_body_whether_it_returns_or_raises(self) -> None:
        def fail_while_holding() -> None:
            with locks.try_lock("test-lock"):
                msg = "body failed"
                raise RuntimeError(msg)

        with locks.try_lock("test-lock"):
            pass
        with locks.try_lock("test-lock") as held:
            assert held, "a released lock refused the next taker"

        with contextlib.suppress(RuntimeError):
            fail_while_holding()
        with locks.try_lock("test-lock") as held:
            assert held, "a lock whose body raised was left held"

    def test_a_lock_held_by_another_process_is_respected_and_freed_by_its_death(self) -> None:
        # the kernel holds the lock for the process, so a holder that is killed mid-body leaves
        # nothing that a later taker would have to judge abandoned
        script = (
            "import fcntl, os, sys, time\n"
            "fd = os.open(sys.argv[1], os.O_CREAT | os.O_RDWR, 0o644)\n"
            "fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n"
        )
        path = Path(settings.LOCKS_DIR, "test-lock.lock")
        path.parent.mkdir(parents=True, exist_ok=True)
        holder = subprocess.Popen([sys.executable, "-c", script, str(path)], stdout=subprocess.PIPE, text=True)
        try:
            assert holder.stdout is not None
            assert holder.stdout.readline().strip() == "held"

            with locks.try_lock("test-lock") as held:
                assert not held, "a lock another process holds was taken"
        finally:
            holder.kill()
            holder.wait()

        with locks.try_lock("test-lock") as held:
            assert held, "the lock of a dead process was not free"

    def test_a_name_that_is_not_a_plain_file_name_is_refused(self) -> None:
        for name in ("", "../escape", ".hidden", "a/b"):
            try:
                with locks.try_lock(name):
                    pass
            except ValueError:
                continue
            msg = f"lock name {name!r} was accepted"
            raise AssertionError(msg)


class FailedLoginBudgetTests(TestCase):
    """Failed password checks are counted per address on every path that takes a password.

    DRF authenticates before it throttles, so a wrong password in a Basic header to any API view
    was answered 401 before a throttle could count it; Django's login page and the admin's are not
    DRF views, so no throttle reached them at all. One budget now covers the three, and it refuses
    the check itself once over: an address over budget must not learn whether a password was right.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="guessed", email="g@example.com", password="pw12345678")
        caches["throttle"].clear()

    def tearDown(self) -> None:
        caches["throttle"].clear()

    @staticmethod
    def basic(password: str) -> str:
        return "Basic " + base64.b64encode(f"guessed:{password}".encode()).decode()

    def test_concurrent_failures_are_each_counted(self) -> None:
        # a wave of guesses from one address used to read the same count and each write it plus
        # one, so the wave counted as one; the read and the write are one critical section now
        threads, each = 8, 5
        barrier = threading.Barrier(threads)
        original_get = LocMemCache.get

        def slow_get(cache: LocMemCache, *args: t.Any, **kwargs: t.Any) -> t.Any:
            # widens the window between the read and the write, so that a race is certain to show
            value = original_get(cache, *args, **kwargs)
            time.sleep(0.002)
            return value

        def guess() -> None:
            barrier.wait()
            for _ in range(each):
                throttles.count_in_window("test-window", 60)

        # patched on the class: the cache handler is thread-local, so an instance patched here
        # would slow the main thread's reads and none of the workers'
        with mock.patch.object(LocMemCache, "get", slow_get):
            workers = [threading.Thread(target=guess) for _ in range(threads)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

        counted = throttles.count_in_window("test-window", 60, increment=False)
        assert counted == threads * each, f"{counted} of {threads * each} concurrent failures were counted"

    def test_a_401_without_basic_credentials_sends_no_basic_challenge(self) -> None:
        """A browser opens its own password dialog for a fetch that gets a Basic challenge.

        The queue page polls queuepositions.json with the session. Without the rule, each poll after
        the end of the session opens that dialog.
        """
        response = self.client.get(reverse("queuepositions"), HTTP_ACCEPT="application/json")

        assert response.status_code == 401, response.status_code
        assert response["WWW-Authenticate"] == "Token", response["WWW-Authenticate"]

    def test_a_401_for_basic_credentials_keeps_the_basic_challenge(self) -> None:
        response = self.client.get(
            reverse("queuepositions"), HTTP_ACCEPT="application/json", HTTP_AUTHORIZATION=self.basic("wrong")
        )

        assert response.status_code == 401, response.status_code
        assert response["WWW-Authenticate"].startswith("Basic"), response["WWW-Authenticate"]

    def test_a_basic_header_on_any_api_view_is_metered(self) -> None:
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            statuses = [
                self.client.get(
                    reverse("task-list"), HTTP_ACCEPT="application/json", HTTP_AUTHORIZATION=self.basic("wrong")
                ).status_code
                for _ in range(5)
            ]
            # over budget, the check itself is refused: the right password gets the same answer
            correct = self.client.get(
                reverse("task-list"), HTTP_ACCEPT="application/json", HTTP_AUTHORIZATION=self.basic("pw12345678")
            )

        assert statuses[:3] == [401, 401, 401], statuses
        assert statuses[3:] == [429, 429], statuses
        assert correct.status_code == 429, correct.status_code

    def test_the_login_page_refuses_the_check_once_over_budget(self) -> None:
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                assert (
                    self.client.post(reverse("login"), {"username": "guessed", "password": "wrong"}).status_code == 200
                )

            blocked = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert blocked.status_code == 429, blocked.status_code
        assert blocked["Retry-After"] == str(int(throttles.LOGIN_FAILURE_WINDOW_SECONDS))
        assert "Too many failed login attempts" in blocked.content.decode()
        assert "_auth_user_id" not in self.client.session, "the right password logged in while over budget"

    def test_a_successful_login_does_not_spend_the_budget(self) -> None:
        # failures are counted, not attempts: a shared institute address must not be locked out
        # by its own successful logins
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 1):
            for _ in range(3):
                response = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})
                assert response.status_code == 302, response.status_code
                self.client.logout()

    def test_the_admin_login_shares_the_budget(self) -> None:
        User.objects.create_superuser(username="root", email="root@example.com", password="pw12345678")

        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                self.client.post(reverse("admin:login"), {"username": "root", "password": "wrong"})

            blocked = self.client.post(reverse("admin:login"), {"username": "root", "password": "pw12345678"})

        assert "_auth_user_id" not in self.client.session, "the right password logged in while over budget"
        assert "Too many failed login attempts" in blocked.content.decode()

    def test_a_good_password_refused_by_the_admin_is_not_a_failed_guess(self) -> None:
        # the admin refuses an account without staff access with the same error code as a wrong
        # password; only a wrong password spends the budget
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                refused = self.client.post(reverse("admin:login"), {"username": "guessed", "password": "pw12345678"})
                assert refused.status_code == 200, refused.status_code
                assert "_auth_user_id" not in self.client.session

            viapage = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert viapage.status_code == 302, viapage.status_code

    def test_a_good_password_for_an_inactive_account_is_not_a_failed_guess(self) -> None:
        # every door refuses an inactive account, such as one not yet verified, in the same way as
        # a wrong password; only a wrong password spends the budget, at any of them
        User.objects.create_user(username="dormant", email="d@example.com", password="pw12345678", is_active=False)
        credentials = {"username": "dormant", "password": "pw12345678"}
        header = "Basic " + base64.b64encode(b"dormant:pw12345678").decode()
        doors = [
            ("page", lambda: self.client.post(reverse("login"), credentials)),
            ("token", lambda: self.client.post(reverse("api-token-auth"), credentials)),
            ("header", lambda: self.client.get(reverse("task-list"), headers={"Authorization": header})),
        ]

        for name, knock in doors:
            caches["throttle"].clear()
            with self.subTest(door=name), mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
                for _ in range(3):
                    refused = knock()
                    assert refused.status_code in (200, 400, 401), (name, refused.status_code)

                viapage = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})
                assert viapage.status_code == 302, (name, viapage.status_code)
                self.client.logout()

    def test_a_wrong_password_for_an_unknown_account_is_still_a_failed_guess(self) -> None:
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                self.client.post(reverse("login"), {"username": "nobody", "password": "wrong"})

            blocked = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert blocked.status_code == 429, blocked.status_code

    def test_a_malformed_token_request_is_not_a_failed_guess(self) -> None:
        # a body with no password is refused before any password is checked; counting it would let
        # empty posts from one address spend the budget of every user behind it
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                malformed = self.client.post(reverse("api-token-auth"), {"username": "guessed"})
                assert malformed.status_code == 400, malformed.status_code

            viapage = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert viapage.status_code == 302, viapage.status_code

    def test_the_doors_share_one_budget(self) -> None:
        # one address, one budget, whichever door it tries: failures at the login page block a
        # Basic header and the token endpoint, and failures at the token endpoint block the page
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                self.client.post(reverse("login"), {"username": "guessed", "password": "wrong"})

            viaheader = self.client.get(
                reverse("task-list"), HTTP_ACCEPT="application/json", HTTP_AUTHORIZATION=self.basic("pw12345678")
            )
            viatoken = self.client.post(reverse("api-token-auth"), {"username": "guessed", "password": "pw12345678"})

        assert viaheader.status_code == 429, viaheader.status_code
        assert viatoken.status_code == 429, viatoken.content

        caches["throttle"].clear()
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                self.client.post(reverse("api-token-auth"), {"username": "guessed", "password": "wrong"})

            viapage = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert viapage.status_code == 429, viapage.status_code
        assert "_auth_user_id" not in self.client.session

    def test_the_api_refusals_send_a_retry_after(self) -> None:
        # the same header as the refusal of the login page
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                self.client.post(reverse("login"), {"username": "guessed", "password": "wrong"})

            viaheader = self.client.get(
                reverse("task-list"), HTTP_ACCEPT="application/json", HTTP_AUTHORIZATION=self.basic("pw12345678")
            )
            viatoken = self.client.post(reverse("api-token-auth"), {"username": "guessed", "password": "pw12345678"})

        for response in (viaheader, viatoken):
            assert response.status_code == 429, response.status_code
            assert response["Retry-After"] == str(int(throttles.LOGIN_FAILURE_WINDOW_SECONDS)), response.headers
            assert response.json()["detail"].startswith(throttles.LOGIN_LIMIT_MESSAGE), response.content


class SendPermitTests(SimpleTestCase):
    """One email permit per interval, with the file cache that production uses."""

    def test_concurrent_callers_get_one_permit_from_the_file_cache(self) -> None:
        threads = 8
        barrier = threading.Barrier(threads)
        granted: list[bool] = []
        original_has_key = FileBasedCache.has_key

        def slow_has_key(cache: FileBasedCache, *args: t.Any, **kwargs: t.Any) -> bool:
            # widens the time between the check and the write in add(), so that a race is certain
            found = original_has_key(cache, *args, **kwargs)
            time.sleep(0.01)
            return found

        def request_permit() -> None:
            barrier.wait()
            granted.append(throttles.take_send_permit("passwordreset-test", 60))

        filecaches = {
            **settings.CACHES,
            "throttle": {
                "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
                "LOCATION": tempfile.mkdtemp(prefix="atlasserver-test-throttle-"),
            },
        }
        with override_settings(CACHES=filecaches), mock.patch.object(FileBasedCache, "has_key", slow_has_key):
            workers = [threading.Thread(target=request_permit) for _ in range(threads)]
            for worker in workers:
                worker.start()
            for worker in workers:
                worker.join()

        assert granted.count(True) == 1, granted


class StatsPageTests(TestCase):
    def test_lastfinishtime_is_na_with_no_finished_task(self) -> None:
        user = User.objects.create_user(username="statsuser", password=None)
        Task.objects.create(user=user, ra=1.0, dec=2.0)

        response = self.client.get(reverse("stats"))

        assert response.context["lastfinishtime"] == "N/A"

    def test_lastfinishtime_shows_the_most_recent_finish(self) -> None:
        user = User.objects.create_user(username="statsuser", password=None)
        newest = dt.datetime(2026, 3, 4, 5, 6, 7, tzinfo=dt.UTC)
        for finishtime in (newest - dt.timedelta(days=1), newest):
            Task.objects.create(user=user, ra=1.0, dec=2.0, finishtimestamp=finishtime)

        response = self.client.get(reverse("stats"))

        assert response.context["lastfinishtime"] == "2026-03-04 05:06:07 UTC"

    def page_with_status(self, status: dict[str, t.Any] | None) -> str:
        """Return the page for a status file with this content, or for no status file."""
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            if status is not None:
                statuspath.write_text(json.dumps(status), encoding="utf-8")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                response = self.client.get(reverse("stats"))
        assert response.status_code == 200, response.status_code
        return response.content.decode()

    def test_the_condition_of_the_queue_comes_from_the_status_file(self) -> None:
        waiting = User.objects.create_user(username="condwaits", email="cw@example.com", password=None)
        inslot = User.objects.create_user(username="condruns", email="cr@example.com", password=None)
        retrying = User.objects.create_user(username="condretries", email="ct@example.com", password=None)
        Task.objects.create(user=waiting, ra=1.0, dec=2.0, timestamp=timezone.now() - dt.timedelta(hours=3))
        Task.objects.create(user=waiting, ra=1.0, dec=2.0)
        running = Task.objects.create(user=inslot, ra=5.0, dec=6.0)
        failed = Task.objects.create(user=retrying, ra=7.0, dec=8.0)
        with mock.patch.object(taskrunner_main, "log_general"):
            taskrunner_main.mark_started(running)
            taskrunner_main.mark_started(failed)
            taskrunner_main.record_attempt_end(failed.pk, failed.user_id, 5.0)
        calculate_queue_positions(running_taskids={running.pk})

        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(procs_taskids={0: running.pk}, numslots=24)
                with CaptureQueriesContext(connection) as queries:
                    content = self.client.get(reverse("stats")).content.decode()

        assert "Task runner slots in use: 1 of 24</li>" in content, content
        assert "Unfinished tasks: 4</li>" in content, content
        assert "Tasks that wait for a new attempt after a failed attempt: 1</li>" in content, content
        assert "Age of the oldest unfinished task: 3.0 h</li>" in content, content
        assert "does not process tasks" not in content, content
        # the task runner counts the queue for the status file, and the page counts no task
        counts = [q["sql"] for q in queries if "COUNT(" in q["sql"].upper()]
        assert not counts, counts

    def test_the_page_names_the_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                taskrunner_main.write_status(procs_taskids={}, numslots=24, maintenance=True)
                content = self.client.get(reverse("stats")).content.decode()

        assert "slots in use: 0 of 24 (the hourly maintenance runs" in content, content
        # the queue is empty, and thus no task has an age
        assert "Age of the oldest unfinished task" not in content, content

    def test_the_page_shows_an_outage_when_there_is_no_status_file(self) -> None:
        user = User.objects.create_user(username="condnofile", email="cn@example.com", password=None)
        Task.objects.create(user=user, ra=1.0, dec=2.0)
        Task.objects.create(user=user, ra=1.0, dec=2.0, is_archived=True)

        content = self.page_with_status(None)

        assert "The task runner does not process tasks at the moment.</li>" in content, content
        assert "Unfinished tasks: 1</li>" in content, content
        assert "slots in use" not in content, content

    def test_a_stale_status_file_gives_no_counts(self) -> None:
        written = dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10)
        status = {
            "written": written.isoformat(),
            "slots_busy": 24,
            "numslots": 24,
            "maintenance": False,
            "queued_task_count": 99,
            "distinct_queued_users": 9,
            "oldest_queued_task_time": None,
        }

        content = self.page_with_status(status)

        assert "The task runner does not process tasks at the moment.</li>" in content, content
        assert "Unfinished tasks: 0</li>" in content, content
        assert "slots in use" not in content, content

    def test_a_status_file_with_no_count_of_the_tasks_that_wait_for_a_new_attempt(self) -> None:
        # the status file of a task runner from before this count
        status = {
            "written": dt.datetime.now(dt.UTC).isoformat(),
            "slots_busy": 2,
            "numslots": 24,
            "maintenance": False,
            "queued_task_count": 5,
            "distinct_queued_users": 3,
            "oldest_queued_task_time": None,
        }

        content = self.page_with_status(status)

        assert "Task runner slots in use: 2 of 24</li>" in content, content
        assert "wait for a new attempt" not in content, content

    def test_a_status_file_with_a_field_that_is_not_usable_gives_an_outage(self) -> None:
        status = {"written": dt.datetime.now(dt.UTC).isoformat(), "slots_busy": "many"}

        content = self.page_with_status(status)

        assert "The task runner does not process tasks at the moment." in content, content
        assert "slots in use" not in content, content


class ThirdPartyScriptTests(TestCase):
    """Every script the site loads from a CDN must carry an integrity hash.

    The queue page's react/react-dom are no longer among them: they are served from
    static/js/vendor, because an import map cannot express integrity and esm.sh was therefore
    unverifiable script running in every signed-in session.
    """

    def test_the_stats_page_pins_bokeh_with_a_matching_hash(self) -> None:
        from bokeh import __version__ as bokeh_version
        from bokeh.resources import get_sri_hashes_for_version

        content = self.client.get(reverse("stats")).content.decode()
        hashes = get_sri_hashes_for_version(bokeh_version)

        for component in ("bokeh", "bokeh-widgets"):
            filename = f"{component}-{bokeh_version}.min.js"
            assert f"https://cdn.pydata.org/bokeh/release/{filename}" in content, filename
            assert f'integrity="sha384-{hashes[filename]}"' in content, filename

    def test_no_page_loads_jquery_or_bootstrap_3(self) -> None:
        """The site's own layout no longer copies DRF's, so it carries neither.

        jQuery came in through that copy (DRF's browsable-API scripts are written against it) and
        kept Bootstrap 3, which has been end of life since 2019, with it.
        """
        user = User.objects.create_user(username="chrome", email="chrome@example.com", password=None)
        self.client.force_login(user)

        # a <script src=...jquery...>, not the word: the templates explain in comments what the
        # jQuery they replaced used to do, and those comments are served to the browser
        loads_jquery = re.compile(r'<script[^>]*\bsrc="[^"]*jquery[^"]*"', re.IGNORECASE)
        # $(...) or $.ajax(...), but not a bare "$" in prose or a jQuery-free template literal
        uses_dollar = re.compile(r"[^\w$]\$[.(]")

        pages = ["index", "faq", "apiguide", "resultdesc", "stats", "apitoken", "login", "register"]
        for name in pages:
            content = self.client.get(reverse(name), HTTP_ACCEPT="text/html").content.decode()
            assert not loads_jquery.search(content), f"{name} loads jQuery"
            assert not uses_dollar.search(content), f"{name} calls jQuery"
            assert "bootstrap@3" not in content, f"{name} loads Bootstrap 3"
            assert "bootstrap@5" in content, f"{name} does not load Bootstrap 5"

    def test_the_browsable_api_wears_the_site_chrome(self) -> None:
        """DRF's own base template is used, with only the blocks it publishes overridden.

        The 409-line vendored copy that used to provide this drifted from DRF's on every upgrade,
        so the override is deliberately small -- which makes it worth pinning that the page really
        does come out with the site's navigation rather than DRF's.
        """
        user = User.objects.create_user(username="browsable", email="b@example.com", password=None)
        self.client.force_login(user)

        content = self.client.get(reverse("task-list"), {"format": "api"}, HTTP_ACCEPT="text/html").content.decode()

        assert "django-rest-framework.org" not in content, "DRF's own branding is still in the navbar"
        assert "main.css" in content, "the site stylesheet is not loaded"
        for label in ("Home", "Output", "API Guide", "FAQ", "Stats &amp; Issues"):
            assert label in content, label
        # and DRF's own page is still there underneath, not replaced by ours
        assert "Force Phot Task List" in content
        assert "bootstrap.min.css" in content, "DRF's stylesheet was dropped, so its widgets are unstyled"

    def test_every_cdn_script_carries_an_integrity_hash(self) -> None:
        user = User.objects.create_user(username="sri", email="sri@example.com", password=None)
        self.client.force_login(user)

        # <script src="https://..."> with no integrity= before the tag closes
        unpinned = re.compile(r'<script\b(?![^>]*\bintegrity=)[^>]*\bsrc="https://[^"]+"[^>]*>')

        for name in ("index", "stats", "task-list"):
            content = self.client.get(reverse(name), HTTP_ACCEPT="text/html").content.decode()
            found = [
                tag
                for tag in unpinned.findall(content)
                # Google Analytics is loaded from a URL whose contents google changes at will, so
                # a hash would break the page rather than protect it
                if "googletagmanager.com" not in tag
            ]
            assert not found, f"{name} has CDN scripts without integrity: {found}"

    def test_the_queue_page_loads_react_from_this_site(self) -> None:
        user = User.objects.create_user(username="importmap", email="importmap@example.com", password=None)
        self.client.force_login(user)

        # the viewset content-negotiates, and the default Accept gets the JSON representation
        response = self.client.get(reverse("task-list"), HTTP_ACCEPT="text/html")
        content = response.content.decode()

        assert "esm.sh" not in content, "react is being fetched from a third-party CDN again"
        assert "js/vendor/react.min.js" in content, content[:400]
        assert "js/vendor/react-dom-client.min.js" in content


class QueueRecalcHandoffTests(TestCase):
    """Renumbering moved out of the request and into the task runner loop.

    It used to run inline on every submit and delete, holding a lock on every queued row while the
    user waited, which also serialised concurrent submitters behind one another.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="recalcuser", email="recalc@example.com", password=None)
        caches["default"].delete(taskqueue.RECALC_GENERATION_CACHEKEY)
        self.lastseen = taskqueue.recalc_generation()

    def renumbering_requested(self) -> bool:
        """Whether a request has arrived since this test last looked, as the runner asks it."""
        generation = taskqueue.recalc_generation()
        requested = generation != self.lastseen
        self.lastseen = generation
        return requested

    def test_a_request_is_seen_once(self) -> None:
        assert self.renumbering_requested() is False

        taskqueue.request_recalc()

        assert self.renumbering_requested() is True
        assert self.renumbering_requested() is False, "the same request was seen twice"

    def test_the_counter_does_not_start_expiring_after_the_first_request(self) -> None:
        """incr() rewrote the key with the cache's default timeout.

        So the "never expire" that the first request set was lost on the second, and the runner
        read 0 after five quiet minutes. Against the file-based backend production uses: the
        in-memory one keeps its own incr() that leaves the expiry alone, and cannot show this.
        """
        import pickle

        with tempfile.TemporaryDirectory() as tmpdir:
            filecache = {"BACKEND": "django.core.cache.backends.filebased.FileBasedCache", "LOCATION": tmpdir}
            with override_settings(CACHES={**settings.CACHES, "default": filecache}):
                taskqueue.request_recalc()
                taskqueue.request_recalc()

                assert taskqueue.recalc_generation() == 2
                # one key, so one file; the backend writes the expiry first, and None for a key
                # that never expires
                (cachefile,) = Path(tmpdir).glob("*.djcache")
                with cachefile.open("rb") as f:
                    expiry = pickle.load(f)  # noqa: S301  # this process wrote it a moment ago

        assert expiry is None, f"the counter expires at {expiry}"

    def test_a_request_during_a_renumbering_is_not_swallowed(self) -> None:
        """The lost update a clear-on-consume flag had.

        The runner reads the counter, renumbers, and only then records what it read. A request
        landing in between leaves a value it has not recorded, so the next pass still sees it --
        where deleting the flag after reading it would have thrown that request away.
        """
        taskqueue.request_recalc()
        seen = taskqueue.recalc_generation()

        # arrives while the runner is renumbering
        taskqueue.request_recalc()

        # the runner records the value it read before renumbering, not the current one
        self.lastseen = seen

        assert self.renumbering_requested() is True

    def test_submitting_asks_for_a_renumbering_without_doing_one(self) -> None:
        self.client.force_login(self.user)

        with mock.patch.object(taskqueue, "calculate_queue_positions") as recalc:
            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"ra": 1.0, "dec": 2.0}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 201, response.content
        assert not recalc.called, "the renumbering must be left to the task runner"
        assert self.renumbering_requested() is True

    def test_a_submitted_task_gets_a_provisional_position(self) -> None:
        # NULL would render as no queue position at all until the runner's next pass
        self.client.force_login(self.user)
        existing = Task.objects.create(user=self.user, ra=1.0, dec=2.0, queuepos_relative=4)

        response = self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": 3.0, "dec": 4.0}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 201, response.content
        newtask = Task.objects.exclude(id=existing.id).get()
        assert newtask.queuepos_relative == 5, newtask.queuepos_relative

    def test_deleting_a_queued_task_asks_for_a_renumbering(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)
        self.renumbering_requested()

        response = self.client.delete(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 204, response.status_code
        assert self.renumbering_requested() is True

    def test_deleting_a_finished_task_does_not(self) -> None:
        # a finished task holds no queue position, so nothing downstream of it moves
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        self.client.force_login(self.user)
        self.renumbering_requested()

        response = self.client.delete(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 204, response.status_code
        assert self.renumbering_requested() is False

    def test_a_delete_that_meets_a_deadlock_tries_again(self) -> None:
        # InnoDB rolls back the whole transaction for error 1213, so a second attempt is safe
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)
        realdelete = Task.delete
        calls: list[int] = []

        def delete_once_deadlocked(instance: Task, *args: t.Any, **kwargs: t.Any) -> None:
            calls.append(instance.id)
            if len(calls) == 1:
                raise OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")
            realdelete(instance, *args, **kwargs)

        with mock.patch.object(Task, "delete", delete_once_deadlocked), mock.patch.object(views.time, "sleep"):
            response = self.client.delete(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 204, response.status_code
        assert len(calls) == 2, calls
        assert not Task.objects.filter(id=task.id).exists()

    def test_a_delete_does_not_try_again_after_another_error(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)
        self.client.raise_request_exception = False

        with mock.patch.object(Task, "delete", side_effect=OperationalError(2006, "gone away")) as delete:
            response = self.client.delete(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 500, response.status_code
        assert delete.call_count == 1, delete.call_count

    def test_a_delete_stops_after_the_maximum_number_of_deadlocks(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)
        self.client.raise_request_exception = False
        deadlock = OperationalError(1213, "Deadlock found when trying to get lock; try restarting transaction")

        with (
            mock.patch.object(Task, "delete", side_effect=deadlock) as delete,
            mock.patch.object(views.time, "sleep") as sleep,
        ):
            response = self.client.delete(reverse("task-detail", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 500, response.status_code
        assert delete.call_count == views.DELETE_ATTEMPTS, delete.call_count
        # no wait after the last attempt
        assert sleep.call_count == views.DELETE_ATTEMPTS - 1, sleep.call_count
        assert Task.objects.filter(id=task.id).exists()


class ImageRequestDispatchTests(TestCase):
    """What the runner sends for an image request, and what it expects back."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="dispatch", email="d@example.com", password=None)
        self.parent = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now()
        )
        self.child = self.parent.new_imagerequest(user=self.user, from_api=False)
        self.child.save()

    def dispatch(self) -> list[list[str]]:
        """Run the child up to the remote command and return every rsync it issued."""
        rsyncs: list[list[str]] = []

        def fake_rsync(command: list[str], logfunc: t.Any, sshoptions: t.Sequence[str] = ()) -> int:
            rsyncs.append(command)
            return 0

        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        with (
            mock.patch.object(taskrunner_main, "run_rsync", side_effect=fake_rsync),
            mock.patch("subprocess.Popen", return_value=proc),
            mock.patch.object(taskrunner_main, "task_exists", return_value=True),
        ):
            taskrunner_main.runtask(self.child, logfunc=lambda _msg: None)

        return rsyncs

    def test_the_commands_of_a_slot_use_the_connection_of_the_slot(self) -> None:
        sshoptions = ["-oControlPath=~/x/atlas-1"]
        proc = mock.MagicMock()
        proc.communicate.return_value = ("", "")
        proc.returncode = 0
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main.settings, "TASK_INPUTS_DIR", Path(inputsdir)),
            mock.patch.object(taskrunner_main, "ssh_options", return_value=sshoptions) as ssh_options,
            mock.patch.object(taskrunner_main, "open_ssh_master") as open_ssh_master,
            mock.patch.object(taskrunner_main, "run_rsync", return_value=0) as run_rsync,
            mock.patch("subprocess.Popen", return_value=proc) as popen,
            mock.patch.object(taskrunner_main, "task_exists", return_value=True),
        ):
            inputcopy = self.child.inputfile()
            inputcopy.parent.mkdir(parents=True, exist_ok=True)
            inputcopy.write_text("observations")

            taskrunner_main.runtask(self.child, logfunc=lambda _msg: None, slotid=9)

        assert ssh_options.call_args.args[0] == 9, ssh_options.call_args
        # the connection of the group is open before the first command of the task
        assert open_ssh_master.call_args.args[:2] == (9, sshoptions), open_ssh_master.call_args
        sshcommand = popen.call_args.args[0]
        assert sshcommand[:3] == ["ssh", *sshoptions, taskrunner_main.REMOTE_SERVER], sshcommand
        assert len(sshcommand) == 4, "the remote command stays one argument"
        assert run_rsync.call_count >= 2, run_rsync.call_args_list
        assert all(call.args[2] == sshoptions for call in run_rsync.call_args_list), run_rsync.call_args_list

    def test_the_request_uploads_its_own_copy_under_its_own_name(self) -> None:
        # the runner reads its settings module directly, so its directories are patched on that
        # object, as RunRsyncTests and TaskRunnerResultFileTests do; the model reads django.conf
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main.settings, "TASK_INPUTS_DIR", Path(inputsdir)),
        ):
            inputcopy = self.child.inputfile()
            inputcopy.parent.mkdir(parents=True, exist_ok=True)
            inputcopy.write_text("observations")

            rsyncs = self.dispatch()

        upload = rsyncs[0]
        assert upload[1] == str(inputcopy), upload
        assert upload[2].endswith(f"job{self.child.id:05d}.txt"), "uploaded under the parent's name"
        assert taskrunner_main.remote_result_filename(self.child) == f"job{self.child.id:05d}.zip"

    def test_a_request_made_before_the_copy_existed_reads_the_parent_file(self) -> None:
        # rows created before the copy was made still run, from the parent's own file, and still
        # upload under their own name so that the zip comes back named for them
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            tempfile.TemporaryDirectory() as inputsdir,
            override_settings(STATIC_ROOT=tmpdir, TASK_INPUTS_DIR=Path(inputsdir)),
            mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", Path(tmpdir, "results")),
            mock.patch.object(taskrunner_main.settings, "TASK_INPUTS_DIR", Path(inputsdir)),
        ):
            parentfile = Path(tmpdir, self.parent.localresultfileprefix()).with_suffix(".txt")
            parentfile.parent.mkdir(parents=True, exist_ok=True)
            parentfile.write_text("observations")

            rsyncs = self.dispatch()

        upload = rsyncs[0]
        assert upload[1] == str(parentfile), upload
        assert upload[2].endswith(f"job{self.child.id:05d}.txt"), upload


class TaskRunnerResultFileTests(TestCase):
    def test_remove_imgzip_resultfiles(self) -> None:
        # the zip is named for the request, and its private input copy goes with it
        with tempfile.TemporaryDirectory() as tmpdir, tempfile.TemporaryDirectory() as inputsdir:
            resultsdir = Path(tmpdir)
            (resultsdir / "job00042.zip").touch()
            (resultsdir / "job00007.zip").touch()  # a zip named for the parent, from an older request
            (Path(inputsdir) / "job00042.txt").touch()

            with (
                mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", resultsdir),
                mock.patch.object(taskrunner_main.settings, "TASK_INPUTS_DIR", Path(inputsdir)),
            ):
                taskrunner_main.remove_task_resultfiles(taskid=42, logfunc=lambda _msg: None)

            assert not (resultsdir / "job00042.zip").exists()
            assert not (Path(inputsdir) / "job00042.txt").exists()
            assert (resultsdir / "job00007.zip").exists(), "another task's file was removed"

    def test_remove_ssostack_resultfiles(self) -> None:
        from atlasserver.taskrunner import main as taskrunner_main

        with tempfile.TemporaryDirectory() as tmpdir:
            resultsdir = Path(tmpdir)
            for ext in (".fits", ".jpg", ".txt"):
                (resultsdir / f"job00042{ext}").touch()

            with mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", resultsdir):
                taskrunner_main.remove_task_resultfiles(taskid=42, logfunc=lambda _msg: None)

            assert not list(resultsdir.glob("job00042.*"))

    def test_remove_fp_resultfiles(self) -> None:
        # the .jpg and .pdf used to be left behind, and nothing can reach them once the row is gone
        from atlasserver.taskrunner import main as taskrunner_main

        with tempfile.TemporaryDirectory() as tmpdir:
            resultsdir = Path(tmpdir)
            for ext in (".txt", ".jpg", ".pdf"):
                (resultsdir / f"job00042{ext}").touch()
            (resultsdir / "job00420.txt").touch()  # a different task, must be left alone

            with mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", resultsdir):
                taskrunner_main.remove_task_resultfiles(taskid=42, logfunc=lambda _msg: None)

            assert not list(resultsdir.glob("job00042.*"))
            assert (resultsdir / "job00420.txt").exists()


class NavbarQueueCountTests(TestCase):
    """The badge on the Queue link, from the queued_task_count context processor.

    The count is a database query added to the context of every render, so what it counts and when it
    is spent are both worth pinning.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="counter", email="counter@example.com", password=None)
        self.other = User.objects.create_user(username="somebodyelse", email="else@example.com", password=None)

    def navbar_of(self, name: str = "index") -> str:
        return self.client.get(reverse(name), HTTP_ACCEPT="text/html").content.decode()

    def badge_of(self, content: str) -> str | None:
        """Return the badge's state: its number, "hidden", or None when there is no badge at all.

        The element is always rendered for a signed-in user, hidden at zero rather than absent, so
        that tasklist.jsx has something to put a number back into on a page that never navigates.
        """
        match = re.search(
            r'<span class="badge rounded-pill queuecount"( hidden)?>'
            r'<span class="queuecount-number">(\d*)</span>',
            content,
        )
        if match is None:
            return None
        return "hidden" if match.group(1) else match.group(2)

    def test_anonymous_visitors_get_no_badge_and_no_query(self) -> None:
        """Nobody signed in means nothing to count, so the processor must not reach the database."""
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        with CaptureQueriesContext(connection) as queries:
            content = self.navbar_of()

        assert self.badge_of(content) is None, "an anonymous visitor has no queue to badge"
        counting = [q["sql"] for q in queries.captured_queries if "COUNT" in q["sql"].upper() and "task" in q["sql"]]
        assert not counting, counting

    def test_a_user_with_nothing_queued_gets_no_badge(self) -> None:
        """Hidden rather than a visible zero: a badge that is always there stops being noticed."""
        self.client.force_login(self.user)

        assert self.badge_of(self.navbar_of()) == "hidden"

    def test_the_badge_counts_the_users_own_waiting_and_running_tasks(self) -> None:
        for _ in range(3):
            Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)

        assert self.badge_of(self.navbar_of()) == "3"

    def test_another_users_queue_is_not_counted(self) -> None:
        Task.objects.create(user=self.other, ra=1.0, dec=2.0)
        self.client.force_login(self.user)

        assert self.badge_of(self.navbar_of()) == "hidden"

    def test_finished_and_archived_tasks_are_not_counted(self) -> None:
        """The badge follows Task.queued(), which is the same set the queue positions cover."""
        Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        Task.objects.create(user=self.user, ra=3.0, dec=4.0, is_archived=True)
        Task.objects.create(user=self.user, ra=5.0, dec=6.0)
        self.client.force_login(self.user)

        assert self.badge_of(self.navbar_of()) == "1", "only the one waiting task should be counted"

    def test_the_count_is_not_spent_until_something_asks_for_it(self) -> None:
        """The processor runs for every render, including ones that draw no navbar.

        statsshortterm and statslongterm are HTML fragments the stats page fetches, and
        password_reset_email is an email body; none of them has a navbar to put a badge in, so none
        of them should pay for a count. Hence the SimpleLazyObject, which this pins.
        """
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        request = RequestFactory().get("/")
        request.user = self.user

        with CaptureQueriesContext(connection) as untouched:
            context = queued_task_count(request)

        assert not untouched.captured_queries, untouched.captured_queries
        # and it is a real count once read, not merely deferred into never working. Compared rather
        # than passed to int(), which is the one thing SimpleLazyObject does not proxy.
        assert context["queued_task_count"] == 1

    def test_the_badge_is_on_every_page_including_the_browsable_api(self) -> None:
        """It is in the shared navbar, so a page that draws the navbar differently would lose it."""
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)
        self.client.force_login(self.user)

        for name in ("index", "faq", "apiguide", "stats"):
            assert "queuecount" in self.navbar_of(name), name

        api = self.client.get(reverse("task-list"), {"format": "api"}, HTTP_ACCEPT="text/html").content.decode()
        assert "queuecount" in api, "the browsable API's navbar has no badge"


class NavbarSignInCueTests(TestCase):
    """The padlock on Queue and API while nobody is signed in.

    Those two links were greyed and nothing else, which reads as "broken" as readily as "not yet".
    """

    def test_anonymous_visitors_get_a_padlock_and_a_reason(self) -> None:
        content = self.client.get(reverse("index"), HTTP_ACCEPT="text/html").content.decode()

        assert content.count("navlock") == 2, "expected a padlock on each of Queue and API"
        assert content.count("(sign in required)") == 2, "the padlock has no text alternative"
        assert "Sign in to use the task queue" in content
        assert "Sign in to use the browsable API" in content

    def test_a_signed_in_user_gets_neither(self) -> None:
        user = User.objects.create_user(username="signedin", email="s@example.com", password=None)
        self.client.force_login(user)

        content = self.client.get(reverse("index"), HTTP_ACCEPT="text/html").content.decode()

        assert "navlock" not in content
        assert "sign in required" not in content
        assert "loginrequired" not in content, "the links are no longer greyed, so the class should be gone too"


class TemplateCommentTests(TestCase):
    """No page serves its own template syntax to the reader.

    {# #} is a single-line comment, so a multi-line one is not a comment at all: Django serves it as
    text. Two of them sat in apiguide.html's script block, below the last code block, where they were
    visible on the page. The templates in this project carry long explanatory comments, so the mistake
    is an easy one to repeat -- hence a test over every page rather than a fix to those two.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="templates", email="t@example.com", password=None)

    def test_no_page_leaks_template_syntax(self) -> None:
        self.client.force_login(self.user)
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        pages = [
            "index",
            "faq",
            "apiguide",
            "resultdesc",
            "stats",
            "apitoken",
            "email_change",
            "password_change",
            "task-list",
        ]
        for name in pages:
            content = self.client.get(reverse(name), HTTP_ACCEPT="text/html").content.decode()
            for leaked in ("{#", "#}", "{% comment", "{% endcomment", "{% if ", "{% block "):
                assert leaked not in content, f"{name} serves {leaked!r} to the page"

    def test_the_anonymous_pages_too(self) -> None:
        """The signed-out navbar and the account forms are different markup from the pages above."""
        for name in ("index", "login", "register", "password_reset"):
            content = self.client.get(reverse(name), HTTP_ACCEPT="text/html").content.decode()
            for leaked in ("{#", "#}", "{% comment", "{% endcomment"):
                assert leaked not in content, f"{name} serves {leaked!r} to the page"

    def test_multiline_hash_comments_are_not_used_in_any_template(self) -> None:
        """Caught at the source as well, since a page has to be requested for the test above to see it.

        A {# whose #} is on a later line is the mistake; this finds it in templates no test renders.
        """
        templatedir = Path(__file__).resolve().parent / "templates"
        offenders = [
            f"{path.relative_to(templatedir)}:{lineno}"
            for path in sorted(templatedir.rglob("*.html"))
            for lineno, line in enumerate(path.read_text().splitlines(), start=1)
            for match in re.finditer(r"\{#", line)
            if "#}" not in line[match.end() :]
        ]

        assert not offenders, f"multi-line {{# #}} comments are served as text: {offenders}"


class BrowsableApiBreadcrumbTests(TestCase):
    """The browsable API does not print its own heading twice.

    DRF builds a breadcrumb trail from the URL. On a list endpoint that trail is a single entry, which
    is the page's <h1> repeated immediately above itself; on a detail endpoint it is a real trail whose
    first entry links back to the list.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="breadcrumbs", email="b@example.com", password=None)
        self.client.force_login(self.user)

    def api_html(self, url: str) -> str:
        return self.client.get(url, {"format": "api"}, HTTP_ACCEPT="text/html").content.decode()

    def test_the_list_page_names_itself_once(self) -> None:
        content = self.api_html(reverse("task-list"))

        assert "<h1>Force Phot Task List" in content
        assert 'class="breadcrumb"' not in content, "a one-entry trail is the heading a second time"

    def test_a_detail_page_keeps_its_trail(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        content = self.api_html(reverse("task-detail", args=[task.id]))

        assert 'class="breadcrumb"' in content, "the way back to the list was removed with it"
        assert f'<a href="{reverse("task-list")}?format=api">Force Phot Task List</a>' in content
        assert "<h1>Force Phot Task Instance" in content


@override_settings(SITE_NOTICE="A standing note about the data.")
class SiteNoticeTests(TestCase):
    """The one box above the content, on every page.

    The box holds the note about the data and the status of the task runner. The server renders the
    note from ATLASSERVER_SITE_NOTICE. js/runnerstatus.min.js writes the runner sentence and polls
    for it. Thus the page must give the address of the endpoint, and the module, and the markup.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="reader", email="reader@example.com", password=None)

    def page(self, url: str) -> str:
        return self.client.get(url, HTTP_ACCEPT="text/html").content.decode()

    def test_every_page_carries_the_box_and_what_fills_it(self) -> None:
        # In an outage a reader can be on any page, and not only on the queue page. The note
        # and the status of the task runner are the two items that a reader needs first.
        pagenames = ["index", "faq", "resultdesc", "apiguide", "stats", "login"]

        for name in pagenames:
            with self.subTest(page=name):
                content = self.page(reverse(name))

                assert 'id="sitenotice"' in content
                # The note, with the words the class decorator sets on SITE_NOTICE.
                assert '<p class="sitenotice-note">A standing note about the data.</p>' in content
                assert '<p class="sitenotice-runner" id="runnerstatus" role="status"' in content
                assert '<meta name="atlas-runnerstatus-url" content="/taskrunnerstatus.json" />' in content
                assert "js/runnerstatus.min.js" in content
                # Nobody is signed in here, and thus the tag names no reader. runnerstatus.js
                # keeps its last status for the next page under the reader of this one.
                assert '<meta name="atlas-reader" content="" />' in content

    def test_the_page_names_the_reader_the_status_belongs_to(self) -> None:
        # The status that a page keeps for the next page holds a count of the reader's own
        # queued tasks, and a tab keeps that record across a sign-out. Thus each page says who
        # it was rendered for, and runnerstatus.js reads only a record with that name on it.
        content = self.page(reverse("index"))
        assert '<meta name="atlas-reader" content="" />' in content

        self.client.force_login(self.user)
        content = self.page(reverse("index"))
        assert f'<meta name="atlas-reader" content="{self.user.pk}" />' in content

    def test_the_browsable_api_carries_it_too(self) -> None:
        self.client.force_login(self.user)

        content = self.client.get(reverse("task-list"), {"format": "api"}, HTTP_ACCEPT="text/html").content.decode()

        assert 'id="sitenotice"' in content
        assert '<meta name="atlas-runnerstatus-url" content="/taskrunnerstatus.json" />' in content
        assert f'<meta name="atlas-reader" content="{self.user.pk}" />' in content
        assert "js/runnerstatus.min.js" in content

    def test_the_queue_page_reaches_one_copy_of_the_module(self) -> None:
        """The import map and the script tag must give the same URL, character for character.

        A browser holds one instance of a module for each resolved URL. The queue page loads the
        module as a script, and it imports the module again for its wait estimates. Two forms of
        the URL would thus give two instances, two polls each minute, and a page that reads a store
        which draws nothing.
        """
        self.client.force_login(self.user)
        content = self.page(reverse("task-list"))

        imported = re.search(r'"runnerstatus": "([^"]+)"', content)
        loaded = re.search(r'<script type="module" src="([^"]*runnerstatus[^"]*)"', content)

        assert imported is not None, "the import map lost its runnerstatus entry"
        assert loaded is not None, "the page does not load the module"
        assert imported.group(1) == loaded.group(1)

    def test_the_module_is_built(self) -> None:
        # The repository holds the built bundles, and the CI job builds them again to show that
        # they are current. This test finds a source file that has no build.
        assert (settings.BASE_DIR / "static" / "js" / "runnerstatus.min.js").is_file()

    def test_the_note_has_no_control_to_remove_it(self) -> None:
        # The note gives a limit of the measurements, and a reader who put it away would read
        # their measurements without it. Thus the box holds no dismiss or fold control.
        content = self.page(reverse("index"))

        assert "sitenotice-dismiss" not in content
        assert "sitenotice-toggle" not in content
        assert "js/sitenotice.js" not in content

    def test_a_cookie_from_the_removed_dismiss_control_is_ignored(self) -> None:
        # An earlier control stored the reader's choice in these cookies. A reader who stored
        # one gets the note, like every other reader.
        self.client.cookies["atlas-notice-dismissed"] = "some-version"
        self.client.cookies["atlas-notice-collapsed"] = "some-version"

        content = self.page(reverse("index"))

        assert '<p class="sitenotice-note">' in content
        assert "sitenotice-nonote" not in content

    def test_a_notice_with_no_words_is_not_rendered(self) -> None:
        # This is what an operator leaves when they unset ATLASSERVER_SITE_NOTICE to remove
        # the note.
        with override_settings(SITE_NOTICE=""):
            content = self.page(reverse("index"))

        assert "sitenotice-note" not in content
        assert "sitenotice-nonote" in content

    def test_the_note_keeps_its_inline_markup(self) -> None:
        # An operator may mark a phrase up, with <strong> or a link. The note goes into the
        # page as it is given, and the template comment holds the rule: inline elements only.
        with override_settings(SITE_NOTICE="a <strong>changed</strong> template"):
            content = self.page(reverse("index"))

        assert '<p class="sitenotice-note">a <strong>changed</strong> template</p>' in content

    def fresh_status_file(self) -> t.Any:
        """Patch STATUS_PATH at a snapshot the runner has just written."""
        tmpdir = tempfile.mkdtemp()
        statuspath = Path(tmpdir, "taskrunner_status.json")
        statuspath.write_text(json.dumps({"written": timezone.now().isoformat(), "slots_busy": 0}), encoding="utf-8")
        return mock.patch.object(runnerstatus, "STATUS_PATH", statuspath)

    def test_the_box_is_painted_in_its_warning_colours_by_the_server(self) -> None:
        """The colours are on the box before the browser paints it, and not a moment after.

        js/runnerstatus.min.js cannot run until the page is parsed, so a box that took its warning
        colours only from the module was painted healthy first and turned warning-coloured after:
        an orange-to-yellow flash on every page load for as long as an outage lasted.
        """
        with (
            tempfile.TemporaryDirectory() as tmpdir,
            mock.patch.object(runnerstatus, "STATUS_PATH", Path(tmpdir, "nothing.json")),
        ):
            content = self.page(reverse("index"))

        assert '<div class="sitenotice sitenotice-noline stale"' in content

    def test_a_healthy_runner_leaves_the_warning_colours_off(self) -> None:
        with self.fresh_status_file():
            content = self.page(reverse("index"))

        assert '<div class="sitenotice sitenotice-noline" id="sitenotice"' in content

    def test_an_old_snapshot_is_an_outage_to_the_page_as_well_as_to_the_endpoint(self) -> None:
        # One definition of stale for both, in status.py: the endpoint saying the runner is down
        # while the page paints the box as though it were up is the fault that split them.
        with tempfile.TemporaryDirectory() as tmpdir:
            statuspath = Path(tmpdir, "taskrunner_status.json")
            written = timezone.now() - dt.timedelta(hours=1)
            statuspath.write_text(json.dumps({"written": written.isoformat(), "slots_busy": 0}), encoding="utf-8")

            with mock.patch.object(runnerstatus, "STATUS_PATH", statuspath):
                content = self.page(reverse("index"))
                endpoint = self.client.get(reverse("taskrunnerstatus"))

        assert '<div class="sitenotice sitenotice-noline stale"' in content
        assert endpoint.json()["stale"] is True

    def test_the_note_is_exposed_under_a_name_a_view_cannot_take(self) -> None:
        """The box renders its note with `|safe`, so the name it reads must be the processor's own.

        Under the short name `notice`, any view whose context happened to use that word would win
        over the context processor and have its value put into the site-wide box unescaped.
        """
        with self.fresh_status_file():
            response = self.client.get(reverse("index"), HTTP_ACCEPT="text/html")

        assert response.context["site_notice"] == "A standing note about the data."
        assert "notice" not in response.context, "the box is reachable under a name a view could hold"

    def test_the_queue_counts_travel_in_the_response_and_not_in_the_page(self) -> None:
        """data-showqueue marks the queue page alone.

        Each other page learns from the status response whether this reader has a task in the
        queue. Thus the answer follows the queue within one poll, where an attribute in the page
        held the answer from the render of that page.
        """
        self.client.force_login(self.user)
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        assert "data-showqueue" not in self.page(reverse("index"))
        assert "data-showqueue" in self.page(reverse("task-list"))


class RequestCostTests(TestCase):
    """Work that a request did more than once, or for rows that could not use it."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="cost", email="cost@example.com", password=None)
        self.client.force_login(self.user)

    def test_the_queue_offset_is_aggregated_once_per_request(self) -> None:
        # the entity-tag and the serializer both need the front of the global queue; the view
        # makes the aggregate once and hands it to the serializer
        for ra in range(3):
            Task.objects.create(user=self.user, ra=float(ra), dec=2.0, request_type="FP", queuepos_relative=ra)
        task = Task.objects.filter(user=self.user).first()
        assert task is not None

        for url in (reverse("task-list"), reverse("task-detail", args=[task.id])):
            with self.subTest(url=url), CaptureQueriesContext(connection) as queries:
                response = self.client.get(url, HTTP_ACCEPT="application/json")

                assert response.status_code == 200, response.status_code
                offsets = [q["sql"] for q in queries if "MIN(" in q["sql"].upper() and "queuepos_relative" in q["sql"]]
                assert len(offsets) == 1, f"{len(offsets)} queue-offset aggregates for one request"

    def test_a_submission_counts_the_queued_tasks_twice(self) -> None:
        # create() counts them for its limit before the validation, with no lock. perform_create
        # counts them again under the lock on the user row, because parallel submissions each
        # pass the first count. The second count also gives userqueuedtasks_on_submit.
        with CaptureQueriesContext(connection) as queries:
            response = self.client.post(
                reverse("task-list"),
                data=json.dumps({"ra": 1.0, "dec": 2.0}),
                content_type="application/json",
                HTTP_ACCEPT="application/json",
            )

        assert response.status_code == 201, response.content
        # the count of the unfinished tasks, which filters on finishtimestamp
        counts = [q["sql"] for q in queries if "COUNT(" in q["sql"].upper() and "finishtimestamp" in q["sql"]]
        assert len(counts) == 2, f"the user's unfinished tasks were counted {len(counts)} times"
        assert Task.objects.get(user=self.user).userqueuedtasks_on_submit == 0

    def test_image_links_are_looked_up_for_the_rows_that_can_have_them(self) -> None:
        # a light-curve task never has a zip or a stacked image, so its row is not stat-ed for
        # them -- and a zip that happens to carry its name is not offered on it either
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, request_type="FP", finishtimestamp=timezone.now())
        child = parent.new_imagerequest(user=self.user, from_api=False)
        child.finishtimestamp = timezone.now()
        child.save()

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            for task in (parent, child):
                zippath = Path(tmpdir, task.localresultfileprefix()).with_suffix(".zip")
                zippath.parent.mkdir(parents=True, exist_ok=True)
                zippath.write_text("images")

            response = self.client.get(reverse("task-list"), HTTP_ACCEPT="application/json")

        rows = {row["id"]: row for row in response.json()["results"]}
        assert rows[parent.id]["result_imagezip_url"] is None, "a zip was offered on a light-curve task"
        assert rows[parent.id]["result_imagestack_url"] is None
        assert rows[child.id]["result_imagezip_url"], "the image request's own zip was not offered"

    def test_the_weekly_statistics_read_the_finished_tasks_once(self) -> None:
        # three figures are made from the same rows; the rows are read once, not once per figure
        def statistics_queries(taskcount: int) -> int:
            now = timezone.now()
            for index in range(taskcount):
                Task.objects.create(
                    user=self.user,
                    ra=float(index),
                    dec=2.0,
                    request_type="FP",
                    starttimestamp=now,
                    finishtimestamp=now,
                    userqueuedtasks_on_submit=index % 2,
                )
            caches["usagestats"].clear()
            with CaptureQueriesContext(connection) as queries:
                response = self.client.get(reverse("statsshortterm"))
            assert response.status_code == 200, response.status_code

            # the reads of the finished rows themselves: not the counts, not the aggregates
            reads = [
                q["sql"]
                for q in queries
                if "finishtimestamp" in q["sql"]
                and "IS NOT NULL" in q["sql"]
                and not any(word in q["sql"].upper() for word in ("COUNT(", "MIN(", "MAX(", "AVG(", "SUM("))
            ]
            assert len(reads) == 1, f"the finished tasks were read {len(reads)} times: {reads}"
            return len(queries)

        small = statistics_queries(1)
        large = statistics_queries(20)

        assert large == small, f"{small} queries for one finished task, {large} for twenty-one"


class BrowsableApiLoginBudgetTests(TestCase):
    """The browsable API's login page shares the failed-login budget of the site's login page.

    rest_framework.urls serves the stock LoginView, which checks passwords with no limit, so it was
    the one password door without a budget. atlasserver/urls.py serves it with ThrottledLoginView.
    """

    def setUp(self) -> None:
        User.objects.create_user(username="guessed", email="g@example.com", password="pw12345678")
        caches["throttle"].clear()

    def test_the_page_refuses_the_check_once_over_budget(self) -> None:
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 3):
            for _ in range(3):
                response = self.client.post(reverse("rest_framework:login"), {"username": "guessed", "password": "x"})
                assert response.status_code == 200, response.status_code

            blocked = self.client.post(
                reverse("rest_framework:login"), {"username": "guessed", "password": "pw12345678"}
            )

        assert blocked.status_code == 429, blocked.status_code
        assert "_auth_user_id" not in self.client.session, "the right password logged in while over budget"

    def test_the_two_login_pages_share_one_budget(self) -> None:
        with mock.patch.object(throttles, "LOGIN_FAILURE_LIMIT", 2):
            for _ in range(2):
                self.client.post(reverse("rest_framework:login"), {"username": "guessed", "password": "x"})

            blocked = self.client.post(reverse("login"), {"username": "guessed", "password": "pw12345678"})

        assert blocked.status_code == 429, blocked.status_code


class PasswordResetLimitTests(TestCase):
    """The reset page sends one mail per POST, so it is metered like the other mail-sending pages."""

    def setUp(self) -> None:
        User.objects.create_user(username="resetme", email="resetme@example.com", password="pw12345678")
        caches["throttle"].clear()
        django_mail.outbox.clear()

    def test_a_failed_reset_mail_does_not_use_the_permit_of_the_address(self) -> None:
        User.objects.create_user(username="unlucky", email="unlucky@example.com", password="x")
        self.addCleanup(caches["throttle"].clear)

        with mock.patch.object(django_mail.EmailMultiAlternatives, "send", side_effect=OSError("no mail server")):
            failed = self.client.post(reverse("password_reset"), {"email": "unlucky@example.com"})
        second = self.client.post(reverse("password_reset"), {"email": "unlucky@example.com"})

        assert failed.status_code == second.status_code == 302
        assert failed["Location"] == second["Location"]
        assert len(django_mail.outbox) == 1, "the second request sent no mail"

    def test_one_mail_per_address_per_interval(self) -> None:
        first = self.client.post(reverse("password_reset"), {"email": "resetme@example.com"})
        second = self.client.post(reverse("password_reset"), {"email": "resetme@example.com"})

        # the same answer both times, so a stranger cannot tell a metered request from a sent mail
        assert first.status_code == 302, first.status_code
        assert second.status_code == 302, second.status_code
        assert len(django_mail.outbox) == 1, len(django_mail.outbox)

    def test_a_client_address_is_refused_once_over_its_budget(self) -> None:
        with mock.patch.object(views, "PASSWORD_RESET_WINDOW_LIMIT", 2):
            statuses = [
                self.client.post(reverse("password_reset"), {"email": f"nobody{n}@example.com"}).status_code
                for n in range(3)
            ]

        assert statuses == [302, 302, 429], statuses


class RadecListColumnTests(TestCase):
    """A radeclist line holds one RA and one Dec: a third column is refused, not silently dropped."""

    def test_a_line_with_the_arcseconds_left_out_is_refused(self) -> None:
        # '00 52 20.21 +56 34' gave RA 0 and Dec 52: the first two tokens read as decimal degrees
        assert splitradeclist_rejects({"radeclist": "00 52 20.21 +56 34"})

    def test_a_trailing_name_is_refused(self) -> None:
        assert splitradeclist_rejects({"radeclist": "10.0 20.0 M31"})
        assert splitradeclist_rejects({"radeclist": "10.0, 20.0, M31"})

    def test_a_sexagesimal_pair_of_six_tokens_is_still_accepted(self) -> None:
        datalist = splitradeclist({"radeclist": "00 52 20.21 +56 34 03.9"})

        assert len(datalist) == 1
        assert abs(datalist[0]["ra"] - 13.084) < 0.01, datalist[0]["ra"]


class CoordinateRangeTests(TestCase):
    """A JSON submission is held to the same coordinate ranges as a radeclist line."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="ranges", email="ranges@example.com", password=None)
        self.client.force_login(self.user)

    def submit(self, ra: float, dec: float) -> t.Any:
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"ra": ra, "dec": dec}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_a_position_off_the_sky_is_refused(self) -> None:
        for ra, dec in ((400.0, 10.0), (-10.0, 10.0), (10.0, 95.0), (10.0, -100.0)):
            response = self.submit(ra, dec)
            assert response.status_code == 400, (ra, dec, response.content)

        assert not Task.objects.exists()

    def test_the_edges_of_the_sky_are_accepted(self) -> None:
        for ra, dec in ((0.0, -90.0), (360.0, 90.0)):
            response = self.submit(ra, dec)
            assert response.status_code == 201, (ra, dec, response.content)


class StackRequestFromTheQueuePageTests(TestCase):
    """The queue page submits a stack request as a radeclist, and the caller's rule applies to it.

    splitradeclist validated each row with a serializer that had no request in its context, so the
    stack rule judged every row as an anonymous caller's and refused it for the accounts it allows.
    """

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="stacklist", email="sl@example.com", password=None)
        self.client.force_login(self.user)

    def submit(self, **fields: t.Any) -> t.Any:
        return self.client.post(
            reverse("task-list"),
            data=json.dumps({"request_type": "SSOSTACK", "radeclist": "mpc Makemake", **fields}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_a_named_account_can_submit_one_as_a_list(self) -> None:
        with override_settings(TEST_USERS=[self.user.pk]):
            response = self.submit()

        assert response.status_code == 201, response.content
        assert Task.objects.filter(request_type="SSOSTACK", mpc_name="Makemake").exists()

    def test_only_a_proper_motion_with_a_value_is_refused(self) -> None:
        # a client can send each field of the form, with null or 0 in the fields that it does not use
        with override_settings(TEST_USERS=[self.user.pk]):
            for value in (None, 0, 0.0):
                response = self.submit(propermotion_ra=value, propermotion_dec=value)
                assert response.status_code == 201, (value, response.content)
            for field in ("propermotion_ra", "propermotion_dec"):
                assert self.submit(**{field: 1.5}).status_code == 400, field

    def test_an_ordinary_account_still_cannot(self) -> None:
        response = self.submit()

        assert response.status_code == 400, response.content
        assert not Task.objects.filter(request_type="SSOSTACK").exists()


class SubmissionBodyShapeTests(TestCase):
    """A JSON body that is not an object is a 400, not a server error."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="bodyshape", email="bs@example.com", password=None)
        self.client.force_login(self.user)

    def test_a_string_body_naming_the_list_field_is_refused(self) -> None:
        # "radeclist" in "radeclist" is True for a string, and the subscript that followed raised
        for body in ('"radeclist"', '["radeclist"]'):
            response = self.client.post(
                reverse("task-list"), data=body, content_type="application/json", HTTP_ACCEPT="application/json"
            )
            assert response.status_code == 400, (body, response.status_code)


class FullUpdateValidationTests(TestCase):
    """A PUT writes only the fields it sends, so it is validated against the stored task as a PATCH is."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="putter", email="put@example.com", password=None)
        self.client.force_login(self.user)

    def put(self, task: Task, body: dict[str, t.Any]) -> t.Any:
        return self.client.put(
            reverse("task-detail", args=[task.id]),
            data=json.dumps(body),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

    def test_coordinates_cannot_be_added_to_an_mpc_task(self) -> None:
        task = Task.objects.create(user=self.user, mpc_name="Ceres")

        response = self.put(task, {"ra": 10.0, "dec": 20.0})

        # a 400, where the check constraint answered the write with a 500
        assert response.status_code == 400, response.content
        task.refresh_from_db()
        assert task.ra is None

    def test_an_upper_bound_is_checked_against_the_stored_lower_bound(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0, mjd_min=80000.0)

        response = self.put(task, {"mjd_max": 70000.0})

        assert response.status_code == 400, response.content

    def test_a_comment_alone_is_accepted(self) -> None:
        task = Task.objects.create(user=self.user, mpc_name="Ceres")

        response = self.put(task, {"comment": "edited"})

        assert response.status_code == 200, response.content
        task.refresh_from_db()
        assert task.comment == "edited"
        assert task.mpc_name == "Ceres"


class ImageRequestTypeIsFixedTests(TestCase):
    """An image request stays one, so the per-user cap on live image requests counts them all."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="flipper", email="flip@example.com", password=None)
        self.client.force_login(self.user)

    def test_an_image_request_cannot_be_changed_into_a_photometry_task(self) -> None:
        parent = Task.objects.create(user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        child = Task.objects.create(user=self.user, ra=1.0, dec=2.0, parent_task=parent, request_type="IMGZIP")

        response = self.client.patch(
            reverse("task-detail", args=[child.id]),
            data=json.dumps({"request_type": "FP"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 400, response.content
        child.refresh_from_db()
        assert child.request_type == "IMGZIP"


class InvalidCursorTests(TestCase):
    """A cursor whose position the column cannot read is an invalid cursor, not a server error."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="cursor", email="cursor@example.com", password=None)
        self.client.force_login(self.user)
        Task.objects.create(user=self.user, ra=1.0, dec=2.0)

    def test_a_position_that_is_not_a_number_answers_404(self) -> None:
        cursor = base64.b64encode(b"p=abc").decode()

        response = self.client.get(f"{reverse('task-list')}?cursor={cursor}", HTTP_ACCEPT="application/json")

        assert response.status_code == 404, response.content

    def test_a_position_that_is_not_a_date_answers_404(self) -> None:
        cursor = base64.b64encode(b"p=abc").decode()

        response = self.client.get(
            f"{reverse('task-list')}?ordering=timestamp&cursor={cursor}", HTTP_ACCEPT="application/json"
        )

        assert response.status_code == 404, response.content

    def test_a_date_outside_the_range_of_a_datetime_answers_404(self) -> None:
        # The conversion of each of these positions to UTC goes past year 9999 or before year 1.
        for position in (b"9999-12-31T23:59:59-23:00", b"0001-01-01T00:00:00%2B23:00"):
            for ordering in ("timestamp", "-timestamp"):
                for reverse_flag in (b"", b"&r=1"):
                    cursor = base64.b64encode(b"p=" + position + reverse_flag).decode()
                    with self.subTest(position=position, ordering=ordering, reverse=reverse_flag):
                        response = self.client.get(
                            f"{reverse('task-list')}?ordering={ordering}&cursor={cursor}",
                            HTTP_ACCEPT="application/json",
                        )

                        assert response.status_code == 404, response.content

    def test_a_date_with_an_offset_still_pages(self) -> None:
        # The position goes to the filter as UTC. A task at 12:00 UTC is after 13:00+02:00.
        task = Task.objects.get(user=self.user)
        task.timestamp = dt.datetime(2024, 1, 1, 12, 0, tzinfo=dt.UTC)
        task.save(update_fields=["timestamp"])
        cursor = base64.b64encode(b"p=2024-01-01T13:00:00%2B02:00").decode()

        response = self.client.get(
            f"{reverse('task-list')}?ordering=timestamp&cursor={cursor}", HTTP_ACCEPT="application/json"
        )

        assert response.status_code == 200, response.content
        assert [row["id"] for row in response.json()["results"]] == [task.id], response.content


class ImageRequestOfAnUnfinishedTaskTests(TestCase):
    """The 404 the schema documents, where a redirect read the same as a created request."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="early", email="early@example.com", password=None)
        self.client.force_login(self.user)

    def test_a_task_still_in_the_queue_answers_404(self) -> None:
        task = Task.objects.create(user=self.user, ra=1.0, dec=2.0)

        response = self.client.post(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 404, response.status_code
        assert not Task.objects.filter(parent_task_id=task.id).exists()

    def test_a_task_that_finished_with_an_error_answers_404(self) -> None:
        task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), error_msg="No data returned"
        )

        response = self.client.post(reverse("requestimages", args=[task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 404, response.status_code


class ArchivedTaskWritesTests(TestCase):
    """A task the owner deleted is gone for every action of the viewset, not only for retrieve."""

    def setUp(self) -> None:
        self.user = User.objects.create_user(username="archiver", email="arch@example.com", password=None)
        self.client.force_login(self.user)
        self.task = Task.objects.create(
            user=self.user, ra=1.0, dec=2.0, finishtimestamp=timezone.now(), is_archived=True
        )

    def test_an_archived_task_cannot_be_edited(self) -> None:
        response = self.client.patch(
            reverse("task-detail", args=[self.task.id]),
            data=json.dumps({"comment": "back from the dead"}),
            content_type="application/json",
            HTTP_ACCEPT="application/json",
        )

        assert response.status_code == 404, response.content

    def test_an_archived_task_cannot_be_deleted_again(self) -> None:
        response = self.client.delete(reverse("task-detail", args=[self.task.id]), HTTP_ACCEPT="application/json")

        assert response.status_code == 404, response.content


class UserDeletionReclaimsFilesTests(TestCase):
    """Deleting an account reclaims the result files of its tasks, which the cascade never does."""

    def test_the_result_files_go_with_the_account(self) -> None:
        user = User.objects.create_user(username="leaver", email="leaver@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())

        with tempfile.TemporaryDirectory() as tmpdir, override_settings(STATIC_ROOT=tmpdir):
            resultfile = Path(tmpdir, f"{task.localresultfileprefix()}.txt")
            resultfile.parent.mkdir(parents=True, exist_ok=True)
            resultfile.touch()
            pdffile = resultfile.with_suffix(".pdf")
            pdffile.touch()

            user.delete()

            assert not resultfile.exists(), "the data file outlived its account"
            assert not pdffile.exists(), "the plot outlived its account"

        assert not Task.objects.filter(id=task.id).exists()

    def test_the_task_rows_are_locked_before_the_files_go(self) -> None:
        # a PDF render publishes its file only while the row of its task is live, under a lock on
        # that row. Without the same lock here, the render can publish after the files went.
        user = User.objects.create_user(username="lockleaver", email="ll@example.com", password=None)
        other = User.objects.create_user(username="lockother", email="lo@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        child = Task.objects.create(user=other, ra=1.0, dec=2.0, request_type="IMGZIP", parent_task=task)
        events: list[str] = []
        real_select_for_update = models.QuerySet.select_for_update

        def record(queryset: models.QuerySet, *args: t.Any, **kwargs: t.Any) -> models.QuerySet:
            events.append(queryset.model.__name__)
            return real_select_for_update(queryset, *args, **kwargs)

        with (
            tempfile.TemporaryDirectory() as tmpdir,
            override_settings(STATIC_ROOT=tmpdir),
            mock.patch.object(models.QuerySet, "select_for_update", record),
            mock.patch.object(Task, "delete_result_files", autospec=True) as deletefiles,
            CaptureQueriesContext(connection) as queries,
        ):
            deletefiles.side_effect = lambda *_args, **_kwargs: events.append("files")
            user.delete()

        assert "Task" in events, events
        assert events.index("Task") < events.index("files"), events
        if connection.features.has_select_for_update:
            lockedsql = [q["sql"] for q in queries if "FOR UPDATE" in q["sql"] and "forcephot_task" in q["sql"]]
            assert any(str(task.id) in sql and str(child.id) in sql for sql in lockedsql), lockedsql


class FluxAxisLimitsTests(SimpleTestCase):
    """The light curve axis range is ordered and contains the measurements."""

    def test_data_inside_the_window_sets_the_range(self) -> None:
        assert views.flux_axis_limits(100, 101) == (100, 101)

    def test_outliers_are_clipped_to_the_window(self) -> None:
        assert views.flux_axis_limits(-5000, 90000) == (-200, 40000)

    def test_bright_data_above_the_window_is_shown(self) -> None:
        assert views.flux_axis_limits(50000, 60000) == (50000, 60000)

    def test_negative_data_below_the_window_is_shown(self) -> None:
        assert views.flux_axis_limits(-900, -300) == (-900, -300)

    def test_a_constant_flux_gets_a_non_zero_range(self) -> None:
        ymin, ymax = views.flux_axis_limits(500, 500)
        assert ymin < 500 < ymax, (ymin, ymax)

    def test_a_constant_flux_above_the_window_gets_a_range_around_it(self) -> None:
        ymin, ymax = views.flux_axis_limits(50000, 50000)
        assert ymin < 50000 < ymax, (ymin, ymax)


class NoDataTaskTests(TestCase):
    """A task with no measurements finishes with its message and is not run again."""

    def test_a_result_with_no_data_finishes_the_task_without_a_retry(self) -> None:
        user = User.objects.create_user(username="nodata", email="nodata@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0)

        with tempfile.TemporaryDirectory() as tmpdir:
            resultfile = Path(tmpdir, "job00001.txt")
            resultfile.write_text("###MJD m dm uJy duJy\n", encoding="utf-8")

            def runtask(task: Task, logfunc: t.Any, slotid: int | None = None) -> tuple[Path, str | None]:
                # the end of runtask() for a forced photometry task, after the copy from the remote host
                return resultfile, taskrunner_main.clean_result_file(resultfile, lambda _msg: None)

            with (
                mock.patch.object(taskrunner_main, "runtask", side_effect=runtask),
                mock.patch.object(taskrunner_main, "log_general"),
                mock.patch.object(taskrunner_main, "notify_finished"),
                mock.patch.object(taskrunner_main.time, "sleep") as sleep,
            ):
                taskrunner_main.do_task(Task.objects.get(id=task.id), slotid=0)

        task.refresh_from_db()
        assert task.error_msg == "No data returned"
        assert task.finishtimestamp is not None, "the task stays queued, so the runner will run it again"
        assert not sleep.called
        assert task.retry_after is None, "the runner took the retry path"

    def test_a_stack_message_that_is_not_utf8_finishes_the_task(self) -> None:
        # One byte that is not UTF-8 in the remote output raised UnicodeDecodeError. The slot
        # process then ended, and the task started again with no limit.
        user = User.objects.create_user(username="nostack", email="nostack@example.com", password=None)
        task = Task.objects.create(user=user, mpc_name="Makemake", request_type="SSOSTACK", mjd_min=59000.0)
        proc = mock.MagicMock(returncode=0)
        proc.communicate.return_value = ("", "")

        with tempfile.TemporaryDirectory() as tmpdir:
            resultsdir = Path(tmpdir, "results")

            def download(copies: t.Any, *_args: t.Any) -> bool:
                # the message of stack_rock.sh, and no image stack
                Path(resultsdir, taskrunner_main.jobfilename(task.id, ".txt")).write_bytes(b"No images for Caf\xe9\n")
                return True

            with (
                mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", resultsdir),
                mock.patch.object(taskrunner_main, "ssh_options", return_value=["-oControlPath=~/x/atlas-0"]),
                mock.patch.object(taskrunner_main, "open_ssh_master", return_value=True),
                mock.patch("subprocess.Popen", return_value=proc),
                mock.patch.object(taskrunner_main, "task_exists", return_value=True),
                mock.patch.object(taskrunner_main, "download_task_files", side_effect=download),
            ):
                resultfile, error_msg = taskrunner_main.runtask(task, logfunc=lambda _msg: None, slotid=0)

        assert resultfile is not None
        assert error_msg == "No images for Caf�", error_msg

    def test_a_result_that_this_server_cannot_clean_gives_a_new_attempt(self) -> None:
        user = User.objects.create_user(username="fulldisk", email="fulldisk@example.com", password=None)
        task = Task.objects.create(user=user, ra=1.0, dec=2.0)
        proc = mock.MagicMock(returncode=0)
        proc.communicate.return_value = ("", "")

        with tempfile.TemporaryDirectory() as tmpdir:
            resultsdir = Path(tmpdir, "results")

            def download(copies: t.Any, *_args: t.Any) -> bool:
                Path(resultsdir, taskrunner_main.jobfilename(task.id, ".txt")).write_text("text", encoding="utf-8")
                return True

            with (
                mock.patch.object(taskrunner_main.settings, "RESULTS_DIR", resultsdir),
                mock.patch.object(taskrunner_main, "ssh_options", return_value=["-oControlPath=~/x/atlas-0"]),
                mock.patch.object(taskrunner_main, "open_ssh_master", return_value=True),
                mock.patch("subprocess.Popen", return_value=proc),
                mock.patch.object(taskrunner_main, "task_exists", return_value=True),
                mock.patch.object(taskrunner_main, "download_task_files", side_effect=download),
                mock.patch.object(taskrunner_main, "clean_result_file", side_effect=OSError(28, "disk full")) as clean,
            ):
                result = taskrunner_main.runtask(task, logfunc=lambda _msg: None, slotid=0)

        clean.assert_called_once()
        assert result == (None, None), result


class ResultFileProblemTests(SimpleTestCase):
    """The runner accepts a result file only if it holds forced photometry rows."""

    def check(self, content: str) -> str | None:
        return self.clean(content)[0]

    @staticmethod
    def clean(content: str) -> tuple[str | None, str, list[str]]:
        """Clean a file with this content. Return the problem, the content after it, and the log."""
        logged: list[str] = []
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir, "job00001.txt")
            path.write_text(content, encoding="utf-8")
            problem = taskrunner_main.clean_result_file(path, logged.append)
            assert [entry.name for entry in Path(tmpdir).iterdir()] == [path.name]
            return problem, path.read_text(encoding="utf-8"), logged

    def test_an_empty_file_has_no_data(self) -> None:
        assert self.check("") == "No data returned"

    def test_a_header_alone_has_no_data(self) -> None:
        assert self.check("###MJD m dm uJy duJy\n") == "No data returned"

    def test_a_diagnostic_line_goes_and_the_rows_stay(self) -> None:
        header, row = "###MJD m dm uJy", "59000.1 18.2 0.1 100"
        for lines in (
            [header, "warning: something odd", row],
            ["ERROR first line", header, row],
            [header, row, "a b c d"],
        ):
            with self.subTest(lines=lines):
                problem, content, logged = self.clean("\n".join(lines) + "\n")

                assert problem is None, problem
                assert content == f"{header}\n{row}\n", content
                assert "removed 1 lines" in logged[0], logged

    def test_a_damaged_photometry_row_gives_an_error(self) -> None:
        # the light curve is not complete, and its user must know this
        header, row = "###MJD m dm uJy", "59000.1 18.2 0.1 100"
        for damaged in ("59000.2 18.2", f"{row} 7", "59000.2 18.2 0.1 x", "x 18.2 0.1 100"):
            with self.subTest(damaged=damaged):
                content = f"{header}\n{row}\n{damaged}\n"
                problem, left, logged = self.clean(content)

                assert problem == "Could not parse the result file", problem
                assert left == content, left
                assert any(damaged in line for line in logged), logged

    def test_a_full_local_disk_leaves_no_second_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmpdir:
            path = Path(tmpdir, "job00001.txt")
            path.write_text("###MJD m dm uJy\n59000.1 18.2 0.1 100\na warning\n", encoding="utf-8")
            with mock.patch.object(Path, "replace", side_effect=OSError(28, "No space left on device")):
                try:
                    taskrunner_main.clean_result_file(path, lambda _msg: None)
                except OSError as ex:
                    raised = ex.errno
                else:
                    raised = None

            assert raised == 28, raised
            assert [entry.name for entry in Path(tmpdir).iterdir()] == [path.name]

    def test_a_data_row_is_fine(self) -> None:
        content = "###MJD m dm uJy\n59000.1 18.2 0.1 100\n"
        assert self.clean(content) == (None, content, [])

    def test_the_full_result_format_is_fine(self) -> None:
        assert self.check(RESULTFILE_HEADER + "\n" + RESULTFILE_DATAROW) is None

    def test_one_message_line_has_no_data(self) -> None:
        assert self.check("No data found for this target\n") == "No data returned"

    def test_diagnostic_text_alone_is_not_photometry(self) -> None:
        assert self.check("error\nfailed\n") == "Could not parse the result file"

    def test_a_header_without_the_flux_column_cannot_be_parsed(self) -> None:
        assert self.check("###MJD m dm\n59000.1 18.2 0.1\n") == "Could not parse the result file"

    def test_a_short_row_alone_cannot_be_parsed(self) -> None:
        assert self.check("###MJD m dm uJy\nwarning\n") == "Could not parse the result file"

    def test_text_in_a_numeric_column_cannot_be_parsed(self) -> None:
        assert self.check("###MJD m dm uJy\nERROR: no data found\n") == "Could not parse the result file"


class CoordChartTests(TestCase):
    """The coordinate chart is public, so the JSON it sends carries the task ids and the coordinates.

    It names no owner. The task page shows the owner only to the owner and to staff.
    """

    def setUp(self) -> None:
        caches["usagestats"].clear()
        self.addCleanup(caches["usagestats"].clear)
        self.user = User.objects.create_user("chartowner", "chartowner@example.com", "pw")

    def chart_body(self) -> str:
        response = self.client.get(reverse("statscoordchart"))
        assert response.status_code == 200, response.status_code
        return response.content.decode()

    @staticmethod
    def columns_of(body: str) -> dict[str, list]:
        """Return the columns of the one data source in the chart JSON, by name."""

        def sources(node: object) -> t.Iterator[dict]:
            if isinstance(node, dict):
                if node.get("name") == "ColumnDataSource":
                    yield node
                for value in node.values():
                    yield from sources(value)
            elif isinstance(node, list):
                for value in node:
                    yield from sources(value)

        found = list(sources(json.loads(body)["item"]))
        assert len(found) == 1, found
        return dict(found[0]["attributes"]["data"]["entries"])

    def test_the_chart_carries_the_task_ids_and_coordinates(self) -> None:
        task = Task.objects.create(user=self.user, ra=10.0, dec=20.0)

        body = self.chart_body()
        columns = self.columns_of(body)

        assert set(columns) == {"taskid", "ra", "dec"}, body
        assert columns["taskid"] == [task.id], columns
        assert "@taskid" in body
        assert "@ra" in body
        assert "chartowner" not in body

    def test_a_task_without_coordinates_is_not_a_point(self) -> None:
        Task.objects.create(user=self.user, ra=10.0, dec=20.0)
        Task.objects.create(user=self.user, ra=None, dec=None, mpc_name="Makemake", mjd_min=None)

        columns = self.columns_of(self.chart_body())

        assert columns["ra"] == [10.0], columns
        assert columns["dec"] == [20.0], columns


class ChartQueryStringTests(TestCase):
    """The chart endpoints send a query string back to the bare path, so the page cache is one entry."""

    def test_a_query_string_is_redirected_to_the_path(self) -> None:
        response = self.client.get(f"{reverse('statscoordchart')}?r=1")

        assert response.status_code == 302, response.status_code
        assert response["Location"] == reverse("statscoordchart")

    def test_a_query_string_that_parses_to_nothing_is_redirected_too(self) -> None:
        # "?&&" gives an empty QueryDict but a distinct cache key
        response = self.client.get(f"{reverse('statscoordchart')}?&&")

        assert response.status_code == 302, response.status_code


class StatsFragmentQueryStringTests(TestCase):
    """The two fragments of the stats page send a query string back to the bare path, as the charts do."""

    def test_a_query_string_is_redirected_to_the_path(self) -> None:
        for name in ("statsshortterm", "statslongterm"):
            response = self.client.get(f"{reverse(name)}?n=1")

            assert response.status_code == 302, (name, response.status_code)
            assert response["Location"] == reverse(name), name

    def test_only_get_and_head_are_permitted(self) -> None:
        # the page cache stores no answer to a different method, so each one is a full rebuild
        for name in ("statsshortterm", "statslongterm", "statscoordchart", "statsusagechart"):
            for method in ("OPTIONS", "POST", "PROPFIND"):
                assert self.client.generic(method, reverse(name)).status_code == 405, (name, method)


@override_settings(DEBUG=False, ADMINS=[("Admin", "admin@example.com")], SERVER_EMAIL="server@example.com")
class ErrorMailTests(TestCase):
    """The mail that reports a server error to the administrators."""

    password = "Invented-Zebra-4711"  # noqa: S105

    def setUp(self) -> None:
        for alias in ("default", "throttle"):
            caches[alias].clear()
            self.addCleanup(caches[alias].clear)
        User.objects.create_user(username="reporter", email="reporter@example.com", password=self.password)
        self.client.raise_request_exception = False

    def assert_no_password(self, response: t.Any, *secrets: str) -> None:
        assert response.status_code == 500, response.status_code
        assert django_mail.outbox, "no error mail"
        for message in django_mail.outbox:
            assert isinstance(message, django_mail.EmailMultiAlternatives)
            # the HTML part shows the local variables of each frame
            assert not message.alternatives
            for text in (message.subject, message.body):
                for secret in (self.password, *secrets):
                    assert secret not in text, [line for line in text.splitlines() if secret in line][:3]

    @staticmethod
    def broken_database(start: str = "", table: str = "auth_user") -> t.Any:
        """Return a context in which each statement on the table that starts with this text fails."""

        def refuse(execute: t.Any, sql: str, params: t.Any, many: bool, context: t.Any) -> t.Any:
            if table in sql and sql.startswith(start):
                msg = "the server went away"
                raise OperationalError(2013, msg)
            return execute(sql, params, many, context)

        return connection.execute_wrapper(refuse)

    def test_the_registration_page_hides_the_password(self) -> None:
        fields = {"username": "newcomer", "email": "n@example.com"}
        with self.broken_database():
            response = self.client.post(
                reverse("register"), {**fields, "password1": self.password, "password2": self.password}
            )

        self.assert_no_password(response)

    def test_the_token_endpoint_hides_the_password(self) -> None:
        fields = {"username": "reporter", "password": self.password}
        for contenttype in (MULTIPART_CONTENT, "application/json"):
            django_mail.outbox.clear()
            with self.broken_database():
                response = self.client.post(reverse("api-token-auth"), fields, content_type=contenttype)

            self.assert_no_password(response)

    def test_a_basic_header_hides_the_password(self) -> None:
        credentials = base64.b64encode(f"reporter:{self.password}".encode()).decode()
        with self.broken_database():
            response = self.client.get(
                reverse("task-list"), headers={"authorization": f"Basic {credentials}", "accept": "application/json"}
            )

        self.assert_no_password(response, credentials)

    def test_a_failed_write_of_a_new_hash_hides_the_password(self) -> None:
        # a login writes a new hash if the parameters of the old hash are not the present ones
        weak = PBKDF2PasswordHasher().encode(self.password, "abcdefgh", iterations=1)
        User.objects.update(password=weak)
        with (
            override_settings(PASSWORD_HASHERS=["django.contrib.auth.hashers.PBKDF2PasswordHasher"]),
            self.broken_database("UPDATE"),
        ):
            response = self.client.post(reverse("login"), {"username": "reporter", "password": self.password})

        self.assert_no_password(response, weak)

    def test_a_token_header_hides_the_token(self) -> None:
        key = "0123456789abcdef0123456789abcdef01234567"
        with self.broken_database(table="authtoken_token"):
            response = self.client.get(
                reverse("task-list"), headers={"authorization": f"Token {key}", "accept": "application/json"}
            )

        self.assert_no_password(response, key)

    def test_an_error_before_the_view_hides_the_password_and_the_session(self) -> None:
        # the admin site reads the session before a decorator of its view runs
        user = User.objects.get(username="reporter")
        User.objects.update(is_staff=True, is_superuser=True)
        for path in (reverse("email_change"), reverse("admin:password_change"), reverse("admin:login")):
            with self.subTest(path=path):
                django_mail.outbox.clear()
                self.client.force_login(user)
                sessionkey = self.client.cookies[settings.SESSION_COOKIE_NAME].value
                names = ("password", "old_password", "new_password1", "new_password2")
                with self.broken_database(table="django_session"):
                    response = self.client.post(path, dict.fromkeys(names, self.password))

                self.assert_no_password(response, sessionkey)

    # the middleware refuses this charset, so the test goes without it to reach the handler
    @modify_settings(MIDDLEWARE={"remove": ["atlasserver.forcephot.middleware.refuse_unusual_charsets"]})
    def test_text_that_utf8_cannot_encode_gives_one_error_mail(self) -> None:
        body = (
            '--B\r\nContent-Disposition: form-data; name="username"\r\n\r\n\\ud800\r\n'
            f'--B\r\nContent-Disposition: form-data; name="password"\r\n\r\n{self.password}\r\n--B--\r\n'
        )
        response = self.client.generic(
            "POST",
            # the report shows the values with repr, but the names as they are
            reverse("login") + "?\\ud800=1",
            body.encode(),
            content_type="multipart/form-data; boundary=B; charset=raw_unicode_escape",
        )

        self.assert_no_password(response)
        assert len(django_mail.outbox) == 1, len(django_mail.outbox)
        assert "\\ud800 = '1'" in django_mail.outbox[0].body
        django_mail.outbox[0].message().as_bytes()

    def test_a_charset_that_can_give_a_lone_surrogate_is_refused(self) -> None:
        # no login: each server error of an anonymous request is a mail to the administrators
        body = b'--B\r\nContent-Disposition: form-data; name="username"\r\n\r\n\\ud800\r\n--B--\r\n'
        for path in (reverse("login"), reverse("admin:login"), reverse("password_reset"), reverse("register")):
            for charset, status in (("raw_unicode_escape", 400), ("utf-7", 400), ("hex", 400), ("UTF8", 200)):
                with self.subTest(path=path, charset=charset):
                    contenttype = f"multipart/form-data; boundary=B; charset={charset}"
                    response = self.client.generic("POST", path, body, content_type=contenttype)
                    assert response.status_code == status, response.status_code
        response = self.client.get(f"{reverse('login')}?next=/%5Cud800", CONTENT_TYPE="a/b; charset=raw_unicode_escape")
        assert response.status_code == 400, response.status_code
        assert not django_mail.outbox

    def test_the_number_of_error_mails_in_a_window_has_a_limit(self) -> None:
        def cause_errors() -> int:
            django_mail.outbox.clear()
            with self.broken_database():
                for _ in range(errorreports.ERROR_MAIL_LIMIT + 3):
                    self.client.post(reverse("login"), {"username": "reporter", "password": "x"})
            return len(django_mail.outbox)

        assert cause_errors() == errorreports.ERROR_MAIL_LIMIT
        notes = [errorreports.HELD_BACK_NOTE in message.body for message in django_mail.outbox]
        assert notes == [False] * (errorreports.ERROR_MAIL_LIMIT - 1) + [True], notes

        # the next window permits new mails, and a broken cache does not remove the limit
        caches["throttle"].clear()
        with (
            mock.patch("atlasserver.forcephot.throttles.hold_lock", side_effect=OSError("disk full")),
            mock.patch.object(ErrorMailHandler, "_localwindow", (0, 0.0)),
        ):
            assert cause_errors() == errorreports.ERROR_MAIL_LIMIT

    def test_a_deliberate_503_sends_no_mail(self) -> None:
        user = User.objects.get(username="reporter")
        task = Task.objects.create(user=user, ra=1.0, dec=2.0, finishtimestamp=timezone.now())
        resultfile = Path(settings.STATIC_ROOT, f"{task.localresultfileprefix()}.txt")
        resultfile.parent.mkdir(parents=True, exist_ok=True)
        resultfile.touch()
        self.addCleanup(resultfile.unlink)
        # no assertLogs here: it takes the handlers away, and the mail handler with them
        with locks.try_lock(f"pdfplot-lock-{task.id}"):
            response = self.client.get(reverse("taskpdfplot", args=[task.id]))

        assert response.status_code == 503, response.status_code
        assert not django_mail.outbox

    def test_an_invalid_request_type_gives_a_validation_error(self) -> None:
        self.client.force_login(User.objects.get(username="reporter"))
        response = self.client.post(
            reverse("task-list"),
            '{"ra": 1, "dec": 2, "request_type": "\\ud800"}',
            content_type="application/json",
            headers={"accept": "application/json"},
        )

        assert response.status_code == 400, response.status_code
        assert "request_type must be one of FP" in response.content.decode(), response.content
        assert not django_mail.outbox

    def test_an_error_of_the_report_stays_in_the_handler(self) -> None:
        # each middleware layer reports an error of the handler as a new server error
        with (
            self.broken_database(),
            mock.patch("django.utils.log.AdminEmailHandler.emit", side_effect=UnicodeError("bad text")) as emit,
            mock.patch.object(ErrorMailHandler, "handleError") as handled,
        ):
            response = self.client.post(reverse("login"), {"username": "reporter", "password": self.password})

        assert response.status_code == 500, response.status_code
        assert emit.call_count == 1, emit.call_count
        assert handled.call_count == 1, handled.call_count

    def test_an_error_of_the_mail_server_stays_in_the_handler(self) -> None:
        # The test runner replaces settings.MAILERS, so the values come from the module.
        mailers = importlib.import_module("atlasserver.settings").MAILERS
        logconfig: dict[str, t.Any] = dict(settings.LOGGING)
        handler = logconfig["handlers"]["mail_admins"]

        assert mailers[handler["using"]]["OPTIONS"]["fail_silently"] is True
        assert "fail_silently" not in mailers["default"]["OPTIONS"], "a failed registration mail is silent"
        assert logconfig["loggers"]["django"]["handlers"][-1] == "mail_admins"


class SuspiciousRequestMailTests(TestCase):
    """A SuspiciousOperation is logged at ERROR, and the "django" logger mails ADMINS.

    An anonymous client can send such a request in a loop, and each mail uses the mail account that
    the verification and the result mails also use.
    """

    def setUp(self) -> None:
        # with no error mail left in the window, each of these tests passes and shows nothing
        caches["throttle"].clear()
        self.addCleanup(caches["throttle"].clear)

    @override_settings(ADMINS=[("Admin", "admin@example.com")])
    def test_a_404_sends_no_admin_mail(self) -> None:
        # Django logs a 404 at WARNING, and mail_admins handles only ERROR, so the stock handler
        # sends nothing for one
        django_mail.outbox.clear()

        missingpage = self.client.get("/no-such-page/")
        missingtask = self.client.get(reverse("task-detail", args=[999999]), HTTP_ACCEPT="application/json")

        assert (missingpage.status_code, missingtask.status_code) == (404, 404)
        assert not django_mail.outbox, [message.subject for message in django_mail.outbox]

    @override_settings(ADMINS=[("Admin", "admin@example.com")])
    def test_too_many_fields_send_no_admin_mail(self) -> None:
        django_mail.outbox.clear()

        response = self.client.get(f"{reverse('login')}?{'&' * 1001}")

        assert response.status_code == 400, response.status_code
        assert not django_mail.outbox, [message.subject for message in django_mail.outbox]


class PasswordResetLimitPageTests(TestCase):
    def test_the_over_budget_page_says_why(self) -> None:
        caches["throttle"].clear()
        with mock.patch.object(views, "PASSWORD_RESET_WINDOW_LIMIT", 0):
            response = self.client.post(reverse("password_reset"), {"email": "x@example.com"})

        assert response.status_code == 429, response.status_code
        assert "Too many password reset requests" in response.content.decode()


class RemoteScriptMetadataTests(SimpleTestCase):
    """The task runner starts the scripts on sc01 with uv, which reads the inline metadata block.

    A script that fails there writes no result file, and the task runner then starts the task
    again without a limit.
    """

    scripts: t.ClassVar[list[Path]] = sorted(Path(atlastaskrunner.__file__).parent.glob("taskrunner/atlas_*.py"))

    @staticmethod
    def metadata(script: Path) -> dict[str, t.Any]:
        # the regular expression of the reference implementation in PEP 723
        found = re.search(
            r"(?m)^# /// (?P<type>[a-zA-Z0-9-]+)$\s(?P<content>(^#(| .*)$\s)+)^# ///$",
            script.read_text(encoding="utf-8"),
        )
        assert found is not None, script.name
        assert found["type"] == "script", script.name
        content = "".join(line[2:] if line.startswith("# ") else line[1:] for line in found["content"].splitlines(True))
        return tomllib.loads(content)

    def test_the_scripts_are_found(self) -> None:
        assert len(self.scripts) >= 3, self.scripts

    def test_the_python_version_is_that_of_the_project(self) -> None:
        project = tomllib.loads(Path(settings.BASE_DIR, "pyproject.toml").read_text(encoding="utf-8"))
        for script in self.scripts:
            with self.subTest(script=script.name):
                assert self.metadata(script)["requires-python"] == project["project"]["requires-python"]

    def test_the_block_lists_each_package_that_the_script_imports(self) -> None:
        for script in self.scripts:
            tree = ast.parse(script.read_text(encoding="utf-8"), filename=str(script))
            imported = {
                alias.name.partition(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.Import)
                for alias in node.names
            }
            imported |= {
                node.module.partition(".")[0]
                for node in ast.walk(tree)
                if isinstance(node, ast.ImportFrom) and node.module and not node.level
            }
            packages = imported - sys.stdlib_module_names
            listed = {
                re.split(r"[^A-Za-z0-9._-]", dependency, maxsplit=1)[0]
                for dependency in self.metadata(script)["dependencies"]
            }
            with self.subTest(script=script.name):
                assert packages == listed, (packages, listed)
