"""Print matching ASURA trades from a read-only Conan Exiles snapshot."""

import argparse
from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import re
import sqlite3
import struct
import sys

import asura_trade_test as trade


ITEM_NAMES = {
    "jailorsKey": "Ключ тюремщика", "skeletonKey": "Ключ от всех дверей",
    "sanctumKey": "Ключ от святилища", "rustedKey": "Ржавый ключ",
    "razmaKey": "Ключ в покои Размы", "powerFragment": "Осколок силы",
    "trapezohedron": "Сияющий трапецоэдр", "pearl": "Жемчужина",
    "championStar": "Звезда заступника", "shadebloom": "Тенецвет",
    "kinscourgeHeart": "Сердце Душегуба", "tears": "Слёзы двух народов",
    "rareGemstone": "Редкий самоцвет", "triumvirateStaff": "Посох Триумвирата",
    "redMotherBreath": "Последний вздох Красной Матери", "migoEgg": "Яйцо Ми-го",
    "greaterBear": "Крупный медведь", "greaterWolf": "Крупный волк",
    "greaterElephant": "Крупный допотопный слон", "greaterSabretooth": "Крупный саблезубый тигр",
    "witchQueenMask": "Маска Королевы-ведьмы", "giantKingsDiadem": "Диадема королей великанов",
    "nemedian": "Немедийский шлем", "nightStalker": "Маска ночного охотника",
    "warDancer": "Нагрудник боевого танцора", "silkPants": "Штаны из тонкого шёлка",
    "silkShirt": "Рубашка из тонкого шёлка", "scorpionHelm": "Шлем скорпиона",
    "scorpionHarness": "Перевязь скорпиона", "commanderHelm": "Шлем командира",
    "commanderChest": "Нагрудник командира", "bruteHelm": "Шлем громилы",
    "bruteGauntlets": "Рукавицы громилы", "verminBoots": "Сапоги из шкурок",
    "verminPants": "Штаны из шкурок", "anvilKeeperSet": "Комплект Хранителя наковальни",
}


def inventory(db, chest_id):
    return db.execute(
        """SELECT item_id, template_id, data FROM item_inventory
           WHERE owner_id = ? AND inv_type = 4 ORDER BY item_id""",
        (chest_id,),
    ).fetchall()


