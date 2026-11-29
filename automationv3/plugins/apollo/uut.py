"""The lunar module as a unit under test: its versions (Luminary ropes),
installing one, and booting it

Versions are ropes (see model/rope.py): the three released Luminary
revisions, and any local builds uploaded to the build repository, the
folder named by AUTOMATION_LM_BUILDS (one subfolder per build, holding
its luminary.json). Uploaded builds are for scratch runs only.

What is installed, and the flight, live in the environment's work
directory, so every run on that environment sees the same LM. Booting
to a start point after PDI flies there with the nominal crew; the result
is cached in the work directory, keyed by everything that shapes the
flight, so the next boot to the same point is a file read.

A script's start options are boot settings (see model/sim.py), e.g.
(uut :lm {:mission :extended :start :high-gate :crew :manual}). A
flight still where it was booted, booted as those settings would boot
it (the ones left out at their defaults), is kept. Settings under
:on-start are used when the LM really boots, and never compared.
"""

import hashlib
import json
import os
import shutil
import time
from pathlib import Path

from automationv3.framework.uut import KEPT, STARTED, UUT, LocalBuild, StartRejected, Version

from .model import missions as M
from .model import rope as R
from .model import sim


class LunarModule(UUT):
    """The Apollo lunar module and its guidance computer. Its handle is `lm`."""

    name = "lm"
    BUILD = "luminary.json"

    # Versions and builds

    def list_versions(self):
        """The released ropes, then any uploaded builds, oldest first"""
        released = [Version(id, R.digest(rope)) for id, rope in R.RELEASES.items()]
        return released + [Version(id, R.digest(rope)) for id, rope in self.uploaded()]

    def report_versions(self):
        return [v for v in self.list_versions() if v.id in R.RELEASES]

    @staticmethod
    def build_repo():
        path = os.environ.get("AUTOMATION_LM_BUILDS")
        return Path(path) if path else None

    def uploaded(self):
        """(id, rope) for every build in the build repository, oldest first"""
        repo = self.build_repo()
        if repo is None or not repo.is_dir():
            return []
        builds = sorted((p for p in repo.iterdir() if (p / self.BUILD).is_file()),
                        key=lambda p: ((p / self.BUILD).stat().st_mtime, p.name))
        found = []
        for folder in builds:
            try:
                found.append((folder.name, R.parse((folder / self.BUILD).read_text(encoding="utf-8"))))
            except ValueError:
                continue
        return found

    def rope(self, version):
        if version.id in R.RELEASES:
            return R.RELEASES[version.id]
        rope = dict(self.uploaded()).get(version.id)
        if rope is None:
            raise ValueError(f"lm has no version {version.id}")
        return rope

    def find_local_build(self, path):
        build = Path(path) / self.BUILD
        if not build.is_file():
            return None
        found = R.digest(R.parse(build.read_text(encoding="utf-8")))
        return LocalBuild(self.name, build, f"local-{found[:12]}", found, build.stat().st_mtime)

    def upload_build(self, build):
        repo = self.build_repo()
        if repo is None:
            raise RuntimeError("Set AUTOMATION_LM_BUILDS to the lunar module's build repository")
        (repo / build.id).mkdir(parents=True, exist_ok=True)
        shutil.copy2(build.path, repo / build.id / self.BUILD)
        return Version(build.id, build.digest)

    # The state on an environment

    def path(self, env):
        return Path(env.workdir) / "lm-state.json"

    def load(self, env):
        path = self.path(env)
        if path.exists():
            return json.loads(path.read_text(encoding="utf-8"))
        return {"installed": None, "rope": None, "flight": None, "wall": None}

    def save(self, env, state):
        path = self.path(env)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, separators=(",", ":")), encoding="utf-8")
        tmp.replace(path)

    def installed_version(self, env):
        installed = self.load(env)["installed"]
        return Version(**installed) if installed else None

    def install(self, version, env):
        if version not in self.list_versions():
            raise ValueError(f"lm has no version {version.id}")
        self.save(env, {"installed": {"id": version.id, "digest": version.digest},
                        "rope": self.rope(version), "flight": None, "wall": None})

    ON_START = "on-start"

    def start(self, version, env, options, fresh=False):
        """Boot for the script's settings (none: a standard mission at
        PDI with the nominal crew), unless the flight is already booted
        with them and hasn't moved since"""
        settings = {k: v for k, v in options.items() if k != self.ON_START}
        on_start = options.get(self.ON_START) or {}
        if not fresh and self.started_with(version, env, settings, ignore=set(on_start)):
            return KEPT
        state = self.load(env)
        try:
            state["flight"] = self.boot(state["rope"], {**settings, **on_start}, env)
        except sim.BootRejected as e:
            raise StartRejected(str(e)) from None
        state["wall"] = time.time() if getattr(env, "pace", None) else None
        self.save(env, state)
        return STARTED

    def started_with(self, version, env, settings, ignore=()):
        """True if the flight was booted as `settings` would boot it
        (settings in `ignore` aside) and hasn't moved since"""
        handle = self.handle(version, env)
        if not handle.booted() or not handle.at_start():
            return False
        wanted = sim.configuration(settings)
        booted = handle._read(lambda s: s["config"])
        return all(booted.get(k) == v for k, v in wanted.items() if k not in ignore)

    def boot(self, rope, config, env):
        """A flight booted for `config`; raises sim.BootRejected if the
        rope won't take the load"""
        if rope is None:
            raise RuntimeError("lm isn't installed in this environment")
        c = sim.configuration(config)
        settings = environment_settings(env)
        key = hashlib.sha256(json.dumps(
            [M.MODEL_VERSION, R.digest(rope), {**c, "crew": None}, settings],
            sort_keys=True).encode()).hexdigest()[:24]
        cache = Path(env.workdir) / "lm-starts" / f"{key}.json"
        if c["start"] != "pdi" and cache.exists():
            flight = json.loads(cache.read_text(encoding="utf-8"))
        else:
            flight = sim.boot(rope, {**c, "crew": "nominal"}, settings)
            if c["start"] != "pdi":
                cache.parent.mkdir(parents=True, exist_ok=True)
                cache.write_text(json.dumps(flight, separators=(",", ":")), encoding="utf-8")
        return sim.with_crew(flight, c["crew"])

    def handle(self, version, env):
        from .handle import LunarModuleHandle
        return LunarModuleHandle(self, env)


def environment_settings(env):
    """What the environment changes in a flight (see environments.py)"""
    settings = getattr(env, "settings", None)
    return settings() if callable(settings) else {}
