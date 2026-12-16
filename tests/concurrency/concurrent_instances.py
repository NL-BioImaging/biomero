# -*- coding: utf-8 -*-
# Copyright 2026 Torec Luik
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
"""Concurrent biomero instances writing workflows into one event store.

Each instance (an OS process with its own ``SlurmClient``, like a script, a
batch child or the detached worker) runs its own workflows, so the instances
share no aggregates. They share the event store: every saved event takes the
next position in one global order (the notification id), and every instance
projects the four views in-process and records the same tracking rows. This
runs N instances at once on PostgreSQL and checks the result:

- conflicts and retries (from the "Database conflict on attempt" warnings),
  and commands that gave up (raised out of the tracker);
- events stored per aggregate against the commands that returned: none
  missing, none doubled;
- notification ids: count, gaps;
- view rows after the views caught up, against a single-instance run;
- wall time.

It uses only ``SlurmClient`` and ``WorkflowTracker`` commands that every
release since 2.0 has, so the same script measures old and new releases:

    python tests/concurrency/concurrent_instances.py run \\
        --url postgresql+psycopg2://postgres@localhost:5432/postgres \\
        --processes 8 --workflows 5

It prints one JSON summary. See ``tests/concurrency/README.md``.
"""
import argparse
import collections
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
from typing import Any, Callable, Dict, List, Optional, Tuple
from uuid import uuid4

# The user's workflow task and the Slurm job states it reports, in order.
TASK_NAME = "cellpose"
JOB_STATES = ("PENDING", "RUNNING", "COMPLETED")
# The Slurm job id of the baseline workflow's tasks (instances use others).
BASELINE_JOB_ID = 90_000_001
# Seconds the instances get to start before they all begin at once.
START_DELAY_SECONDS = 20
# Seconds one instance may take before the run is reported as hung.
INSTANCE_TIMEOUT_SECONDS = 900
CONFLICT_WARNING = re.compile(r"Database conflict on attempt (\d+)/(\d+)")
# Logger names whose WARNINGs and ERRORs are counted.
COUNTED_LOGGERS = ("biomero", "eventsourcing")
# The leader whose notifications the views track.
LEADER_NAME = "WorkflowTracker"
VIEW_TABLES = {
    "workflow_progress": ("biomero_workflow_progress_view", "workflow_id",
                          ("status", "progress", "task")),
    "task_execution": ("biomero_task_execution", "task_id", ("status",)),
    "job_progress": ("biomero_job_progress_view", "slurm_job_id",
                     ("status", "progress")),
    "job_accounting": ("biomero_job_view", "slurm_job_id", ("user", "group")),
}


# ------------------------------- instances ------------------------------- #

class CallLog(logging.Handler):
    """Counts the WARNINGs and ERRORs of one instance, per tracker call."""

    def __init__(self) -> None:
        super().__init__(level=logging.WARNING)
        self.messages: collections.Counter = collections.Counter()
        self.conflicts_in_call = 0
        self.max_attempt = 0

    def emit(self, record: logging.LogRecord) -> None:
        message = record.getMessage()
        self.messages[f"{record.levelname} {normalize(message)}"] += 1
        conflict = CONFLICT_WARNING.search(message)
        if conflict:
            self.conflicts_in_call += 1
            # A warning for attempt n means attempt n + 1 followed.
            self.max_attempt = max(self.max_attempt, int(conflict.group(1)) + 1)


def normalize(message: str) -> str:
    """A log message without ids, numbers and tracebacks, for counting."""
    first_line = message.splitlines()[0] if message else ""
    without_ids = re.sub(r"[0-9a-f]{8}-[0-9a-f-]{27}|[0-9a-f]{32}", "<id>",
                         first_line)
    return re.sub(r"\d+(\.\d+)?", "<n>", without_ids)[:240]