def report_rule(label, requirements, reward, currency="бронзовых монет"):
    if not any(found for _, found, _ in requirements):
        return False
    batches = min(found // cost for _, found, cost in requirements)
    held = ", ".join(f"{items}: {found}/{cost}" for items, found, cost in requirements)
    rate = " + ".join(str(cost) for _, _, cost in requirements)
    print(f"  {label} [{held}] | курс {rate} → {reward} {currency}")
    print(f"    По количеству: {batches} обменов → {batches * reward} {currency}")
    return True


def report_chest(rows):
    counts = Counter()
    weapons, shields, followers = [], [], []
    crafters = defaultdict(list)
    configured_ids = {
        item_id for rule in trade.RULES["itemRules"].values()
        for requirement in rule["requirements"] for item_id in requirement["ids"]
    }
    found = False
    for row in rows:
        item_id = row["template_id"]
        if item_id == trade.OBSIDIAN or item_id in configured_ids:
            try:
                count = (
                    trade.decode_item(row, trade.COST)[-1] if item_id == trade.OBSIDIAN
                    else trade.item_quantity(row["data"], item_id)[0]
                )
                counts[item_id] += count
            except (ValueError, struct.error) as error:
                print(f"  Не удалось прочитать ID {item_id}, слот {row['item_id']}: {error}")
                found = True
        if item_id in trade.LEGENDARY_WEAPONS:
            weapons.append(item_id)
        elif item_id in trade.LEGENDARY_SHIELDS:
            shields.append(item_id)
        elif item_id == 0 and b"/Script/ConanSandbox.ThrallItem\0" in row["data"]:
            key = re.search(rb"SpawnDataTable_([A-Za-z0-9_]+)_Name\x00", row["data"])
            if key and key[1] in trade.T4_THRALLS:
                follower = (row["item_id"], key[1].decode("ascii"))
                followers.append(follower)
                job = trade.T4_THRALLS[key[1]]
                if job is not None:
                    crafters[job].append(follower)

    def breakdown(items):
        return ", ".join(f"{item} ×{count}" for item, count in sorted(Counter(items).items()))

    found |= report_rule(
        "Обсидиан", [(str(trade.OBSIDIAN), counts[trade.OBSIDIAN], trade.COST)],
        trade.REWARD, "старого элдариума",
    )
    found |= report_rule("Легендарное оружие", [(breakdown(weapons), len(weapons), 10)], 10)
    found |= report_rule("Легендарные щиты", [(breakdown(shields), len(shields), 20)], 10)

    reserved = set()
    for job, items in sorted(crafters.items()):
        found |= report_rule(
            f"Ремесленники Т4 ({job})", [(breakdown(key for _, key in items), len(items), 5)], 10,
        )
        reserved.update(slot for slot, _ in items[:len(items) // 5 * 5])
    remaining = [key for slot, key in followers if slot not in reserved]
    found |= report_rule("Рабы Т4 после обменов по профессиям", [(breakdown(remaining), len(remaining), 10)], 10)

    for name, rule in trade.RULES["itemRules"].items():
        requirements = [
            (
                " или ".join(str(item_id) for item_id in requirement["ids"]),
                sum(counts[item_id] for item_id in requirement["ids"]),
                requirement["quantity"],
            )
            for requirement in rule["requirements"]
        ]
        found |= report_rule(ITEM_NAMES.get(name, name), requirements, rule["coins"])
    if not found:
        print("  Предметов, подходящих под настроенные правила, нет.")


def report(db):
    rows = db.execute(
        """SELECT DISTINCT p.object_id, p.value, a.class AS actor_class, b.owner_id,
                  c.char_name, g.name AS clan, leader.char_name AS clan_leader
           FROM properties p JOIN actor_position a ON a.id = p.object_id
           LEFT JOIN buildings b ON b.object_id = p.object_id
           LEFT JOIN characters c ON c.id = b.owner_id
           LEFT JOIN guilds g ON g.guildId = b.owner_id
           LEFT JOIN characters leader ON leader.id = g.owner
           WHERE p.name GLOB '*.m_BuildableName'
           ORDER BY p.object_id"""
    )
    controls, chests = set(), []
    for row in rows:
        if "chest" not in row["actor_class"].rsplit(".", 1)[-1].lower():
            continue
        name = row["value"][45:].removesuffix(b"\0").decode("latin1")
        if name.lower() == "control":
            controls.add(row["object_id"])
        elif name.lower() == "trade":
            chests.append((name, row))

    print(f"Сундуков trade: {len(chests)} | сундуков control: {len(controls)}")
    if len(controls) != 1 and chests:
        print("Для рабочего обмена нужен ровно один сундук control.")
    elif controls:
        templates = {row["template_id"] for row in inventory(db, next(iter(controls)))}
        for template, label in ((trade.BRONZE_COIN, "бронзовая монета"), (trade.ELDARIUM, "старый элдариум")):
            if template not in templates:
                print(f"В control отсутствует шаблон награды: {label} (ID {template}).")
    print("Расчёт по количеству и настроенным курсам. Свободные слоты и формат награды не проверяются.")

    for name, row in chests:
        owner = f"владелец не определён (ID {row['owner_id']})"
        if row["clan"] and row["char_name"]:
            owner = f"ID {row['owner_id']} совпадает у клана «{row['clan']}» и персонажа «{row['char_name']}»"
        elif row["clan"]:
            owner = f"клан «{row['clan']}»"
            if row["clan_leader"]:
                owner += f", глава «{row['clan_leader']}»"
        elif row["char_name"]:
            owner = f"персонаж «{row['char_name']}»"
        print(f"\n{name} #{row['object_id']} | {owner}")
        report_chest(inventory(db, row["object_id"]))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("snapshot", type=Path, help="Local snapshot of the Conan Exiles database")
    path = parser.parse_args().snapshot.resolve(strict=True)
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        report(db)


if __name__ == "__main__":
    sys.stdout.reconfigure(errors="backslashreplace")
    try:
        main()
    except (OSError, sqlite3.Error, ValueError) as error:
        raise SystemExit(f"Ошибка: {error}") from error
