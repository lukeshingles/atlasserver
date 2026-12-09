import datetime as dt
import typing as t
from typing import override

from django.core.exceptions import ValidationError
from django.db.models import Field
from django.utils import timezone
from rest_framework.exceptions import NotFound
from rest_framework.pagination import _reverse_ordering
from rest_framework.pagination import CursorPagination
from rest_framework.response import Response
from rest_framework.utils.urls import remove_query_param

if t.TYPE_CHECKING:
    from django.db.models import QuerySet
    from rest_framework.request import Request

    from atlasserver.forcephot.models import Task


class TaskPagination(CursorPagination):
    cursor_query_param = "cursor"
    ordering = ["id"]
    template = "rest_framework/pagination/older_and_newer.html"
    page_size_query_param = "pagesize"
    # without a bound, ?pagesize=100000 serialises a user's entire task history in one response
    max_page_size = 100
    querysetcount: int | None = None
    pagefirsttaskposition: int | None = None  # with ordered tasks, the position of the first page time
    previous_is_top = False

    @override
    def get_ordering(self, request: Request, queryset: QuerySet[Task], view: t.Any) -> tuple[str, ...]:
        """Return the requested ordering with the primary key appended as a tiebreaker.

        Rows sharing an ordering value (every task from one radeclist submission has the same
        timestamp) otherwise have no deterministic order, and the database may return them
        differently for the ascending scan of a next page and the descending scan of a previous
        page, giving reversed or mixed page contents when walking backwards.
        """
        ordering = tuple(super().get_ordering(request, queryset, view))
        if not any(field.lstrip("-") == "id" for field in ordering):
            ordering = (*ordering, "-id" if ordering[0].startswith("-") else "id")
        return ordering

    # narrower than the base signature, which also accepts a plain Sequence: the body filters and
    # orders, and this paginator is only ever given the task queryset
    def paginate_queryset(  # type: ignore[override]  # ty: ignore[incompatible-method-override]
        self, queryset: QuerySet[Task], request: Request, view: t.Any = None
    ) -> list[Task] | None:
        queryset_full = queryset

        self.page_size = self.get_page_size(request)
        if not self.page_size:
            return None

        # after the page_size check, so that a request which is not paginated at all does not pay
        # for a count it will never report
        self.querysetcount = queryset.count()

        self.base_url = request.build_absolute_uri()
        # list(): get_ordering returns a tuple, and the attribute is declared as a list
        self.ordering = list(self.get_ordering(request, queryset, view))

        self.cursor = self.decode_cursor(request)
        current_position: str | None
        if self.cursor is None:
            (offset, reverse, current_position) = (0, False, None)
        else:
            # the stubs declare Cursor.position as int | None, but decode_cursor produces str | None
            (offset, reverse, rawposition) = self.cursor
            current_position = str(rawposition) if rawposition is not None else None

        # Cursor pagination always enforces an ordering.
        if reverse:
            queryset = queryset.order_by(*_reverse_ordering(self.ordering))
        else:
            queryset = queryset.order_by(*self.ordering)

        self.previous_is_top = False

        order = self.ordering[0]
        is_reversed = order.startswith("-")
        order_attr = order.lstrip("-")

        # If we have a cursor with a fixed position then filter by that.
        if current_position is not None:
            # Test for: (cursor reversed) XOR (queryset reversed)
            if reverse != is_reversed:
                kwargs = {f"{order_attr}__lt": current_position}
            else:
                kwargs = {f"{order_attr}__gt": current_position}

            queryset = self._filter_by_position(queryset, kwargs)

        # If we have an offset cursor then offset the entire page by that amount.
        # We also always fetch an extra item in order to determine if there is a
        # page following on from this one.
        results = list(queryset[offset : offset + self.page_size + 1])
        self.page = list(results[: self.page_size])

        # Count the tasks displayed before this page. The comparison follows the ordering in use
        # (which is not necessarily by id, see the view's ordering_fields), and current_position
        # is passed through as the string that decode_cursor produced. The cursor offset is how
        # DRF pages through rows that share an ordering value (every task from one radeclist
        # submission has the same timestamp): a forward cursor skips offset rows after the
        # boundary, a reverse cursor skips offset rows back from the boundary.
        if is_reversed:  # e.g. "-id": later values are shown first
            strictlybefore = {f"{order_attr}__gt": current_position}
            beforeorat = {f"{order_attr}__gte": current_position}
        else:
            strictlybefore = {f"{order_attr}__lt": current_position}
            beforeorat = {f"{order_attr}__lte": current_position}

        # the extra count below is only needed once a cursor carries a position; the common case
        # (the first page, which is what the queue page polls) needs no second count at all
        if reverse:
            # rows before the boundary, minus those skipped by the offset and the page itself
            totalbefore = (
                self._filter_by_position(queryset_full, strictlybefore).count()
                if current_position is not None
                else (self.querysetcount or 0)  # a positionless reverse cursor pages from the end
            )
            prev_records = max(0, totalbefore - offset - len(self.page))
        else:
            prev_records = offset
            if current_position is not None:
                prev_records += self._filter_by_position(queryset_full, beforeorat).count()

        self.pagefirsttaskposition = prev_records
        # any cursor (including the offset-only kind that paging through tied values produces)
        # near the top gets the cursor-less link: a reverse cursor rebuilt by DRF would filter
        # out rows tied with the boundary and could return an empty page
        if self.cursor is not None and prev_records <= self.page_size:
            self.previous_is_top = True

        # Determine the position of the final item following the page.
        if len(results) > len(self.page):
            has_following_position = True
            following_position = self._get_position_from_instance(results[-1], self.ordering)
        else:
            has_following_position = False
            following_position = None

        if reverse:
            # If we have a reverse queryset, then the query ordering was in reverse
            # so we need to reverse the items again before returning them to the user.
            self.page = list(reversed(self.page))

            # Determine next and previous positions for reverse cursors.
            self.has_next = (current_position is not None) or (offset > 0)
            self.has_previous = has_following_position

            if self.has_next:
                self.next_position = current_position
            if self.has_previous:
                self.previous_position = following_position
        else:
            # Determine next and previous positions for forward cursors.
            self.has_next = has_following_position
            self.has_previous = (current_position is not None) or (offset > 0)

            if self.has_next:
                self.next_position = following_position
            if self.has_previous:
                self.previous_position = current_position

        # Display page controls in the browsable API if there is more
        # than one page.
        if (self.has_previous or self.has_next) and self.template is not None:
            self.display_page_controls = True

        return self.page

    def _filter_by_position(self, queryset: QuerySet[Task], kwargs: dict[str, t.Any]) -> QuerySet[Task]:
        """Filter on the cursor's position, or answer an invalid cursor with the 404 DRF gives one.

        The position is the client's string. decode_cursor checks the offset and the direction and
        not the position, and an id or timestamp column refuses a value it cannot convert with a
        ValueError or a ValidationError, which answered 500 and mailed the administrators.

        The model field converts the position here, before the filter. filter() is lazy, so a
        conversion error in the query occurs later, outside this function. An aware datetime goes to
        the filter in UTC. The query also converts it to UTC, and a date near year 1 or year 9999 can
        then go outside the range of a datetime with an OverflowError.
        """
        converted: dict[str, t.Any] = {}
        try:
            for lookup, value in kwargs.items():
                field = queryset.model._meta.get_field(lookup.split("__", 1)[0])  # noqa: SLF001
                # the ordering fields of the view are columns of the task table, not relations
                assert isinstance(field, Field)
                position = field.to_python(value)
                if isinstance(position, dt.datetime) and timezone.is_aware(position):
                    position = position.astimezone(dt.UTC)
                converted[lookup] = position
        except (ValueError, ValidationError, OverflowError) as ex:
            raise NotFound(self.invalid_cursor_message) from ex

        return queryset.filter(**converted)

    @override
    def get_paginated_response_schema(self, schema: dict[str, t.Any]) -> dict[str, t.Any]:
        """Describe the two fields get_paginated_response adds, so the published schema has them."""
        base = super().get_paginated_response_schema(schema)
        base["properties"] = {
            "next": base["properties"]["next"],
            "previous": base["properties"]["previous"],
            "pagefirsttaskposition": {
                "type": "integer",
                "description": "How many tasks are listed before the first task of this page.",
                "example": 0,
            },
            "taskcount": {
                "type": "integer",
                "description": "How many tasks the whole list holds.",
                "example": 123,
            },
            "results": base["properties"]["results"],
        }
        return base

    @override
    def get_previous_link(self) -> str | None:
        # has_previous must be checked too, otherwise the first page can advertise a link to itself
        if self.previous_is_top and self.has_previous:
            assert self.base_url is not None
            return remove_query_param(self.base_url, "cursor")
        return super().get_previous_link()

    @override
    def get_paginated_response(self, data: t.Any, headers: dict[str, str] | None = None) -> Response:
        return Response(
            {
                "next": self.get_next_link(),
                "previous": self.get_previous_link(),
                "pagefirsttaskposition": self.pagefirsttaskposition,
                "taskcount": self.querysetcount,
                "results": data,
            },
            headers=headers,
        )
