"""家园表的 ID 索引、本地化名称和通用奖励格式。"""

from functools import cached_property

from tools.game_assets import TableArchive


def parts(value):
    return [tuple(map(int, part.split("#"))) for part in str(value).split("|") if part]


def ids(value):
    return [int(part) for part in str(value).split("|") if part]


class HomeTables:
    """同一次提取共用一套本地化表和按需建立的索引。"""

    def __init__(self, archive: TableArchive, lang: str):
        self.archive = archive
        self.lang = lang
        self.indexes = {}

    @cached_property
    def reward_tables(self):
        return {r["id"]: r["tableName"] for r in self.rows("reward_type")}

    def rows(self, table):
        return self.archive.get_table(table).rows

    def row(self, table, ident):
        if table not in self.indexes:
            self.indexes[table] = {r["id"]: r for r in self.rows(table)}
        return self.indexes[table][ident]

    def name(self, table, ident):
        row = self.row(table, ident)
        value = self.archive.get_localized_field(
            self.archive.get_table(table), self.archive.get_lang_map(table, self.lang), row, "name"
        )
        if not value:
            raise ValueError(f"缺少名称 {table}/{ident} ({self.lang})")
        return value

    def item(self, kind, ident, count):
        table = self.reward_tables[kind]
        if table == "accessory_customed":
            name = self.name("accessory", self.row(table, ident)["accessoryId"])
        else:
            name = self.name(table, ident)
        return {"type": kind, "id": ident, "name": name, "count": count}

    def items(self, encoded):
        return [self.item(*part) for part in parts(encoded)]
