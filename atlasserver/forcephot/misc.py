import contextlib
import logging
import multiprocessing
import os
import re
import threading
import traceback
import typing as t
from pathlib import Path

import fundamentals.logs
import julian
import pycountry
from astrocalc.coords.unit_conversion import unit_conversion

if t.TYPE_CHECKING:
    import datetime as dt
    from multiprocessing.process import BaseProcess

logger = logging.getLogger(__name__)

# How long a PDF render may run before it is killed. Generous: a large result file legitimately
# takes a while, and the point is to bound a hang, not to police slow plots.
#
# mod_wsgi stops a worker whose request takes 60 s, and the code after the render then never runs.
# Keep the sum of this limit and TERMINATE_GRACE_SECONDS below 60 s, with a margin of some seconds.
PDF_PLOT_TIMEOUT_SECONDS: t.Final = 50.0

# grace between SIGTERM and SIGKILL for that process
TERMINATE_GRACE_SECONDS: t.Final = 5.0

# Spawn, not the platform default, because the live caller is a mod_wsgi worker thread: fork()
# there copies locks held by threads that do not exist in the child, which then deadlocks on the
# import machinery. Costs nothing, since matplotlib is deferred into the worker and so was never
# in the parent to inherit.
PLOT_PROCESS_CONTEXT: t.Final = multiprocessing.get_context("spawn")


# astrocalc takes each character that is not a digit as a separator, also a decimal point and a sign.
# Thus it reads "12:30.5" as 12 h 30 min 5 s, and "5 -23 30" as +5 deg 23 min 30 s. The second text comes
# from the line "187,5 -23 30", which has a decimal comma. This pattern permits only two forms:
#
# - Three numbers, and only the last one with a decimal point. A separator has no sign, or it is one
#   hyphen, as in "12-34-56".
# - Three numbers with dots between them, as in "05.12.34.5". The minutes and the seconds have two
#   digits, because "12.34.5" can also be 12 h 34.5 min.
# \u2010 to \u2015 are the dashes of Unicode, and \u2212 is its minus sign.
_SEPARATOR = r"[^\d.+\-\u2010-\u2015\u2212]+"
SEXAGESIMAL_PATTERN: t.Final = re.compile(
    rf"\s*[+-]?(?:(?:\d+{_SEPARATOR}\d+{_SEPARATOR}|\d+-\d+-)\d+(?:\.\d*)?[^\d.]*"
    r"|\d{1,2}\.[0-5]\d\.[0-5]\d(?:\.\d*)?\s*)"
)


def read_coordinate(value: t.Any, name: str, fromsexagesimal: t.Callable[[str], float]) -> float:
    """Return a right ascension or a declination in degrees. Raise ValueError for a value with no such form.

    The message does not contain the value, because a response cannot encode each string of a JSON
    body. The caller checks the range of the result.
    """
    try:
        # astrocalc also reads a decimal value, but it refuses a declination of exactly 90 or -90
        return float(value)
    except TypeError, ValueError, OverflowError:
        pass

    if isinstance(value, str) and SEXAGESIMAL_PATTERN.fullmatch(value):
        # astrocalc raises OSError for input that it cannot parse
        with contextlib.suppress(OSError, IndexError):
            return fromsexagesimal(value)

    form = "hh:mm:ss.s" if name == "RA" else "dd:mm:ss.s"
    msg = f"Could not read the {name}. Write it in decimal degrees or as {form}."
    raise ValueError(msg)


