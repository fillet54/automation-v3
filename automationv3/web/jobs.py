"""Queue pages and the job API workers call over HTTP

The API is a thin HTTP adapter over services.jobs; workers can equally
use those functions in-process (services.worker.local).
"""

import base64
from dataclasses import asdict
from datetime import datetime

from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    jsonify,
    make_response,
    redirect,
    render_template,
    request,
    url_for,
)

from ..framework.planning import build_plan
from ..services import jobs as models
from ..services import scratch as scratch_service
from ..services import uploads
from ..services.reports import runs as report_runs
from ..services.reports import export, store
from ..services.requirements import links
from ..services.requirements import models as requirement_models
from ..services.reports import access
from .auth import WORKER_API, can_change, mine_only, owner_email
from .client_mode import central_client
from .context import (  # noqa: F401
    checked_in_root,
    live_environments,
    reports_root,
    uploads_root,
    workspace_root,
    workspaces,
)
from .db import get_db

jobqueue = Blueprint("jobqueue", __name__)


def files_choice(args):
    """Which of the workspace's files a queue request runs: IN_WORK (as
    they are on disk, the default) or CHECKED_IN (as committed)"""
    files = args.get("files")
    return scratch_service.CHECKED_IN if files == scratch_service.CHECKED_IN \
        else scratch_service.IN_WORK


def in_work(plan, upload=None):
    """script -> the files of its closure with edits that aren't checked
    in, for the plan's scripts that have any (they run with those edits
    unless the request asks for the files as committed). For a staged
    upload, those its client said were edited."""
    if upload is not None:
        edited = set(upload["edited"])
    else:
        edited = workspaces().edited(plan.workspace) if plan.workspace else set()
    out = {}
    for s in plan.scripts:
        files = [s.script, *(s.closure.load_order[:-1] if s.closure else [])]
        found = [f for f in files if f in edited]
        if found:
            out[s.script] = found
    return out


def my_jobs(jobs, email):
    """The jobs `email` queued, or that are in reports they own or
    collaborate on"""
    reports = {}

    def mine(job):
        if job.owner == email:
            return True
        if job.scratch:
            return False
        if job.report_id not in reports:
            report = store.load_report(reports_root(), job.report_id) or {}
            reports[job.report_id] = access.is_member(report, email)
        return reports[job.report_id]
    return [job for job in jobs if mine(job)]


@jobqueue.route("/", methods=["GET"])
def list():
    """Every queued and running job, in the order workers are offered them:
    on a central server by default only the user's own"""
    conn = get_db()
    models.reap_lost_jobs(conn, reports_root())
    jobs = models.find_jobs(conn)
    email = mine_only()
    if email is not None:
        jobs = my_jobs(jobs, email)
    return render_template("queue.html", jobs=jobs)


# Pages


def target_report(args):
    """The report a queue dialog adds to (its `report` argument), or None
    for a new one. Only those who may change it may add to it."""
    report_id = args.get("report")
    if not report_id:
        return None
    report = store.load_report(reports_root(), report_id) or abort(404)
    if not can_change(report):
        abort(403, "Only the report's owner, its collaborators and admins can add to it")
    return report


def staged_upload(args):
    """The client's staged upload a queue dialog plans from (its `upload`
    argument, see services/uploads.py), or None. Only whoever staged it
    may use it."""
    id = args.get("upload")
    if not id:
        return None
    return uploads.load(uploads_root(), id, owner_email()) or \
        abort(404, "That upload is gone (they're kept a day): queue again from the client")


def disk_root(args):
    """The files on disk a queue request's plan reads: its upload's, or its
    workspace's (the report's, when adding to one). None if there are none."""
    upload = staged_upload(args)
    if upload is not None:
        return upload["disk"]
    report = target_report(args)
    return workspace_root(report["workspace"] if report else args.get("workspace", ""))