def make_client(url: str) -> Any:
    """A biomero instance with all four views, and no Slurm connection."""
    os.environ["PERSISTENCE_MODULE"] = "eventsourcing_sqlalchemy"
    os.environ["SQLALCHEMY_URL"] = url
    from biomero import SlurmClient
    for name in ("validate", "init_workflows"):
        if hasattr(SlurmClient, name):
            setattr(SlurmClient, name, lambda *args, **kwargs: None)
    return SlurmClient(host="localhost", init_slurm=False,
                       track_workflows=True, enable_job_accounting=True,
                       enable_job_progress=True,
                       enable_workflow_analytics=True, sqlalchemy_url=url)


class Instance:
    """Runs workflows through one tracker and records what each call did."""

    def __init__(self, tracker: Any, call_log: CallLog) -> None:
        self.tracker = tracker
        self.call_log = call_log
        self.expected: List[Tuple[str, str]] = []
        self.raised: List[Dict[str, str]] = []
        self.job_ids: List[int] = []
        self.calls = 0
        self.max_conflicts_in_a_call = 0

    def call(self, name: str, command: Callable[[], Any],
             events: Callable[[Any], List[Tuple[Any, str]]]) -> Optional[Any]:
        """Run one tracker command; note its events, or that it gave up."""
        self.calls += 1
        self.call_log.conflicts_in_call = 0
        try:
            result = command()
        except Exception as error:  # a command that gave up is measured
            self.raised.append({"call": name, "error": normalize(
                f"{type(error).__name__}: {error}")})
            result = None
            stored_events = []
        else:
            stored_events = events(result)
        self.max_conflicts_in_a_call = max(self.max_conflicts_in_a_call,
                                           self.call_log.conflicts_in_call)
        self.expected.extend((str(aggregate_id), topic)
                             for aggregate_id, topic in stored_events)
        return result

    def run_workflow(self, name: str, tasks: int, progress_updates: int,
                     first_job_id: int) -> None:
        tracker = self.tracker
        workflow_id = self.call("initiate_workflow", lambda: tracker.initiate_workflow(
            name, "concurrency", 1, 1), lambda wf: [(wf, "WorkflowInitiated")])
        if workflow_id is None:
            return
        task_ids = []
        for _ in range(tasks):
            task_id = self.call(
                "add_task_to_workflow",
                lambda: tracker.add_task_to_workflow(workflow_id, TASK_NAME, "1.0", {}, {}),
                lambda task: [(task, "TaskCreated"), (workflow_id, "TaskAdded")])
            if task_id is not None:
                task_ids.append(task_id)
        self.call("start_workflow", lambda: tracker.start_workflow(workflow_id),
                  lambda _: [(workflow_id, "WorkflowStarted")])
        for job_id, task_id in enumerate(task_ids, start=first_job_id):
            self.run_task(task_id, job_id, progress_updates)
        self.call("complete_workflow", lambda: tracker.complete_workflow(workflow_id),
                  lambda _: [(workflow_id, "WorkflowCompleted")])

    def run_task(self, task_id: Any, job_id: int, progress_updates: int) -> None:
        tracker = self.tracker

        def once(topic: str) -> Callable[[Any], List[Tuple[Any, str]]]:
            return lambda _: [(task_id, topic)]

        self.call("start_task", lambda: tracker.start_task(task_id), once("TaskStarted"))
        if self.call("add_job_id", lambda: tracker.add_job_id(task_id, job_id) or True,
                     once("JobIdAdded")):
            self.job_ids.append(job_id)
        for state in JOB_STATES[:-1]:
            self.call("update_task_status", lambda: tracker.update_task_status(task_id, state),
                      once("StatusUpdated"))
        for update in range(1, progress_updates + 1):
            percent = f"{100 * update // (progress_updates + 1)}%"
            self.call("update_task_progress", lambda: tracker.update_task_progress(task_id, percent),
                      once("ProgressUpdated"))
        self.call("update_task_status", lambda: tracker.update_task_status(task_id, JOB_STATES[-1]),
                  once("StatusUpdated"))
        self.call("complete_task", lambda: tracker.complete_task(task_id, "done"),
                  once("TaskCompleted"))