def splitradeclist(data, context=None):
    """Return one row of task data per target in a submission's radeclist.

    `context` is the serializer context of the submitting view. The per-row validation below reads
    the request from it: the stack-request rule answers for the caller, and without the request it
    answers for nobody, so every stack request from the queue page was refused.
    """
    from rest_framework import serializers

    from atlasserver.forcephot.serializers import ForcePhotTaskSerializer

    if "radeclist" not in data:
        return [data]

    if context is None:
        context: dict[str, t.Any] = {}

    if not isinstance(data["radeclist"], str):
        raise serializers.ValidationError(
            {"radeclist": "radeclist must be a string of newline-separated coordinates or MPC names"}
        )

    # multi-add functionality with a list of RA,DEC coords
    datalist = []

    converter = unit_conversion(log=fundamentals.logs.emptyLogger())

    # if an RA and Dec were specified directly in their fields, add them to the list.
    # RA 0 and Dec 0 are valid, so test for "not given" rather than falsiness
    if data.get("ra") not in (None, "") and data.get("dec") not in (None, ""):
        newrow = data.copy()
        for field, name, fromsexagesimal in (
            ("ra", "RA", converter.ra_sexegesimal_to_decimal),
            ("dec", "Dec", converter.dec_sexegesimal_to_decimal),
        ):
            try:
                newrow[field] = read_coordinate(newrow[field], name, fromsexagesimal)
            except ValueError as err:
                raise serializers.ValidationError({field: str(err)}) from err
        ForcePhotTaskSerializer.validate_ra(newrow["ra"])
        ForcePhotTaskSerializer.validate_dec(newrow["dec"])
        del newrow["radeclist"]
        datalist.append(newrow)

    # browsers submit textarea contents with CRLF line endings, so strip the trailing \r from each
    # line. Blank lines are skipped below, so don't let them count towards the limit.
    lines = [line.strip() for line in data["radeclist"].splitlines()]

    linecount = sum(1 for line in lines if line)
    if linecount > 100:
        raise serializers.ValidationError({"radeclist": f"Number of lines ({linecount}) is above the limit of 100"})

    for index, line in enumerate(lines, 1):
        if line[:4] in ["mpc_", "MPC_", "mpc ", "MPC "]:
            if not (mpc_name := line[4:].strip()):
                raise serializers.ValidationError({"radeclist": f"Error on line {index}: MPC name is blank"})
            newrow = data.copy()
            newrow["mpc_name"] = mpc_name
            newrow["ra"] = None
            newrow["dec"] = None
            ForcePhotTaskSerializer.validate_mpc_name(mpc_name, prefix=f"Error on line {index}: ", field="radeclist")
            datalist.append(newrow)

            serializer = ForcePhotTaskSerializer(data=newrow, many=False, context=context)
            serializer.is_valid(raise_exception=True)
            continue

        if "," in line:
            row = line.split(",")
        elif len(line.split()) == 6:  # handle '00 52 20.21 +56 34 03.9' style of RA Dec
            rowspacesplit = line.split()
            row = [" ".join(rowspacesplit[:3]), " ".join(rowspacesplit[3:6])]
        else:
            row = line.split()

        if row:
            if len(row) < 2:
                raise serializers.ValidationError(
                    {
                        "radeclist": (
                            f"Error on line {index}: Could not find two columns. Separate RA and Dec by a comma or a"
                            " space. For MPC object names, start the line with 'mpc ', e.g., 'mpc Makemake'"
                        )
                    }
                )
            # a line of three or more columns is not a target. The first two were taken before,
            # and astrocalc reads '00 52' as decimal degrees, so '00 52 20.21 +56 34' (the arc
            # seconds of the Dec left out) queued a task at RA 0 Dec 52 with no error.
            if len(row) > 2:
                raise serializers.ValidationError(
                    {
                        "radeclist": (
                            f"Error on line {index}: Found {len(row)} columns, but a line holds one RA and one Dec."
                            " Separate them by a comma, or give a sexagesimal pair as 'hh mm ss.s +dd mm ss.s'."
                        )
                    }
                )
            try:
                newrow = data.copy()
                newrow["ra"] = read_coordinate(row[0], "RA", converter.ra_sexegesimal_to_decimal)
                newrow["dec"] = read_coordinate(row[1], "Dec", converter.dec_sexegesimal_to_decimal)
                newrow["radeclist"] = [""]
                ForcePhotTaskSerializer.validate_ra(newrow["ra"], prefix=f"Error on line {index}: ", field="radeclist")
                ForcePhotTaskSerializer.validate_dec(
                    newrow["dec"], prefix=f"Error on line {index}: ", field="radeclist"
                )
                serializer = ForcePhotTaskSerializer(data=newrow, many=False, context=context)
                serializer.is_valid(raise_exception=True)
                datalist.append(newrow)

            except ValueError as err:
                raise serializers.ValidationError({"radeclist": f"Error on line {index}: {err}"}) from err

    if not datalist:
        # otherwise an all-blank radeclist is serialised as an empty list, and the request
        # succeeds with HTTP 201 without having created anything
        raise serializers.ValidationError({"radeclist": "No coordinates or MPC object names were given."})

    return datalist


def resultplotdatajs_cachekey(taskid: int) -> str:
    """Return the cache key holding the generated plot data for a task.

    The suffix is a version marker. Entries written by an earlier release hold a different
    payload, and the cache timeout is long enough (30 days) that they would otherwise be served
    for weeks after a deployment; bumping the suffix makes them be ignored immediately.
    """
    return f"task{taskid}_resultplotdatajs_v4"


def pdfplot_failed_cachekey(taskid: int) -> str:
    """Return the cache key that records a PDF render of the task that made no file."""
    return f"task{taskid}_pdfplot_failed_v1"


def datetime_to_mjd(dtime: dt.datetime) -> float:
    return julian.to_jd(dtime) - 2400000.5