def plan_from(args):
    """The plan for a queue dialog request (query string or form). Adding
    to a report uses its workspace, defaults to its UUT versions and
    leaves out combinations that already passed there. With a client's
    staged upload, the plan reads its files instead of the workspace's."""
    report = target_report(args)
    upload = staged_upload(args)
    conn = get_db()
    checked_in = files_choice(args) == scratch_service.CHECKED_IN
    if upload is not None:
        workspace = upload["workspace"]
        if report and report.get("workspace") != workspace:
            abort(409, f"The report is on {report.get('workspace')}, the files are from "
                       f"{workspace}: switch to {report.get('workspace')} and queue again")
        on_disk = upload["disk"]
        root = upload["committed"] if checked_in else on_disk
        linked = links.scan(root)
    else:
        workspace = report["workspace"] if report else args.get("workspace", "")
        on_disk = workspace_root(workspace)
        if on_disk is None:
            abort(404)
        links.refresh(conn, workspace, on_disk)
        linked = links.scripts_by_requirement(conn, workspace)
        # The files as they are on disk, edits included, unless the request
        # asks for them as committed
        root = checked_in_root(workspace) if checked_in else on_disk
        if root is None:
            abort(409, f"Nothing is checked in on {workspace} yet")

    # A report's versions are fixed for its additions (change them on the
    # report); only a UUT it has no version for yet can be picked
    defaults = (report or {}).get("uut_versions", {})
    versions = {
        key[len("version-"):]: value
        for key, value in args.items()
        if key.startswith("version-") and value
    }
    versions.update({uut: version["id"] for uut, version in defaults.items()})
    configured = args.get("configured") == "1"
    options = dict(
        scripts=args.getlist("script"),
        requirements=args.getlist("requirement"),
        versions=versions,
        variations=set(args.getlist("variation")) if configured else None,
        filter_source=args.get("filter", ""),
        links=linked,
        passed=(report_runs.passed_combinations(reports_root(), report["id"])
                if report else None),
        rerun_passed=set(args.getlist("rerun")),
    )
    environments = args.getlist("environment") if configured else None
    plan = build_plan(workspace, root, environments=environments, **options)
    if not configured:
        # Default to the environments some live worker offers
        live = [e for e in plan.available_environments if e in live_environments()]
        if live and live != plan.environments:
            plan = build_plan(workspace, root, environments=live, **options)
    for s in plan.scripts:
        if checked_in and s.skipped == "script not found" and (on_disk / s.script).is_file():
            s.skipped = "not checked in yet: commit it, or run the files as on disk"
    return plan


def render_dialog(plan, report=None, errors=()):
    template = "queue_new.html"
    if request.headers.get("HX-Request"):
        template = "partials/queue_form.html"
    upload = staged_upload(request.values)
    return render_template(
        template,
        plan=plan,
        report=report,
        upload=upload,
        # An upload's dialog picks the report: those of its branch the user can add to
        reports=[r for r in report_runs.reports_for(reports_root(), plan.workspace)
                 if can_change(r)] if upload else [],
        runs=plan.runs(),
        in_work=in_work(plan, upload),
        files=files_choice(request.values),
        live=live_environments(),
        errors=[*errors, *plan.errors],
    )


@jobqueue.route("/new", methods=["GET"])
def new():
    """Queue dialog: choose environments, versions and variations"""
    return render_dialog(plan_from(request.args), target_report(request.args))


@jobqueue.route("/queue", methods=["POST"])
def queue():
    """Queue the dialog's selection as a new report, or add it to the
    report it targets: requirements added there are tracked, tests added
    on their own are not"""
    upload = staged_upload(request.form)
    if upload is None:
        # Run what was pushed last: a mirror fetches first (worktrees are current)
        try:
            workspaces().refresh(request.form.get("workspace"))
        except RuntimeError as e:
            current_app.logger.warning("Fetching before queuing failed: %s", e)
    plan = plan_from(request.form)
    report = target_report(request.form)
    commit = upload["commit"] if upload else workspaces().commit(plan.workspace)
    files = files_choice(request.form)
    source = dict(source=files,
                  edited=in_work(plan, upload) if files == scratch_service.IN_WORK else {})
    if upload is not None:
        # From a client's worktree: the commit may never have been pushed
        source["uploaded"] = {"device": upload.get("device"),
                              "commit_known": bool(commit) and workspaces().has_commit(commit)}
    # A new report verifies the requirements its workspace does, and uses
    # its template: the server's copy of the branch, if it has one
    on_disk = workspace_root(plan.workspace) or disk_root(request.form)
    context, _ = requirement_models.workspace_context(get_db(), on_disk)
    try:
        if report is None:
            report_id, _ = report_runs.queue_plan(
                get_db(), reports_root(), plan, context=context,
                template=export.find_template(on_disk),
                owner=owner_email(), commit=commit, **source)
        else:
            report_id = report["id"]
            tracked = plan.requirements if request.form.getlist("requirement") else {}
            report_runs.add_plan(get_db(), reports_root(), report_id, plan, tracked, context,
                            owner=owner_email(), commit=commit, **source)
    except models.QueueError as e:
        return render_dialog(plan, report, e.errors)
    target = url_for("reports.report", report_id=report_id)
    if request.headers.get("HX-Request"):
        resp = make_response("", 204)
        resp.headers["HX-Redirect"] = target
        return resp
    return redirect(target)


