#!/usr/bin/env python3
import os
import sys
import time
from pathlib import Path

import pandas as pd
import requests

# every request here carries one: a hung connection would otherwise block the script for ever,
# and this file is what users copy as a starting point
TIMEOUT_SECONDS = 60

# the poll stops at this number of throttled or failed requests in a row
MAX_POLL_FAILURES = 20

BASEURL = "https://fallingstar-data.com/forcedphot"

if os.environ.get("ATLASFORCED_SECRET_KEY"):
    token = os.environ.get("ATLASFORCED_SECRET_KEY")
    print("Using stored token")
else:
    data = {"username": "USERNAME", "password": "PASSWORD"}

    resp = requests.post(url=f"{BASEURL}/api-token-auth/", data=data, timeout=TIMEOUT_SECONDS)

    if resp.status_code == 200:
        token = resp.json()["token"]
        print(f"Your token is {token}")
        print("Store this by running/adding to your .zshrc file:")
        print(f'export ATLASFORCED_SECRET_KEY="{token}"')
    else:
        print(f"ERROR {resp.status_code}")
        print(resp.text)
        sys.exit(1)


headers = {"Authorization": f"Token {token}", "Accept": "application/json"}

task_url = None
while not task_url:
    with requests.Session() as s:
        # HTTP basic auth works too, by setting s.auth to a (username, password) pair
        resp = s.post(
            f"{BASEURL}/queue/",
            headers=headers,
            data={"ra": 110, "dec": 11, "mjd_min": 59248.0},
            timeout=TIMEOUT_SECONDS,
        )

        if resp.status_code == 201:  # successfully queued
            task_url = resp.json()["url"]
            print(f"The task URL is {task_url}")
        elif resp.status_code == 429:  # throttled
            message = resp.json()["detail"]
            print(f"{resp.status_code} {message}")
            # the server says how long to wait in the Retry-After header
            waittime = int(resp.headers.get("Retry-After", 10))
            print(f"Waiting {waittime} seconds")
            time.sleep(waittime)
        else:
            print(f"ERROR {resp.status_code}")
            print(resp.text)
            sys.exit(1)


result_url = None
taskstarted_printed = False
pollfailures = 0
while not result_url:
    with requests.Session() as s:
        resp = s.get(task_url, headers=headers, timeout=TIMEOUT_SECONDS)

        if resp.status_code == 200:  # HTTP OK
            pollfailures = 0
            if resp.json()["finishtimestamp"]:
                if resp.json()["error_msg"]:
                    # the task finished without producing a result file, so there is nothing to wait for
                    print(f"Task failed with error: {resp.json()['error_msg']}")
                    sys.exit(1)
                result_url = resp.json()["result_url"]
                print(f"Task is complete with results available at {result_url}")
            elif resp.json()["starttimestamp"]:
                if not taskstarted_printed:
                    print(f"Task is running (started at {resp.json()['starttimestamp']})")
                    taskstarted_printed = True
                time.sleep(2)
            else:
                print(f"Waiting for job to start (queued at {resp.json()['timestamp']})")
                time.sleep(4)
        elif resp.status_code == 429 or resp.status_code >= 500:  # throttled, or a server error
            # the body of a server error can be an HTML page, so the script does not read it as JSON
            pollfailures += 1
            if pollfailures >= MAX_POLL_FAILURES:
                print(f"ERROR {resp.status_code} for {pollfailures} requests in a row")
                print(resp.text)
                sys.exit(1)
            retryafter = resp.headers.get("Retry-After", "")
            waittime = int(retryafter) if retryafter.isdigit() else 10
            print(f"HTTP {resp.status_code}: trying again in {waittime} seconds")
            time.sleep(waittime)
        else:
            print(f"ERROR {resp.status_code}")
            print(resp.text)
            sys.exit(1)

with requests.Session() as s:
    result = s.get(result_url, headers=headers, timeout=TIMEOUT_SECONDS)
    # checked before the file is written, and before the task is deleted below: a transient error
    # still has a body, which would otherwise be saved as the result and the only server-side copy
    # then thrown away
    result.raise_for_status()
    textdata = result.text

    filename = f"result_{resp.json()['id']}.txt"
    # save the data file to disk with a file containing the task id
    Path(filename).write_text(textdata, encoding="utf-8")

    # delete the task from the server, now that its results are safely on disk. No .json() on the
    # reply: a successful delete is 204 with an empty body, which is not JSON.
    deleted = s.delete(task_url, headers=headers, timeout=TIMEOUT_SECONDS)
    if deleted.status_code != 204:
        print(f"WARNING: could not delete {task_url}: HTTP {deleted.status_code}")

    dfresult = pd.read_csv(filename, sep=r"\s+").rename({"###MJD": "MJD"}, axis="columns")
    print(dfresult)
