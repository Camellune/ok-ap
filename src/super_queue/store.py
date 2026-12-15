"""Plan import never executes meta.py and never rewrites the source configuration."""

import json
import os
from contextlib import contextmanager
from dataclasses import asdict
from pathlib import Path
from tempfile import NamedTemporaryFile

from PySide6.QtCore import QLockFile

from src.core import queue_plans
from src.core.user_data import PATROL_PLANS_FILE, QUEUE_PLANS_FILE, QUEUE_RUNTIME_FILE, ROUTE_PLANS_FILE
from src.super_queue.model import Member, Plan, digest
from src.super_queue.scheduler import State


def save_plan(name, plan, path=QUEUE_PLANS_FILE, *, overwrite=False):
    return queue_plans.save_plan(path, name, asdict(plan), overwrite=overwrite)


def load_plan(name, path=QUEUE_PLANS_FILE):
    return Plan.parse(queue_plans.read_plans(path)[name])


def legacy_plans(config_dir, route_file=ROUTE_PLANS_FILE, patrol_file=PATROL_PLANS_FILE, *, skipped=None):
    """Explicit read-only import. Keep missing folders visible, never fall back to older route formats."""
    if skipped is None:
        skipped = []
    for kind, path, task, key in (
        ("route", route_file, "RunRouteTask", "路线队列"),
        ("patrol", patrol_file, "RunPatrolTask", "巡游队列"),
    ):
        try:
            plans = json.loads(Path(path).read_text(encoding="utf-8-sig"))
            if not isinstance(plans, dict):
                raise ValueError
        except FileNotFoundError:
            plans = {}
        except (OSError, ValueError):
            skipped.append(Path(path).name)
            plans = {}
        config = Path(config_dir) / f"{task}.json"
        try:
            raw = json.loads(config.read_text(encoding="utf-8-sig"))
            if not isinstance(raw, dict):
                raise ValueError
            queue = raw.get(key, raw.get("路线" if kind == "route" else "巡游路线"))
            if isinstance(queue, str):
                queue = [queue] if queue else []
            if queue:
                name = config.name
                while name in plans:
                    name += " (1)"
                plans[name] = {"queue": queue}
        except FileNotFoundError:
            pass
        except (OSError, ValueError):
            skipped.append(config.name)
        for name, legacy in plans.items():
            if (
                not name.strip()
                or name != name.strip()
                or not isinstance(legacy, dict)
                or not isinstance(legacy.get("queue"), list)
                or not legacy["queue"]
                or type(legacy.get("repeat", False)) is not bool
            ):
                skipped.append(f"{key} · {name}")
                continue
            members = []
            for i, target in enumerate(legacy["queue"]):
                try:
                    members.append(Member(kind, target, id=digest([str(config_dir), kind, name, i, target])[:32]))
                except ValueError:
                    skipped.append(f"{key} · {name} #{i + 1}")
            if members:
                yield f"{key} · {name}", Plan(tuple(members), id=digest([str(config_dir), kind, name])[:32])


def _replace(path, content):
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=path.parent, delete=False) as f:
        tmp = Path(f.name)
        try:
            f.write(content)
            f.flush()
            os.fsync(f.fileno())
        except BaseException:
            f.close()
            tmp.unlink(missing_ok=True)
            raise
    try:
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


class RuntimeStore:
    def __init__(self, path=QUEUE_RUNTIME_FILE):
        self.path = Path(path)
        self.hold = self.path.with_suffix(".hold")
        self.backup = self.path.with_suffix(".previous.json")
        self.trial_path = self.path.with_suffix(".trial.json")
        self._previous = None

    @contextmanager
    def claim(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        lock = QLockFile(str(self.path) + ".lock")
        lock.setStaleLockTime(0)
        if not lock.tryLock(0):
            raise BlockingIOError(str(self.path))
        try:
            yield
        finally:
            lock.unlock()

    def read(self, *, trial=False) -> State | None:
        path = self.trial_path if trial else self.path
        try:
            data = path.read_bytes()
        except FileNotFoundError:
            if not trial and self.backup.exists():
                raise ValueError(f"Missing queue state: {self.path}") from None
            return None
        try:
            raw = json.loads(data)
            if digest(raw["data"]) != raw["sha256"]:
                raise ValueError("Checksum mismatch")
            state = State.parse(raw["data"])
            if trial and not state.unconfirmed:
                raise ValueError("Invalid trial receipt")
        except (AttributeError, ValueError, KeyError, TypeError, OverflowError) as exc:
            raise ValueError(f"Invalid queue state: {path}") from exc
        if not trial:
            self._previous = data
        return state

    def latest(self):
        return self.read(trial=True) or self.read()

    def save(self, state, *, trial=False):
        # A trial performs real actions. Keep only the unresolved submission,
        # separate from the previous normal run and its backup.
        if trial and not state.unconfirmed:
            self.trial_path.unlink(missing_ok=True)
            return
        payload = asdict(state)
        data = json.dumps({"data": payload, "sha256": digest(payload)}, allow_nan=False, separators=(",", ":")).encode()
        if trial:
            _replace(self.trial_path, data)
            return
        if self._previous is not None and self._previous != data:
            _replace(self.backup, self._previous)
        _replace(self.path, data)
        self._previous = data