@jobqueue.route("/stage", methods=["POST"])
def stage():
    """The local client's Queue…: stage the scripts' files on the central
    server (as on disk and as committed, with which are edited) and go to
    its queue dialog on them, to pick the report and the rest there"""
    from ..services import client
    central = central_client()
    if central is None:
        abort(404)
    workspace, scripts = request.form.get("workspace", ""), request.form.getlist("script")
    on_disk = workspace_root(workspace)
    if on_disk is None or not scripts:
        abort(404)
    try:
        files = client.upload_files(on_disk, scripts)
        committed = client.committed_files(checked_in_root(workspace), scripts)
        staged = central.stage(workspace, scripts, files, committed,
                               edited=workspaces().edited(workspace) & set(files),
                               commit=workspaces().commit(workspace))
    except client.ClientError as e:
        abort(400, str(e))
    url = staged["url"]
    if files_choice(request.form) == scratch_service.CHECKED_IN:
        url += "&files=checked+in"
    return redirect(url)


@jobqueue.route("/jobs", methods=["POST"])
def queue_job():
    """Queue a script as a new report.

    JSON body: workspace (branch name), script (path relative to its scripts
    root), and optionally files ("in work", the default: as on disk; or
    "checked in"), text (content overriding the file), environment and
    uut_versions (uut name -> version id).
    """
    data = request.json or {}
    try:
        workspaces().refresh(data.get("workspace"))
    except RuntimeError as e:
        current_app.logger.warning("Fetching before queuing failed: %s", e)
    files = files_choice(data)
    root = (checked_in_root if files == scratch_service.CHECKED_IN
            else workspace_root)(data.get("workspace"))
    if root is None or not data.get("script"):
        return jsonify({"errors": ["a known workspace and a script are required"]}), 400
    try:
        report_id, run_id = report_runs.queue_script(
            get_db(),
            reports_root(),
            root,
            data["script"],
            text=data.get("text"),
            environment=data.get("environment"),
            versions=data.get("uut_versions"),
            workspace=data["workspace"],
            owner=owner_email(),
            commit=workspaces().commit(data["workspace"]) if data.get("text") is None else None,
            source=files,
        )
    except models.QueueError as e:
        return jsonify({"errors": e.errors}), 400
    except FileNotFoundError:
        return jsonify({"errors": [f"No script {data['script']}"]}), 400
    return jsonify({"report_id": report_id, "run_id": run_id}), 201


@jobqueue.route("/workers", methods=["GET"])
def list_workers():
    show = request.args.get("show")
    show_all = show and show == "all"
    hx_request = request.headers.get("HX-Request", False)

    now = models.utcnow()
    missing_time = now - models.MISSING_AFTER

    workers = models.find_workers(get_db(), None if show_all else missing_time)

    if hx_request or "text/html" in request.headers.get("Accept", ""):
        return render_template(
            "workers.html",
            workers=workers,
            show_all=(None if show_all else "all"),
            missing_time=missing_time,
            hx_request=request.headers.get("HX-Request", False),
        )
    else:
        return jsonify([asdict(worker) for worker in workers])


# Worker API. On a central server only a worker token may call it
# (web/auth.py), and a worker's url belongs to the token it checked in
# with.


def worker_url():
    return (request.json or {}).get("worker_url")


def token_name():
    """The name of the worker token this request came with, or None"""
    token = g.get("worker_token")
    return token.name if token else None


def foreign_worker(url):
    """An error response if `url` checked in with another worker token"""
    name = token_name()
    if name is None or not url:
        return None
    worker = models.get_worker(get_db(), url)
    if worker is not None and worker.token and worker.token != name:
        return jsonify({"error": f"Worker {url} belongs to another worker token"}), 403
    return None


@jobqueue.before_request
def check_worker():
    if request.endpoint in WORKER_API:
        url = (request.args.get("worker_url") if request.method == "GET"
               else (request.get_json(silent=True) or {}).get("worker_url")
               or (request.get_json(silent=True) or {}).get("url"))
        return foreign_worker(url)
    return None


