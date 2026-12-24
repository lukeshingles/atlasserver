#!/usr/bin/env python3
"""Command line tool to start/stop/restart the task runner in a tmux session."""

import contextlib
import signal
import subprocess
import sys
import time
from pathlib import Path

import psutil

from atlasserver.taskrunner.status import LOG_DIR

ATLASSERVERPATH = Path(__file__).resolve().parent.parent


def run_command(commands: list[str], print_output: bool = True) -> int:
    """Run a command and print the output as it runs."""
    proc = subprocess.Popen(
        commands,
        shell=False,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,  # merged, so a full stderr pipe can't deadlock the stdout read
        encoding="utf-8",
        bufsize=1,
        universal_newlines=True,
    )

    exit_now = False
    if print_output:
        try:
            if proc.stdout is not None:
                for line in iter(proc.stdout.readline, ""):
                    print(line, end="")
        except KeyboardInterrupt:
            exit_now = True

    stdout, _stderr = proc.communicate()
    if print_output and stdout:
        print(stdout, end="")

    if exit_now:
        sys.exit(130)
    assert proc.returncode is not None
    return proc.returncode


def print_tips() -> None:
    """Print tips for using the task runner."""
    print()
    print("to attach to the session (be careful not to stop the task runner!):")
    print("  tmux attach -t atlastaskrunner")
    print("check the log with:")
    print("  atlastaskrunner log [tail command-line arguments]")


def taskrunner_session_exists() -> bool:
    """Check if the tmux session exists."""
    returncode = run_command(["tmux", "has", "-t", "atlastaskrunner"], print_output=False)

    return returncode == 0


TASKRUNNER_PIDFILE = Path("/tmp/atlasforced/taskrunner.pid")

# The script that writes TASKRUNNER_PIDFILE. The pid in the file is the pid of the bash process
# that runs this script, and the path of the script is in the command line of that process.
SUPERVISOR_SCRIPT = "supervise_atlastaskrunner.sh"


# The Python script that the supervisor starts. Its slot processes are its child processes.
RUNNER_SCRIPT = "main.py"

# How long stop() waits for the task runner. A slot first stops its remote command on sc01. This can
# take more than one minute if sc01 replies slowly. See REMOTE_STOP_TIMEOUT_SECONDS and
# SSH_MASTER_CONNECT_SECONDS in taskrunner/main.py.
STOP_WAIT_SECONDS: float = 180.0

# How long stop() waits for the processes after it closed the tmux session.
CLOSE_WAIT_SECONDS: float = 10.0

STOP_POLL_SECONDS: float = 0.5


def is_supervisor_process(pid: int) -> bool:
    """Return True if the process with this pid runs SUPERVISOR_SCRIPT.

    A pid file outlives an unclean exit, and a different process can have the pid later. A process
    that does not exist, or whose command line this user cannot read, is not the supervisor: the
    supervisor runs as this user.
    """
    try:
        cmdline = psutil.Process(pid).cmdline()
    except psutil.Error:
        return False
    return any(Path(arg).name == SUPERVISOR_SCRIPT for arg in cmdline)


def read_pidfile(pidfile: Path) -> int | None:
    """Return the pid the file holds, or None for a file that does not hold one.

    A file truncated by an unclean exit says nothing about what is running, and an exception here
    made `start` and `restart` fail until the file was removed by hand.
    """
    try:
        return int(pidfile.read_text(encoding="utf-8").strip())
    except ValueError:
        print(f"Ignoring unreadable pid file {pidfile}")
        return None


def session_pids() -> list[int]:
    """Return the ids of the processes in the tmux session, each parent before its child processes."""
    result = subprocess.run(
        ["tmux", "list-panes", "-s", "-t", "atlastaskrunner", "-F", "#{pane_pid}"],
        capture_output=True,
        encoding="utf-8",
        check=False,
    )
    pids: list[int] = []
    for panepid in result.stdout.split():
        with contextlib.suppress(psutil.Error, ValueError):
            pane = psutil.Process(int(panepid))
            pids += [pane.pid, *(child.pid for child in pane.children(recursive=True))]
    return pids


def running_supervisor() -> psutil.Process | None:
    """Return the process of the supervisor, or None if it does not run.

    The pid file has the id of the process. The system can remove the old files in /tmp. Without the
    pid file, the supervisor is a process of the tmux session.
    """
    pid = read_pidfile(TASKRUNNER_PIDFILE) if TASKRUNNER_PIDFILE.is_file() else None
    candidates: list[int] = [] if pid is None else [pid]
    if not any(map(is_supervisor_process, candidates)) and taskrunner_session_exists():
        candidates = session_pids()
    for candidate in candidates:
        if is_supervisor_process(candidate):
            with contextlib.suppress(psutil.Error):
                return psutil.Process(candidate)
    return None


def runner_processes(supervisor: psutil.Process) -> list[psutil.Process]:
    """Return the task runner that this supervisor started, and then its slot processes."""
    found: list[psutil.Process] = []
    with contextlib.suppress(psutil.Error):
        for child in supervisor.children():
            # a process that ends during this loop has no command line and no children
            with contextlib.suppress(psutil.Error):
                if any(Path(arg).name == RUNNER_SCRIPT for arg in child.cmdline()):
                    found.append(child)
                    found += child.children()
    return found


