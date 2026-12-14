"""Run planned batches with the shared production controls, without inspecting old jobs."""

from dataclasses import dataclass, replace

from src.data.feature_list import FeatureList
from src.data.home_orders import BACKPACK_ITEMS
from src.image.home_inventory import reference_frame
from src.image.home_recipes import _detail_area, _score
from src.tasks.home_orders.interface import OrderReadError, material_choice_info, ratio
from src.tasks.home_orders.inventory import recognize
from src.tasks.home_orders.planner import PARTICLES, Batch
from src.tasks.home_production.buildings import QUEUE_SLOT_CENTERS, ProductionBuildingTask
from src.tasks.onetime.home_mill_task import HomeMillTask


@dataclass(frozen=True, slots=True)
class Running:
    batch: Batch
    slot: int
    started: float


class OrderWorkshop(ProductionBuildingTask):
    scroll_cursor_delay = 0.06
    once_sleep_time = 0.45

    def _picker(self):
        self.click(0.676, 0.334, after_sleep=0.2)
        return self._wait_view(material_choice_info, "material picker")

    def _select(self, x, recipe):
        self.click(x / 1920, 420 / 1080, after_sleep=0.12)
        self._wait_view(
            lambda f: material_choice_info(f) and HomeMillTask._slot_selected(reference_frame(f), x, 490),
            "selected ingredient",
        )
        self.click(0.729, 0.694, after_sleep=0.15)
        self._wait_view(lambda f: self._on_recipe(f, recipe), recipe.name)

    @staticmethod
    def _wood_matches(frame, item):
        return _score(_detail_area(frame, (1298, 361, 66)), BACKPACK_ITEMS[item].icon) > 0.65

    def _choose_wood(self, frame, job):
        item = job.inputs[0][0]
        if self._wood_matches(frame, item):
            return
        picker = self._picker()
        for x in (879, 1027):
            if _score(_detail_area(picker, (x, 420, 102)), BACKPACK_ITEMS[item].icon) >= 0.7:
                self._select(x, job.recipe)
                return
        raise OrderReadError(f"Wood option not found: {item}")

    def _particle_page(self, frame, columns):
        image = reference_frame(frame)
        amounts = recognize(self, [image[477:502, x - 51 : x + 51] for x in columns])
        result = []
        for x, text in zip(columns, amounts, strict=True):
            pair = ratio(text)
            if not pair or not pair[0].isdecimal() or pair[1] != 1:
                raise OrderReadError(f"Unreadable particle count: {text!r}")
            result.append((int(pair[0]), x))
        return result

    def _particle_options(self, required):
        frame = self._picker()
        first = self._particle_page(frame, (625, 772, 920, 1068, 1215))
        if max(first)[0] >= required:
            return first, []
        # Wheel events don't move this horizontal list. One column overlaps.
        self.swipe(
            round(0.626 * self.width),
            round(0.407 * self.height),
            round(0.274 * self.width),
            round(0.407 * self.height),
            450,
        )
        self.sleep(0.4)
        last = self._particle_page(self._wait_view(material_choice_info, "last particles"), (692, 840, 987, 1134, 1282))
        if first[-1][0] != last[0][0]:
            raise OrderReadError("Particle list did not reach its end")
        return first, last[1:]

    def particle_stock(self, recipe, required):
        self._open_recipe(self._next_production_frame(), recipe)
        first, last = self._particle_options(required)
        self.click(0.822, 0.264, after_sleep=0.15)
        self._wait_view(lambda f: self._on_recipe(f, recipe), recipe.name)
        return sum(q for q, _ in first + last)

    def _choose_particles(self, job):
        first, last = self._particle_options(job.quantity)
        quantity, x = max(first + last)
        if last and (quantity, x) in first:
            self.click(0.822, 0.264, after_sleep=0.2)
            self._wait_view(lambda f: self._on_recipe(f, job.recipe), job.recipe.name)
            self._picker()
        if not quantity:
            raise OrderReadError("No elemental particles left")
        self._select(x, job.recipe)
        return min(job.quantity, quantity)

    def enqueue(self, job: Batch) -> Running | None:
        """Touch only a free slot. A failed confirmation never retries the start click."""
        frame, free = self._wait_queue("free production slots")
        if not free:
            return None
        slot = self.QUEUE_CAPACITY - free
        frame = self._open_recipe(frame, job.recipe)
        wood = len(job.recipe.ingredients[0].options) > 1
        quantity = job.quantity
        if wood:
            self._choose_wood(frame, job)
        elif any(key == PARTICLES for key, _ in job.inputs):
            quantity = self._choose_particles(job)

        def verify(current):
            return self._on_recipe(current, job.recipe) and (not wood or self._wood_matches(current, job.inputs[0][0]))

        def confirm(actual):
            self._wait_queue(
                "new order batch",
                lambda current, n: n == free - 1 and self._new_slot_quantity(current, slot) == actual,
            )

        actual = self._enqueue_batch(
            quantity,
            verify=verify,
            queue_ready=lambda current: self._count_idle_slots(current) == free,
            before_start=lambda _: None,
            after_start=confirm,
            direct=True,
        )
        if not actual:
            raise OrderReadError(f"Insufficient ingredients for {job.recipe.name}")
        self.log_info(f"Queued {self.building}: {job.recipe.name} × {actual}")
        return Running(replace(job, quantity=actual), slot, self.active_time())

    def collect(self, running: Running) -> int:
        """Return remaining runs. Only collect a fully completed, verified slot."""
        index = running.slot
        y = QUEUE_SLOT_CENTERS[index]
        total = running.batch.quantity
        free = self.QUEUE_CAPACITY - index - 1
        area = self.box_of_screen(0.210, y - 0.05, 0.248, y + 0.04)
        clicked = False
        retry_at = 0
        for frame in self.loop(8, raise_if_time_out=False):
            if frame is None or not self._on_building(frame):
                continue
            slots = self._count_idle_slots(frame)
            if clicked and slots == free + 1:
                self._wait_queue("order batch collected", lambda _frame, n: n == free + 1)
                return 0
            if self.active_time() < retry_at:
                self.sleep(0.08)
                continue
            value = ratio(self._text(frame, (0.150, y - 0.016, 0.208, y + 0.018)))
            basket = self.find_one(FeatureList.home_hatch_collect, box=area, frame=frame)
            if not value or value[1] != total or not value[0].isdecimal():
                if not basket or self._new_slot_quantity(frame, index) != total:
                    continue
                done = total
            else:
                done = int(value[0])
            if done < total:
                return total - done
            if done == total and basket:
                if slots != free:
                    raise OrderReadError("Order queue changed before collection")
                # A short job can finish while the book is still animating. Its product
                # is a larger claim target than the basket next to the cancel control.
                self.click(0.132, y + 0.012, after_sleep=0.18)
                clicked = True
                retry_at = self.active_time() + 1.2
        raise OrderReadError(f"Cannot confirm order batch in {self.building} slot {index + 1}")