def api_call(operation, *args, **kwargs):
    """Run a services.jobs operation, mapping its errors to HTTP"""
    try:
        return operation(get_db(), reports_root(), *args, **kwargs), None
    except models.NoSuchJob:
        return None, (jsonify({"error": "No such job"}), 404)
    except models.NotHeld:
        return None, (jsonify({"error": "Job is not held by this worker"}), 409)
    except ValueError as e:
        return None, (jsonify({"error": str(e)}), 400)


@jobqueue.route("/workers", methods=["POST"])
def register_worker():
    data = request.json or {}
    if not data.get("url"):
        return jsonify({"error": "Worker name is required"}), 400
    _, error = api_call(
        models.check_in,
        data["url"],
        data.get("status", "available"),
        uut_types=data.get("uut_types"),
        environments=data.get("environments"),
        started=bool(data.get("started")),
        token=token_name(),
    )
    return error or ("OK!", 200)


@jobqueue.route("/jobs", methods=["GET"])
def list_jobs():
    jobs = models.available_jobs(
        get_db(),
        reports_root(),
        request.args.get("worker_url"),
        request.args.get("status", "pending"),
    )
    return jsonify([models.job_json(job) for job in jobs])


@jobqueue.route("/jobs/<id>/claim", methods=["POST"])
def claim_job(id):
    if not worker_url():
        return jsonify({"error": "worker_url is required"}), 400
    job, _ = api_call(models.claim_job, id, worker_url())
    if job is None:
        return jsonify({"error": "Job is not pending"}), 409
    return jsonify(job)


@jobqueue.route("/jobs/<id>/start", methods=["POST"])
def start_job(id):
    _, error = api_call(models.start_job, id, worker_url())
    return error or jsonify({"status": "running"})


@jobqueue.route("/jobs/<id>/release", methods=["POST"])
def release_job(id):
    _, error = api_call(models.release_job, id, worker_url())
    return error or jsonify({"status": "pending"})


@jobqueue.route("/jobs/<id>/events", methods=["POST"])
def post_events(id):
    _, error = api_call(models.record_events, id, worker_url(), request.json["events"])
    return error or jsonify({"status": "ok"})


@jobqueue.route("/jobs/<id>/files", methods=["POST"])
def attach_file(id):
    """JSON body: worker_url, name, data (base64)"""
    data = request.json or {}
    try:
        content = base64.b64decode(data.get("data", ""), validate=True)
    except ValueError:
        return jsonify({"error": "data must be base64"}), 400
    name, error = api_call(models.attach_file, id, worker_url(),
                           data.get("name", ""), content)
    return error or jsonify({"name": name})


@jobqueue.route("/jobs/<id>/complete", methods=["POST"])
def complete_job(id):
    data = request.json or {}
    outcome = data.get("outcome")
    _, error = api_call(
        models.complete_job,
        id,
        worker_url(),
        outcome,
        **{key: data[key]
           for key in ("installed", "fingerprint", "mode") if key in data},
        worker_token=token_name(),
    )
    return error or jsonify({"status": "done", "outcome": outcome})


@jobqueue.app_template_filter()
def humanize_ts(timestamp=False):
    """
    Get a datetime object or a int() Epoch timestamp and return a
    pretty string like 'an hour ago', 'Yesterday', '3 months ago',
    'just now', etc
    """
    now = models.utcnow()
    try:
        diff = now - timestamp
    except TypeError:
        diff = now - datetime.fromtimestamp(timestamp)
    second_diff = diff.seconds
    day_diff = diff.days

    if day_diff < 0:
        return ""

    if day_diff == 0:
        if second_diff < 10:
            return "just now"
        if second_diff < 60:
            return str(int(second_diff)) + " seconds ago"
        if second_diff < 120:
            return "a minute ago"
        if second_diff < 3600:
            return str(int(second_diff / 60)) + " minutes ago"
        if second_diff < 7200:
            return "an hour ago"
        if second_diff < 86400:
            return str(int(second_diff / 3600)) + " hours ago"
    if day_diff == 1:
        return "Yesterday"
    if day_diff < 7:
        return str(day_diff) + " days ago"
    if day_diff < 31:
        return str(int(day_diff / 7)) + " weeks ago"
    if day_diff < 365:
        return str(int(day_diff / 30)) + " months ago"
    return str(int(day_diff / 365)) + " years ago"