def run_instance(arguments: argparse.Namespace) -> None:
    """One biomero instance: wait for the common start, run, write results."""
    call_log = CallLog()
    for logger_name in COUNTED_LOGGERS:
        logging.getLogger(logger_name).addHandler(call_log)
    client = make_client(arguments.url)
    instance = Instance(client.workflowTracker, call_log)
    time.sleep(max(0.0, arguments.start_at - time.time()))
    started = time.time()
    for workflow in range(arguments.workflows):
        first_job_id = (arguments.index * 1000 + workflow) * 100 + 1
        instance.run_workflow(f"instance-{arguments.index}-workflow-{workflow}",
                              arguments.tasks, arguments.progress, first_job_id)
    result = {
        "index": arguments.index,
        "seconds": time.time() - started,
        "calls": instance.calls,
        "expected": instance.expected,
        "job_ids": instance.job_ids,
        "raised": instance.raised,
        "max_attempt": call_log.max_attempt,
        "max_conflicts_in_a_call": instance.max_conflicts_in_a_call,
        "messages": dict(call_log.messages),
    }
    with open(arguments.out, "w", encoding="utf-8") as out:
        json.dump(result, out)


# --------------------------------- run ---------------------------------- #

def create_schema(base_url: str) -> Tuple[str, str]:
    """A new, empty schema; returns its name and a URL that uses it."""
    from sqlalchemy import create_engine, text
    from sqlalchemy.engine import make_url
    schema = "biomero_concurrency_" + uuid4().hex
    engine = create_engine(base_url)
    with engine.begin() as connection:
        connection.execute(text(f"CREATE SCHEMA {schema}"))
    engine.dispose()
    url = make_url(base_url).update_query_dict({"options": f"-csearch_path={schema}"})
    return schema, url.render_as_string(hide_password=False)


def drop_schema(base_url: str, schema: str) -> None:
    from sqlalchemy import create_engine, text
    engine = create_engine(base_url)
    with engine.begin() as connection:
        connection.execute(text(f"DROP SCHEMA {schema} CASCADE"))
    engine.dispose()


def start_instances(arguments: argparse.Namespace, url: str,
                    workdir: str) -> List[Tuple[subprocess.Popen, str]]:
    start_at = time.time() + START_DELAY_SECONDS
    instances = []
    for index in range(arguments.processes):
        out = os.path.join(workdir, f"instance-{index}.json")
        command = [sys.executable, os.path.abspath(__file__), "instance",
                   "--url", url, "--index", str(index), "--start-at", str(start_at),
                   "--workflows", str(arguments.workflows), "--tasks", str(arguments.tasks),
                   "--progress", str(arguments.progress), "--out", out]
        log = open(os.path.join(workdir, f"instance-{index}.log"), "w", encoding="utf-8")
        instances.append((subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT), out))
    return instances


def wait_for(instances: List[Tuple[subprocess.Popen, str]]) -> List[Dict[str, Any]]:
    deadline = time.time() + INSTANCE_TIMEOUT_SECONDS
    results = []
    for process, out in instances:
        try:
            process.wait(timeout=max(1.0, deadline - time.time()))
        except subprocess.TimeoutExpired:
            process.kill()
            results.append({"hung": True})
            continue
        if os.path.exists(out):
            with open(out, encoding="utf-8") as result:
                results.append(json.load(result))
        else:
            results.append({"crashed": process.returncode})
    return results


def stored_events(engine: Any) -> List[Tuple[int, str, str]]:
    from sqlalchemy import text
    with engine.connect() as connection:
        return [(row.id, str(row.originator_id).replace("-", ""), row.topic.rsplit(".", 1)[-1])
                for row in connection.execute(text(
                    "SELECT id, originator_id, topic FROM workflowtracker_events ORDER BY id"))]


def tracking_positions(engine: Any) -> Dict[str, int]:
    """The last notification each view recorded as projected."""
    from sqlalchemy import text
    with engine.connect() as connection:
        tables = [row[0] for row in connection.execute(text(
            "SELECT table_name FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name LIKE '%tracking'"))]
        return {table: connection.execute(text(
            f"SELECT coalesce(max(notification_id), 0) FROM {table} "
            f"WHERE application_name = :leader"), {"leader": LEADER_NAME}).scalar()
            for table in tables}


