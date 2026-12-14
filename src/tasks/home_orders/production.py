"""Cache the management grid once, then visit only the buildings used by this run."""

from collections import Counter, defaultdict
from dataclasses import replace

from src.data.home_buildings import HomeBuilding
from src.data.page import page_home
from src.image.home_buildings import find_building_cards
from src.tasks.home_orders.planner import PARTICLES, plan_orders
from src.tasks.home_orders.workshop import OrderWorkshop


class OrderProduction:
    def __init__(self, task):
        self.task = task
        self.locations = defaultdict(list)
        self.page = 0
        self.current = None

    def _index(self, jobs):
        needed = {b for job in jobs for b in job.recipe.buildings}
        search = OrderWorkshop(self.task, next(iter(needed)))
        search._return_to_building_list()
        for page in range(search.MAX_SCROLLS):
            if page and search._scroll_building_list(down=True):
                break
            self.page = page
            frame = search._building_list_frame()
            for building in needed:
                for target in find_building_cards(frame, building).values():
                    self.locations[building].append((page, target))
            if all(any(b in self.locations for b in j.recipe.buildings) for j in jobs):
                break
        self.task.log_info(f"Order building positions: { {b.value: len(v) for b, v in self.locations.items()} }")

    def _close(self):
        if self.current:
            self.current._close_building()
            self.current = None

    def _open(self, building):
        if self.current and self.current.building == building:
            return self.current
        self._close()
        worker = OrderWorkshop(self.task, building)
        page, target = self.locations[building][0]
        if page < self.page:
            # The final scroll is clamped, so an inverse wheel delta is not reliable.
            worker.scroll_relative(0.5, 0.5, 100, after_sleep=0.25)
            self.page = 0
        if page > self.page:
            worker.scroll_relative(0.5, 0.5, -18 * (page - self.page), after_sleep=0.28)
            self.page = page
        worker._building_list_frame()
        worker.click_box(target, after_sleep=0)
        worker.wait_building_open()
        self.current = worker
        return worker

    def prepare(self, orders, stock, kiln):
        # Only probe the currency picker when an otherwise feasible plan needs ore.
        provisional = Counter(stock)
        if kiln:
            provisional[PARTICLES] = sum(o.quantity for o in orders) * 1000
        accepted, jobs = plan_orders(orders, provisional, kiln=kiln)
        if not jobs:
            return accepted, jobs
        self._index(jobs)
        particles = [(j, n * j.quantity) for j in jobs for key, n in j.inputs if key == PARTICLES]
        if particles and HomeBuilding.ELEMENTAL_KILN in self.locations:
            worker = self._open(HomeBuilding.ELEMENTAL_KILN)
            stock[PARTICLES] = worker.particle_stock(particles[0][0].recipe, sum(n for _, n in particles))
        if particles or any(self.locations.keys().isdisjoint(j.recipe.buildings) for j in jobs):
            accepted, jobs = plan_orders(orders, stock, kiln=kiln, buildings=self.locations.keys())
        if not jobs:
            self.finish()
        return accepted, jobs

    def finish(self):
        self._close()
        self.task.send_key("esc", after_sleep=0.25)
        self.task.ui_ensure(page_home)

    def run(self, jobs, stock):
        pending = list(jobs)
        available = Counter(stock)
        active = {}
        due = {}
        for _ in self.task.loop(24 * 3600, yield_frame=False):
            if not pending and not active:
                self.finish()
                return
            idle = self.locations.keys() - active.keys()
            # Keep flexible recipes off the only building that can start a specialized one.
            choices = [
                (j, [b for b in j.recipe.buildings if b in idle])
                for j in pending
                if j.available(available) and idle.intersection(j.recipe.buildings)
            ]
            if choices:
                job, buildings = min(choices, key=lambda pair: (len(pair[1]), -pair[0].seconds))
                building = min(buildings, key=lambda b: (sum(b in bs for _, bs in choices), b))
                worker = self._open(building)
                running = worker.enqueue(replace(job, quantity=job.available(available)))
                if running is None:
                    # A full building is unavailable. Never decode or wait on its old queue.
                    self._close()
                    self.locations[building].pop(0)
                    if not self.locations[building]:
                        del self.locations[building]
                    continue
                active[building] = running
                due[building] = running.started + max(1, running.batch.seconds * 0.5)
                count = running.batch.quantity
                for key, cost in job.inputs:
                    available[key] -= cost * count
                pending.remove(job)
                if job.quantity > count:
                    pending.append(replace(job, quantity=job.quantity - count))
                continue
            if not active:
                self.task.log_warning(f"No free building for the remaining order batches: {pending}")
                self.finish()
                return
            building = min(due, key=due.__getitem__)
            self.task.sleep(max(0, due[building] - self.task.active_time()))
            running = active[building]
            remaining = self._open(building).collect(running)
            if remaining:
                # Estimate this batch's actual worker speed from its progress.
                now = self.task.active_time()
                made = running.batch.quantity - remaining
                delay = (now - running.started) * remaining / made if made else 15
                due[building] = now + max(1, min(delay, running.batch.seconds))
                continue
            batch = running.batch
            available[batch.item] += batch.recipe.products[0].count * batch.quantity
            del active[building], due[building]