def wait_for_end(processes: list[psutil.Process], seconds: float) -> bool:
    """Wait for the end of the processes. Return whether all of them ended in this time."""
    _gone, alive = psutil.wait_procs(processes, timeout=seconds)
    return not alive


def interrupt_runner(supervisor: psutil.Process) -> bool:
    """Send the stop signals to the task runner, and wait. Return whether the supervisor ended.

    The signals go to the processes and not through the keys of tmux. In the copy mode of tmux,
    the key C-c ends the copy mode, and no process gets a signal.

    The supervisor gets SIGTERM first. bash runs the trap of the supervisor after the current
    main.py ends, and thus no new main.py starts. Without this signal, the supervisor starts
    main.py again after each exit code that is not zero. That is the exit code of a main.py that
    crashes, and also of a main.py that gets SIGINT before it has its signal handler.
    """
    with contextlib.suppress(psutil.Error):
        supervisor.terminate()

    signalled: set[psutil.Process] = set()
    deadline = time.monotonic() + STOP_WAIT_SECONDS
    while time.monotonic() < deadline:
        # Read the list again on each pass. A slot can start just before the task runner gets its
        # signal.
        for process in runner_processes(supervisor):
            if process not in signalled:
                signalled.add(process)
                with contextlib.suppress(psutil.Error):
                    process.send_signal(signal.SIGINT)
        if wait_for_end([supervisor], STOP_POLL_SECONDS):
            return True
    return False


def start() -> None:
    """Start the task runner in a tmux session."""
    if taskrunner_session_exists():
        print("atlastaskrunner tmux session already exists")
    else:
        if (supervisor := running_supervisor()) is not None:
            # The new supervisor finds the pid file of this one and ends at once.
            print(f"ERROR: the old task runner still stops (supervisor process {supervisor.pid}).")
            print("Wait for its end, and then run this command again.")
            sys.exit(1)

        print("Starting atlastaskrunner tmux session")
        if TASKRUNNER_PIDFILE.is_file():
            pid = read_pidfile(TASKRUNNER_PIDFILE)
            if pid is None or not is_supervisor_process(pid):
                # the supervisor ended, or the file is not a pid: either way it must not stop a start
                TASKRUNNER_PIDFILE.unlink(missing_ok=True)

        supervisorpath = ATLASSERVERPATH / "atlasserver" / "taskrunner" / SUPERVISOR_SCRIPT
        run_command(
            [
                "tmux",
                "new-session",
                "-d",
                "-s",
                "atlastaskrunner",
                f"'{supervisorpath}'",
            ]
        )

    print_tips()


def stop() -> bool:
    """Stop the task runner. Return whether it ended, so that a new task runner can start."""
    supervisor = running_supervisor()
    if supervisor is None and not taskrunner_session_exists():
        print("task runner tmux session does not exist")

    processes: list[psutil.Process] = []
    if supervisor is not None:
        print(f"Stopping the task runner. This can take up to {STOP_WAIT_SECONDS:.0f} seconds.")
        if not interrupt_runner(supervisor):
            print("The task runner did not stop in this time")
        # The slots are not in this list. A slot that waits for sc01 finds the end of the task
        # runner itself, and a new task runner can work at the same time.
        processes = [supervisor, *runner_processes(supervisor)[:1]]

    # the session ends with the supervisor, so it can be gone now
    if taskrunner_session_exists():
        print("Stopping atlastaskrunner tmux session")
        run_command(["tmux", "kill-session", "-t", "atlastaskrunner"])

    if not wait_for_end(processes, CLOSE_WAIT_SECONDS):
        pids = ", ".join(str(process.pid) for process in processes if process.is_running())
        print(f"ERROR: the task runner still runs (process ids: {pids})")
        return False

    # Only a file of a supervisor that ended. The file of a supervisor that runs prevents a second one.
    if running_supervisor() is None:
        TASKRUNNER_PIDFILE.unlink(missing_ok=True)
    return True


def main() -> None:
    """Handle commands for starting/stopping the task runner or viewing the log."""
    if len(sys.argv) == 2 and sys.argv[1] == "start":
        start()

    elif len(sys.argv) == 2 and sys.argv[1] == "restart":
        if not stop():
            print("The new task runner did not start, because two task runners must not use one queue")
            sys.exit(1)
        start()

    elif len(sys.argv) == 2 and sys.argv[1] == "stop":
        if not stop():
            sys.exit(1)

    elif len(sys.argv) >= 2 and sys.argv[1] == "log":
        run_command(
            [
                "tail",
                "-f",
                "-n30",
                *sys.argv[2:],  # pass any additional arguments to tail
                # the directory the runner writes to, from the module both processes read it from
                str(LOG_DIR / "fprunnerlog_latest.txt"),
            ]
        )

    else:
        print("Usage: atlastaskrunner [start|restart|stop|log] [-f]")
        print_tips()
        sys.exit(3)


if __name__ == "__main__":
    main()
