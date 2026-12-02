"""Staged uploads: a local client's files, waiting to go into a report

The local client queues into a report on the central server by staging the
files first: each script's closure as it is on disk, and as committed, with
which of them have edits that aren't committed and the commit they sit on.
The central server's queue dialog then plans from the upload (see
web/jobs.plan_from) as it would from a workspace on disk, so the Edited
badges and the choice of files work the same there.

An upload belongs to whoever staged it, and is deleted a day after.

    <uploads>/<id>/upload.json   {id, owner, workspace, scripts, edited,
                                  commit, device, created}
    <uploads>/<id>/disk/         the files as on disk
    <uploads>/<id>/committed/    the files as committed (those that are)
"""

import json
import shutil
import uuid
from datetime import datetime, timedelta
from pathlib import Path

from .util import utcnow, write_json

KEEP = timedelta(days=1)
DISK, COMMITTED = "disk", "committed"


def write_files(folder, files):
    for path, text in files.items():
        dest = folder / path
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")


def stage(root, owner, workspace, scripts, files, committed, edited=(), commit=None,
          device=None):
    """Keep an upload under `root`: `files` (path -> text) as on disk,
    `committed` as committed. Returns its id. Older uploads are pruned."""
    root = Path(root)
    prune(root)
    id = uuid.uuid4().hex
    folder = root / id
    write_files(folder / DISK, files)
    write_files(folder / COMMITTED, committed)
    write_json(folder / "upload.json", {
        "id": id, "owner": owner, "workspace": workspace, "scripts": list(scripts),
        "edited": sorted(set(edited) & set(files)), "commit": commit, "device": device,
        "created": utcnow().isoformat()})
    return id


def load(root, id, owner=None):
    """The upload `id` (its upload.json, with `disk` and `committed`: its
    folders), or None if there is none, or it isn't `owner`'s"""
    if not id or not all(c in "0123456789abcdef" for c in id):
        return None
    folder = Path(root) / id
    try:
        upload = json.loads((folder / "upload.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if owner is not None and upload.get("owner") not in (None, owner):
        return None
    return {**upload, "disk": folder / DISK, "committed": folder / COMMITTED}


def prune(root, now=None):
    """Delete the uploads staged more than KEEP ago"""
    now = now or utcnow()
    root = Path(root)
    if not root.is_dir():
        return
    for folder in root.iterdir():
        try:
            created = json.loads((folder / "upload.json").read_text(encoding="utf-8"))["created"]
            if now - datetime.fromisoformat(created) <= KEEP:
                continue
        except (OSError, ValueError, KeyError):
            pass  # unreadable: a half-written upload, or not one
        shutil.rmtree(folder, ignore_errors=True)
