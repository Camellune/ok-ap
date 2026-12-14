"""Export order demands and backpack identities from the same release as the recipes."""

import argparse
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools.extract_recipes import (
    DEFAULT_OUTPUT,
    ITEMS,
    HomeTextures,
    RecipeCatalog,
    _managed_files,
    _order_icons,
    _parts,
)
from tools.game_cdn import GameResources, add_cdn_arguments


def extract_orders(resources: GameResources, home: Path):
    data = json.loads((home / "recipes/recipes.json").read_text(encoding="utf-8"))
    if (data["server"], data["version"]) != (resources.server, resources.version):
        raise ValueError("先用同版本资源更新家园配方")
    catalog = RecipeCatalog(resources.archive, data["language"])
    orders = {}
    common = {row["itemId"] for row in catalog.rows("home_exchange_item") if row["type"] == 3}
    # Include seeds and wild ingredients even when they cannot be sold.
    # Stronger herbs also share artwork with their ordinary counterparts.
    common.update(row["id"] for row in catalog.rows("common_item") if row["subType"] in (33, 203))
    for row in catalog.rows("home_exchange_order"):
        needs = _parts(row["orderNeedMaterials"])
        if not needs or any(t != 3 or qty <= 0 for t, _, qty in needs):
            raise ValueError(row)
        orders[row["orderID"]] = [row["orderLevel"], [[i, n] for _, i, n in needs]]
        common.update(i for _, i, _ in needs)

    for recipe in data["recipes"]:
        common.update(product["id"] for product in recipe["outputs"] if product["type"] == 3)
        for slot in recipe["ingredients"]:
            common.update(opt["id"] for opt in slot.get("options", [slot]) if opt["type"] == 3)

    buildings = json.loads((home / "buildings/buildings.json").read_text(encoding="utf-8"))
    if (buildings["server"], buildings["version"]) != (resources.server, resources.version):
        raise ValueError("先用同版本资源更新家园建筑")
    shared = _managed_files(data["recipes"], buildings["buildings"])
    previous = _order_icons(home)
    items = {}
    out = home / "orders"
    source = HomeTextures(resources)
    out.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=out) as tmp:
        stage = Path(tmp)
        for ident in sorted(common):
            row = catalog.row("common_item", ident)
            if not row["bagType"]:
                continue
            name = Path(row["icon"]).with_suffix(".webp").name
            # Reuse textures already validated by the recipe export of this release.
            if ITEMS / name not in shared or not (home / ITEMS / name).is_file():
                name = source.item(row["icon"], stage)
            items[ident] = {
                "name": catalog.name("common_item", ident),
                "tab": row["subType"],
                "grade": row["itemGrade"],
                "rarity": row["rarity"],
                "icon": name,
            }
        index = {
            "server": resources.server,
            "version": resources.version,
            "orders": orders,
            "items": items,
            "seconds": {r["id"]: r["time"] for r in catalog.rows("products") if r["rewardId"]},
        }
        if not orders or any(i not in items for _, needs in orders.values() for i, _ in needs):
            raise ValueError("家园订单的背包物品不完整")
        filename = "orders.json"
        (stage / filename).write_text(
            json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n"
        )
        (home / ITEMS).mkdir(exist_ok=True)
        for file in stage.glob("*.webp"):
            file.replace(home / ITEMS / file.name)
        (stage / filename).replace(out / filename)
        current = {ITEMS / row["icon"] for row in items.values()}
        for obsolete in previous - current - shared:
            (home / obsolete).unlink(missing_ok=True)
    print(f"{len(orders)} 条订单，{len(items)} 种背包物品")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    add_cdn_arguments(parser)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    game = GameResources.from_args(args)
    extract_orders(game, args.output or (DEFAULT_OUTPUT if args.server == "cn" else game.directory / "home"))