def exit_with_parent(outputpath: Path) -> None:
    """End this child process, and remove its output file, when the process that started it ends.

    The web worker holds the render lock and applies the time limit. The kernel releases the lock
    when the worker dies. Without this thread, the render then continues with no lock and no limit.
    """
    parent = multiprocessing.parent_process()
    if parent is None:
        return

    def watch() -> None:
        parent.join()
        try:
            outputpath.unlink(missing_ok=True)
        finally:
            # not sys.exit, which ends only this thread
            os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def make_pdf_plot_worker(localresultfile: Path, taskid: int, outputpath: Path) -> None:
    """Render the PDF plot of a task's result file at outputpath, in the child process of make_pdf_plot.

    The caller checks for the file, so a failed render only leaves no file there.
    """
    # before the import below, which can take some seconds
    exit_with_parent(outputpath)

    # deferred: plot_atlas_fp imports matplotlib, and matplotlib imports numpy. This function only
    # runs in the process that make_pdf_plot starts. A module-scope import would put both of them
    # in each web worker, because views imports misc for splitradeclist and the country helpers.
    from atlasserver import plot_atlas_fp

    # plot_atlas_fp is vendored third-party code run against a user-supplied file: anything it
    # raises has to become a failed render, not a failed request. The caller then finds no file.
    # The plotter can raise after it wrote a part of the file, so the part goes too.
    try:
        plot_atlas_fp.plotter(
            log=fundamentals.logs.emptyLogger(),
            resultFilePaths=[Path(localresultfile)],
            outputPlotPaths=[outputpath],
            objectName=f"Task {taskid}",
            plotType="pdf",
        ).plot()
    except OSError, MemoryError:
        # For example a full disk or a lack of memory. The data file is not the cause, so the child
        # exits with an error code. The caller then does not record the file as one that gives no plot.
        outputpath.unlink(missing_ok=True)
        raise
    except Exception:  # noqa: BLE001
        # stderr of the child is the error log of the web server, and the caller sees only the exit code
        traceback.print_exc()
        outputpath.unlink(missing_ok=True)


def run_process_with_timeout(proc: BaseProcess, timeout: float) -> bool:
    """Start `proc` and wait for it, killing it if it overruns. Return True if it exited with code 0.

    For each other result, log the cause with the name of the process, and return False. The log
    level is an error, because the log file of the production server records no warning.
    """
    try:
        proc.start()
    except OSError:
        # for example, the server has no memory or no process for the child
        logger.exception("%s did not start", proc.name)
        return False

    proc.join(timeout)

    timed_out = proc.is_alive()
    if timed_out:
        # SIGTERM first so the child can unwind; SIGKILL only for one that ignores it, which would
        # otherwise leave this thread waiting on the join below exactly as an unbounded wait did
        proc.terminate()
        proc.join(TERMINATE_GRACE_SECONDS)
        if proc.is_alive():
            proc.kill()
            proc.join()

    # before close(), which makes the handle unusable
    exitcode = proc.exitcode
    proc.close()
    if timed_out:
        logger.error("%s exceeded its time limit and was killed", proc.name)
        return False

    if exitcode != 0:
        logger.error("%s died before it completed", proc.name)
        return False

    return True


def make_pdf_plot(taskid: int, *, timeout: float = PDF_PLOT_TIMEOUT_SECONDS, **kwargs) -> bool:
    """Render a task's PDF plot in a child process. Give the result of run_process_with_timeout.

    matplotlib has to run in its own process or it crashes the caller, and that process is also the
    only place a time limit can be imposed: plot_atlas_fp is third-party code run against a
    user-supplied result file, and an unbounded join() here holds a mod_wsgi worker thread for as
    long as it takes, so enough slow plots exhaust the pool.
    """
    # every argument is pickled to reach the spawned child
    proc = PLOT_PROCESS_CONTEXT.Process(
        target=make_pdf_plot_worker,
        name=f"PDF plot generation for task {taskid}",
        kwargs={"taskid": taskid, **kwargs},
    )
    return run_process_with_timeout(proc, timeout)


# GeoIP codes that are not ISO country codes, so pycountry does not know them. They were the only
# entries the hand-maintained country table held that pycountry does not supply, and rows recorded
# with them are already in the database -- without these they would all read as "Unknown".
GEOIP_NON_ISO_COUNTRIES: t.Final = {
    "A2": "Satellite Provider",
    "O1": "Other Country",
    "AP": "Asia/Pacific Region",
    "EU": "Europe",
}


def country_code_to_name(country_code):
    if country_code == "XX" or not country_code:
        return "Unknown"

    if name := GEOIP_NON_ISO_COUNTRIES.get(country_code):
        return name

    if c := pycountry.countries.get(alpha_2=country_code):
        return c.name

    return "Unknown"


def country_region_to_name(country_code, region_code):
    region_name = "Unknown"

    if region_code:
        fullcode = f"{country_code}-{region_code}"
        # get() returns a list only on the country_code= lookup, where it substitutes [] for a
        # country it knows to have no subdivisions. This asks by code=, which yields one
        # subdivision or None -- and the walrus below would skip an empty list in any case.
        if subdiv := pycountry.subdivisions.get(code=fullcode):
            # pyrefly: ignore [missing-attribute]
            region_name = subdiv.name

    return f"{region_name}, {country_code_to_name(country_code)}"