def view_rows(engine: Any, ids: Dict[str, set]) -> Dict[str, Dict[str, Any]]:
    """Per view: rows for our ids, and how often each value combination occurs."""
    from sqlalchemy import text
    views = {}
    with engine.connect() as connection:
        for view, (table, key, columns) in VIEW_TABLES.items():
            selected = ", ".join(f'"{column}"' for column in columns)
            rows = connection.execute(text(f'SELECT "{key}", {selected} FROM {table}')).all()
            wanted = ids["workflows" if view == "workflow_progress" else
                         "tasks" if view == "task_execution" else "jobs"]
            ours = [row for row in rows if normalize_id(row[0]) in wanted]
            values = collections.Counter(json.dumps([str(value) for value in row[1:]]) for row in ours)
            views[view] = {"expected_rows": len(wanted), "rows": len(ours),
                           "values": dict(values)}
    return views


def normalize_id(value: Any) -> str:
    return str(value).replace("-", "")


def compare_events(results: List[Dict[str, Any]],
                   events: List[Tuple[int, str, str]]) -> Dict[str, Any]:
    expected = collections.Counter((aggregate.replace("-", ""), topic)
                                   for result in results for aggregate, topic in result.get("expected", []))
    stored = collections.Counter((aggregate, topic) for _, aggregate, topic in events)
    ours = {aggregate for aggregate, _ in expected}
    missing = sum(max(0, count - stored[key]) for key, count in expected.items())
    doubled = sum(max(0, count - expected[key]) for key, count in stored.items()
                  if key[0] in ours and key in expected)
    stored_for_raised_call = sum(count for key, count in stored.items()
                                 if key[0] in ours and key not in expected)
    unexpected = collections.Counter(topic for (aggregate, topic), count in stored.items()
                                     for _ in range(count - expected.get((aggregate, topic), 0)))
    ids = [notification_id for notification_id, _, _ in events]
    return {"workflows_completed": sum(1 for _, topic in expected.elements() if topic == "WorkflowCompleted"),
            "expected": sum(expected.values()), "stored": len(events),
            "unexpected_topics": dict(unexpected),
            "missing": missing, "doubled": doubled,
            "stored_although_raised": stored_for_raised_call,
            "notification_ids_unique": len(ids) == len(set(ids)),
            "notification_id_gaps": (max(ids) - min(ids) + 1 - len(ids)) if ids else 0}


def our_ids(results: List[Dict[str, Any]]) -> Dict[str, set]:
    workflows, tasks = set(), set()
    for result in results:
        for aggregate, topic in result.get("expected", []):
            if topic == "WorkflowInitiated":
                workflows.add(normalize_id(aggregate))
            elif topic == "TaskCreated":
                tasks.add(normalize_id(aggregate))
    jobs = {str(job_id) for result in results for job_id in result.get("job_ids", [])}
    return {"workflows": workflows, "tasks": tasks, "jobs": jobs}


def catch_up_views(client: Any) -> None:
    """Let the views project what no instance projected: one more save
    prompts every view to pull all new notifications."""
    client.workflowTracker.initiate_workflow("catch-up", "concurrency", 1, 1)


def summarize(arguments: argparse.Namespace, results: List[Dict[str, Any]],
              events_before: List[Tuple[int, str, str]], lag: Dict[str, int],
              views: Dict[str, Any], seconds: float) -> Dict[str, Any]:
    messages: collections.Counter = collections.Counter()
    for result in results:
        messages.update(result.get("messages", {}))
    conflicts = sum(count for message, count in messages.items()
                    if "Database conflict on attempt" in message)
    return {
        "version": biomero_version(),
        "processes": arguments.processes,
        "workflows_per_process": arguments.workflows,
        "calls": sum(result.get("calls", 0) for result in results),
        "hung_or_crashed": sum(1 for result in results if "hung" in result or "crashed" in result),
        "conflict_warnings": conflicts,
        "max_attempt": max([result.get("max_attempt", 0) for result in results] or [0]),
        "max_conflict_warnings_in_a_call": max(
            [result.get("max_conflicts_in_a_call", 0) for result in results] or [0]),
        "gave_up": sum(len(result.get("raised", [])) for result in results),
        "gave_up_errors": dict(collections.Counter(
            raised["error"][:200] for result in results for raised in result.get("raised", []))),
        "events": compare_events(results, events_before),
        "tracking_lag_before_catch_up": lag,
        "views": views,
        "seconds": round(seconds, 1),
        "top_messages": dict(messages.most_common(12)),
    }


