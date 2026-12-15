"""Dispatch independent production batches and reconcile them with a single shared scan."""

from collections import Counter, defaultdict
from dataclasses import replace

from src.data.home_buildings import HomeBuilding
from src.data.page import page_home
from src.home.buildings import BuildingNavigator
from src.home.harvest import claim_home
from src.home.inventory import HomeInventory
from src.home.planner import PARTICLES, plan_orders
from src.home.production import ProductionPanel
from src.home.reading import HomeReadError
from src.home.terminal import MAX_QUANTITY, terminal_store
from src.home.workshop import Workshop


class TerminalRunner:
    def __init__(self, task, store=terminal_store):
        self.store = store
        self.issued = set()
        self.task = task
        self.nav = BuildingNavigator(task)
        self.locations = defaultdict(list)
        self.page = 0
        self.current = None

    def _index(self, jobs):
        needed = {b for job in jobs for b in job.recipe.buildings}
        self.nav.ensure_list()
        for page in range(self.nav.MAX_SCROLLS):
            if page and self.nav.scroll(down=True):
                break
            self.page = page
            frame = self.nav.list_frame()
            for building in needed:
                for target in self.nav.cards(building, frame).values():
                    self.locations[building].append((page, target))
            if all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                break
        self.task.log_info(f"Terminal building positions: { {b.value: len(v) for b, v in self.locations.items()} }")

    def _close(self):
        if self.current:
            self.nav.close()
            self.current = None

    def _open(self, building):
        if self.current and self.current.building == building:
            return self.current
        self._close()
        page, target = self.locations[building][0]
        self.nav.seek(self.page, page)
        self.page = page
        self.nav.open(building, target)
        self.current = Workshop(ProductionPanel(self.nav, building))
        return self.current

    def _finish_visit(self):
        self._close()
        self.task.send_key("esc", after_sleep=0.25)
        self.task.ui_ensure(page_home)
        self.locations.clear()
        self.page = 0

    def refresh(self, *, collected=False, replenish=True):
        with self.store.edit() as state:
            state.stale = True
            self.issued.update(r.item for r in state.pending if r.source == "rule")
        if not collected:
            claim_home(self.task)
        counts = HomeInventory(self.task).scan()
        with self.store.edit() as state:
            state.snapshot(counts)
            if replenish:
                state.replenish(self.issued)
        return state

    def _particles(self, plan):
        if HomeBuilding.ELEMENTAL_KILN not in self.locations:
            return 0
        job = next(j for j in plan.jobs if any(k == PARTICLES for k, _ in j.inputs))
        return self._open(HomeBuilding.ELEMENTAL_KILN).particle_stock(job.recipe, plan.used[PARTICLES])

    def fulfil_orders(self, orders, *, kiln):
        """The board has already harvested and submitted ready cards. Share its one baseline scan."""
        state = self.refresh(collected=True, replenish=False)
        accepted, plan = plan_orders(orders, state.stock, kiln=kiln)
        if state.uncertain or state.running:
            raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
        if plan.jobs:
            self._index(plan.jobs)
            stock = state.stock.copy()
            if plan.used[PARTICLES]:
                stock[PARTICLES] = self._particles(plan)
            if PARTICLES in stock or any(self.locations.keys().isdisjoint(j.recipe.buildings) for j in plan.jobs):
                accepted, plan = plan_orders(orders, stock, kiln=kiln, buildings=self.locations.keys())
            if not plan.jobs or state.pending or state.rules:
                self._finish_visit()
        with self.store.edit() as state:
            state.order(plan.targets + plan.kept, kiln=kiln)
            state.replenish(self.issued)
        self.run()
        # A ready button is still checked on the board before spending anything.
        current = self.store.read().stock
        ready, _ = plan_orders(accepted, current, buildings=set())
        return len(ready)

    def _reserve_start(self, item, count):
        with self.store.edit() as state:
            state.uncertain[item] += count

    def _dispatch(self, jobs, available):
        """Use only inputs physically present in this snapshot. Fill free slots before scanning again."""
        # Never consume and produce the same item between two scans. Only its
        # net change would be observable, hiding completed batches.
        products = {job.item for job in jobs}
        pending = [j for j in jobs if all(key not in products for key, _ in j.inputs)]
        active = defaultdict(list)
        full = set()
        for _ in self.task.loop(3600, yield_frame=False):
            choices = [
                (j, [b for b in j.recipe.buildings if b in self.locations and b not in full])
                for j in pending
                if j.available(available)
            ]
            choices = [(j, bs) for j, bs in choices if bs]
            if not choices:
                return active
            job, buildings = min(choices, key=lambda pair: (len(pair[1]), -pair[0].seconds))
            building = min(buildings, key=lambda b: (len(active.get(b, ())), sum(b in bs for _, bs in choices), b))
            worker = self._open(building)
            running = worker.enqueue(
                replace(job, quantity=min(MAX_QUANTITY, job.available(available))),
                before_start=lambda n, item=job.item: self._reserve_start(item, n),
            )
            if running is None:
                # Never change the indexed building for a batch we must still observe.
                if building not in active and len(self.locations[building]) > 1:
                    self._close()
                    self.locations[building].pop(0)
                else:
                    full.add(building)
                continue
            count = running.batch.quantity
            with self.store.edit() as state:
                state.uncertain -= Counter({job.item: count})
                state.running[job.item] += count
            active[building].append(running)
            for key, cost in job.inputs:
                available[key] -= cost * count
            pending.remove(job)
            if job.quantity > count:
                pending.append(replace(job, quantity=job.quantity - count))
        return active

    def _wait_for_wave(self, active):
        due = {b: rows[0].started + max(1, sum(r.batch.seconds for r in rows) * 0.5) for b, rows in active.items()}
        for _ in self.task.loop(float("inf"), yield_frame=False):
            if not due:
                return
            building = min(due, key=due.__getitem__)
            self.task.sleep(max(0, due[building] - self.task.active_time()))
            worker = self._open(building)
            for running in reversed(active[building]):
                remaining = worker.remaining(running)
                if remaining:
                    now = self.task.active_time()
                    made = running.batch.quantity - remaining
                    delay = (now - running.started) * remaining / made if made else 15
                    due[building] = now + max(1, min(delay, running.batch.seconds))
                    break
            else:
                del due[building]

    def run(self, *, refresh=False):
        state = self.store.read()
        if refresh or not state.updated or state.stale:
            state = self.refresh()
        for _ in self.task.loop(float("inf"), yield_frame=False):
            self.task.executor.check_enabled()
            if state.uncertain or state.running:
                raise HomeReadError(self.task.tr("有批次尚未核实入包，请检查游戏后更新库存。"))
            plan = state.schedule()
            if not plan.jobs:
                if self.locations:
                    self._finish_visit()
                if state.pending:
                    self.task.log_warning(self.task.tr("原料不足，已保留请求。"))
                return
            if not self.locations:
                self._index(plan.jobs)
            available = state.stock - state.delivery
            if plan.used[PARTICLES]:
                available[PARTICLES] = self._particles(plan)
                plan = state.schedule(available[PARTICLES])
            active = self._dispatch(plan.jobs, available)
            if not active:
                self._finish_visit()
                raise HomeReadError(self.task.tr("没有可用的建筑、空位或原料，已保留请求。"))
            self._wait_for_wave(active)
            self._finish_visit()
            state = self.refresh()
