"""Adapt registered task instances without starting another executor or saving temporary settings."""

import time
from contextlib import contextmanager
from copy import deepcopy
from hashlib import sha256

from src.core.account_override_mixin import AccountOverrideMixin
from src.super_queue.model import digest
from src.super_queue.scheduler import Defer, Done, Yield
from src.tasks.account.account_scope_store import get_account_task_overrides


class ReviewRequired(RuntimeError):
    """Do not dispatch more work in this game session."""


class InvalidMember(ValueError):
    """A missing or changed target requires manual intervention."""


class _AccountConfig(dict):
    """A detached config can receive the existing multi-account lookup hook."""


def registered(executor):
    return {
        f"{type(t).__module__}.{type(t).__name__}": t
        for t in executor.onetime_tasks
        if getattr(t, "visible", True) and getattr(t, "owns_game", False) is not True
    }


def folder_revision(folder):
    # Include local helpers and actual recordings. Exclude caches and generated reports.
    hasher = sha256()
    for path in sorted(folder.rglob("*")):
        if path.suffix not in (".json", ".py", ".jsonl") or not path.is_file():
            continue
        hasher.update(path.relative_to(folder).as_posix().encode())
        hasher.update(sha256(path.read_bytes()).digest())
    return hasher.hexdigest()


def task_options(task, options, account):
    data = deepcopy({**task.default_config, **(task.config or {})})
    if not options.keys() <= task.default_config.keys():
        raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
    if account and data.get("多账户独立配置", True):
        for key, value in get_account_task_overrides(account, type(task).__name__).items():
            if key in data:
                data[key] = AccountOverrideMixin._coerce_override_value(data[key], value)
    for key, value in options.items():
        base = task.default_config[key]
        if base is not None and type(value) is not type(base) and not (type(base) is float and type(value) is int):
            raise InvalidMember(task.tr("任务参数已变化，请重新配置。"))
        data[key] = deepcopy(value)
    return data


@contextmanager
def _temporary(task, **attrs):
    old = vars(task).copy()
    try:
        vars(task).update(attrs)
        yield
    finally:
        for name in attrs:
            if name in old:
                vars(task)[name] = old[name]
            else:
                vars(task).pop(name, None)


class MemberSession:
    """Cooperative exits happen on the executor thread, after releasing the member's inputs."""

    def __init__(self, host, queue, run):
        self.host = host
        self.queue = queue
        self.run = run
        self.member = queue.members[run.member_id]
        self.entry = run.entry
        self.checkpoint = deepcopy(run.checkpoint)
        self.result = None
        self.last = host.active_time()

    def elapsed(self):
        now = self.host.active_time()
        elapsed = max(0, now - self.last)
        self.run.active += elapsed
        self.run.idle += elapsed
        self.last = now

    def check(self):
        self.elapsed()
        if self.member.stall_timeout and self.run.idle >= self.member.stall_timeout:
            raise TimeoutError(self.host.tr("成员长时间没有进展。"))

    def progress(self):
        self.elapsed()
        self.run.idle = 0

    def verify(self, fingerprint):
        if self.run.fingerprint and self.run.fingerprint != fingerprint:
            raise InvalidMember(self.host.tr("目标或参数已变化，请核对检查点。"))
        if not self.run.fingerprint:
            self.run.fingerprint = fingerprint
            self.host.persist()

    def before_action(self):
        if not self.run.unsafe:
            self.run.unsafe = True
            self.host.persist()

    def should_yield(self, *, allow_preemption=True):
        self.host.executor.check_enabled()
        if self.host.skip_id == self.run.id:
            return True
        if not allow_preemption:
            return False
        priority = self.queue.priority(self.run.member_id)
        return self.queue.select(time.time(), above=priority, blocked=self.host.blocked) is not None

    def boundary(self, checkpoint, *, final=False, allow_preemption=True):
        """True tells the caller to return now. It must not enter another game step."""
        self.progress()
        self.run.checkpoint = deepcopy(checkpoint)
        self.run.unsafe = False
        self.host.persist()
        if not final and self.should_yield(allow_preemption=allow_preemption):
            self.result = Yield(self.run.checkpoint)
            return True
        return False

    def task(self):
        task = registered(self.host.executor).get(self.member.target)
        if task is None:
            raise InvalidMember(self.member.target)
        plan = self.queue.state.plan
        config = task_options(task, self.member.options, plan.account)
        self.verify(digest([self.member.target, config]))
        multi = config.get("多账户模式", False)
        if multi:
            # Even a partial failure may leave a different account logged in.
            self.queue.state.intent = "review"
        with _temporary(
            task,
            config=_AccountConfig(config) if isinstance(task, AccountOverrideMixin) else config,
            current_account_id=plan.account,
            current_user="",
            _account_override_provider=None,
            info={},
            _logged_in=False,
            queue_context=self,
            queue_production=plan.production,
            active_time=self.host.active_time,
            daily_runner=None,
            running=True,
            _enabled=True,
            _paused=False,
            exit_after_task=False,
        ):
            if multi and isinstance(task, AccountOverrideMixin):
                task._bind_account_aware_config_get()
            if getattr(task, "should_ensure_main_on_start", lambda: False)():
                task.ensure_main(time_out=task.start_ensure_main_timeout)
            # No generic replay of purchases, submissions or arbitrary third-party code.
            if getattr(task, "queue_replay_safe", False) is not True:
                self.before_action()
            with (
                _temporary(self.host, needs_frame=getattr(task, "needs_frame", True)),
                self.host.use_sleep_check(task.sleep_check, task.sleep_check_interval),
            ):
                returned = task.run()
            if self.result is not None:
                return self.result
            if isinstance(returned, (Yield, Defer, Done)):
                return returned
            if task.daily_runner and task.daily_runner.final_summary.get("status") == "未开始":
                return Done("skipped")
            if returned is False or (task.daily_runner and task.daily_runner.final_summary.get("all_fail_tasks")):
                # A known negative outcome is terminal. Do not replay an entire daily round.
                return Done("failed", task.tr("任务执行失败"))
            return Done()