def biomero_version() -> str:
    from importlib.metadata import version
    return version("biomero")


def run(arguments: argparse.Namespace) -> Dict[str, Any]:
    """Run the instances in a new schema, check the result, drop the schema."""
    from sqlalchemy import create_engine
    schema, url = create_schema(arguments.url)
    try:
        # Created before the instances start, so that table creation is not
        # part of the race being measured.
        setup_client = make_client(url)
        # One workflow on its own first: the views' tracking rows exist, as
        # in a running install, and its view rows are what a correct view
        # shows for every workflow.
        baseline = Instance(setup_client.workflowTracker, CallLog())
        baseline.run_workflow("baseline", arguments.tasks, arguments.progress, BASELINE_JOB_ID)
        with tempfile.TemporaryDirectory() as workdir:
            started = time.time()
            results = wait_for(start_instances(arguments, url, workdir))
            seconds = time.time() - started - START_DELAY_SECONDS
        observer = create_engine(url)
        baseline_ids = our_ids([{"expected": baseline.expected, "job_ids": baseline.job_ids}])
        baseline_last_id = max(notification_id for notification_id, aggregate, _ in stored_events(observer)
                               if aggregate in baseline_ids["workflows"] | baseline_ids["tasks"])
        events_before = [event for event in stored_events(observer) if event[0] > baseline_last_id]
        last_id = max([notification_id for notification_id, _, _ in events_before] or [0])
        lag = {table: last_id - position for table, position in tracking_positions(observer).items()}
        catch_up_views(setup_client)
        views = view_rows(observer, our_ids(results))
        expected_values = view_rows(observer, baseline_ids)
        for view, rows in views.items():
            rows["expected_values"] = list(expected_values[view]["values"])
            rows["correct"] = (rows["rows"] == rows["expected_rows"]
                               and list(rows["values"]) == rows["expected_values"])
        observer.dispose()
        summary = summarize(arguments, results, events_before, lag, views, seconds)
        close_client(setup_client)
        return summary
    finally:
        if not arguments.keep_schema:
            drop_schema(arguments.url, schema)


def close_client(client: Any) -> None:
    for name in ("workflowTracker", "jobAccounting", "jobProgress", "wfProgress", "workflowAnalytics"):
        application = getattr(client, name, None)
        if application is not None and hasattr(application, "close"):
            application.close()


def parse_arguments(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("run", "instance"):
        command = commands.add_parser(name)
        command.add_argument("--url", required=True, help="SQLAlchemy URL of a PostgreSQL database")
        command.add_argument("--workflows", type=int, default=5, help="workflows per instance")
        command.add_argument("--tasks", type=int, default=2, help="tasks per workflow")
        command.add_argument("--progress", type=int, default=3, help="progress updates per task")
    run_command = commands.choices["run"]
    run_command.add_argument("--processes", type=int, default=8, help="concurrent instances")
    run_command.add_argument("--keep-schema", action="store_true", help="keep the schema for inspection")
    instance_command = commands.choices["instance"]
    instance_command.add_argument("--index", type=int, required=True)
    instance_command.add_argument("--start-at", type=float, required=True)
    instance_command.add_argument("--out", required=True)
    return parser.parse_args(argv)


def main(argv: Optional[List[str]] = None) -> None:
    arguments = parse_arguments(argv)
    if arguments.command == "instance":
        run_instance(arguments)
    else:
        print(json.dumps(run(arguments), indent=2))


if __name__ == "__main__":
    main()
