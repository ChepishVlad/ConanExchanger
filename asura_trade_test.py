"""Test independent ASURA chest exchanges on a local Conan Exiles save."""
import argparse
import json
from pathlib import Path
import re
import shutil
import sqlite3
import struct
import tempfile
from contextlib import closing

OBSIDIAN = 11064
ELDARIUM = 11499
COST = 1000
REWARD = 100
BRONZE_COIN = 11020
RULES = json.loads(Path(__file__).with_name("asura_trade_rules.json").read_text(encoding="utf-8"))
LEGENDARY_WEAPONS = set(RULES["legendaryWeapons"])
LEGENDARY_SHIELDS = set(RULES["legendaryShields"])
T4_THRALLS = {key.encode("ascii"): job for key, job in RULES["t4Thralls"].items()}


def decode_item(row, max_stack):
    data = bytearray(row["data"])
    identity = re.search(rb"GameItem_\d+\x00", data)
    if identity is None or len(data) < identity.end() + 17:
        raise ValueError("Unknown item format")
    template = struct.unpack_from("<I", data, identity.end() + 1)[0]
    offset = identity.end() + 13
    quantity = struct.unpack_from("<I", data, offset)[0]
    if template != row["template_id"] or not 1 <= quantity <= max_stack:
        raise ValueError("Unexpected item template or stack quantity")
    return data, identity, offset, quantity


def exchange(db):
    chest_ids = {"trade": [], "control": []}
    for row in db.execute(
        """SELECT DISTINCT p.object_id, p.value, a.class AS actor_class
           FROM properties p JOIN actor_position a ON a.id = p.object_id
           WHERE p.name GLOB '*.m_BuildableName'
           ORDER BY p.object_id"""
    ):
        class_name = row["actor_class"].rsplit(".", 1)[-1]
        if "chest" not in class_name.lower():
            continue
        name = row["value"][45:].removesuffix(b"\0").decode("latin1").lower()
        if name in chest_ids:
            chest_ids[name].append(row["object_id"])
    if not chest_ids["trade"]:
        return []
    if len(chest_ids["control"]) != 1:
        raise ValueError("Expected one shared Control chest")
    control_id = chest_ids["control"][0]
    return [
        {
            **exchange_chest(db, trade_id, control_id),
            "coinExchanges": exchange_for_coins(db, trade_id, control_id)
            + exchange_configured_items(db, trade_id, control_id),
        }
        for trade_id in chest_ids["trade"]
    ]


def exchange_for_coins(db, trade_id, control_id):
    rows = db.execute(
        """SELECT item_id, template_id, data FROM item_inventory
           WHERE owner_id = ? AND inv_type = 4 ORDER BY item_id""",
        (trade_id,),
    ).fetchall()
    weapons, shields, thralls = [], [], []
    crafters = {}
    for row in rows:
        template = row["template_id"]
        if template in LEGENDARY_WEAPONS:
            weapons.append(row)
        elif template in LEGENDARY_SHIELDS:
            shields.append(row)
        elif template == 0 and b"/Script/ConanSandbox.ThrallItem\0" in row["data"]:
            key = re.search(rb"SpawnDataTable_([A-Za-z0-9_]+)_Name\x00", row["data"])
            if key and key[1] in T4_THRALLS:
                thralls.append(row)
                profession = T4_THRALLS[key[1]]
                if profession is not None:
                    crafters.setdefault(profession, []).append(row)

    groups = [("legendaryWeapon", 10, weapons), ("legendaryShield", 20, shields)]
    groups.extend((f"t4Crafter:{job}", 5, items) for job, items in sorted(crafters.items()))
    groups.append(("t4Thrall", 10, thralls))
    consumed = set()
    report = []
    for rule, cost, candidates in groups:
        eligible = [row for row in candidates if row["item_id"] not in consumed]
        for start in range(0, len(eligible) - cost + 1, cost):
            batch = eligible[start:start + cost]
            consume_for_coins(db, trade_id, control_id, batch)
            consumed.update(row["item_id"] for row in batch)
            report.append({"rule": rule, "consumed": cost, "bronzeCoins": 10})
    return report


def item_quantity(data, template_id):
    # The save stores the class path and instance name as length-prefixed strings.
    class_length = struct.unpack_from("<I", data, 36)[0]
    name_length_offset = 40 + class_length
    name_length = struct.unpack_from("<I", data, name_length_offset)[0]
    end = name_length_offset + 4 + name_length
    if data[end - 1:end + 1] != b"\0\0" or struct.unpack_from("<I", data, end + 1)[0] != template_id:
        raise ValueError(f"Unknown save format for item {template_id}")
    if data[end + 9:end + 13] == b"\x01\0\0\0":
        return struct.unpack_from("<I", data, end + 13)[0], end + 13
    return 1, None


def exchange_configured_items(db, trade_id, control_id):
    inventory = db.execute(
        """SELECT item_id, template_id, data FROM item_inventory
           WHERE owner_id = ? AND inv_type = 4 ORDER BY item_id""",
        (trade_id,),
    ).fetchall()
    report = []
    for name, rule in RULES["itemRules"].items():
        requirements = []
        for requirement in rule["requirements"]:
            stacks = [
                (row, *item_quantity(row["data"], row["template_id"]))
                for row in inventory if row["template_id"] in requirement["ids"]
            ]
            requirements.append((requirement["quantity"], stacks))
        batches = min(sum(n for _, n, _ in stacks) // cost for cost, stacks in requirements)
        if not batches:
            continue
        spent, partial = [], []
        for cost, stacks in requirements:
            remaining = batches * cost
            for row, quantity, offset in sorted(stacks, key=lambda stack: stack[1]):
                if not remaining:
                    break
                taken = min(quantity, remaining)
                remaining -= taken
                if taken == quantity:
                    spent.append(row)
                else:
                    data = bytearray(row["data"])
                    struct.pack_into("<I", data, offset, quantity - taken)
                    partial.append((data, trade_id, row["item_id"]))

        reward_total = batches * rule["coins"]
        rewards = [min(200, reward_total - offset) for offset in range(0, reward_total, 200)]
        if len(spent) < len(rewards):
            report.append({"rule": name, "skipped": "noReclaimedSlot"})
            continue
        for row, quantity in zip(spent, rewards):
            consume_for_coins(db, trade_id, control_id, [row], quantity)
        slots = [(trade_id, row["item_id"]) for row in spent[len(rewards):]]
        for table in ("item_properties", "item_inventory"):
            db.executemany(
                f"DELETE FROM {table} WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
                slots,
            )
        db.executemany(
            "UPDATE item_inventory SET data = ? WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
            partial,
        )
        report.append({"rule": name, "batches": batches, "bronzeCoins": reward_total})
    return report


def consume_for_coins(db, trade_id, control_id, batch, quantity=10):
    donor = db.execute(
        """SELECT template_id, data FROM item_inventory
           WHERE owner_id = ? AND inv_type = 4 AND template_id = ?
           ORDER BY item_id LIMIT 1""",
        (control_id, BRONZE_COIN),
    ).fetchone()
    if donor is None:
        raise ValueError("Keep a sample of Bronze Coin in Control")
    reward, identity, offset, _ = decode_item(donor, 200)
    original = re.search(rb"_(\d+)\x00", batch[0]["data"])
    if not original or len(original[1]) != len(identity[0]) - len(b"GameItem_\0"):
        raise ValueError(f"Trade {trade_id}: incompatible item identity")
    reward[identity.start():identity.end()] = b"GameItem_" + original[1] + b"\0"
    struct.pack_into("<I", reward, offset, quantity)

    slots = [(trade_id, row["item_id"]) for row in batch]
    db.executemany(
        "DELETE FROM item_properties WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
        slots,
    )
    db.executemany(
        "DELETE FROM item_inventory WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
        slots[1:],
    )
    db.execute(
        """UPDATE item_inventory SET template_id = ?, data = ?
           WHERE owner_id = ? AND inv_type = 4 AND item_id = ?""",
        (BRONZE_COIN, reward, *slots[0]),
    )


def exchange_chest(db, trade_id, control_id):
    duplicate_slot = db.execute(
        """SELECT item_id FROM item_inventory WHERE owner_id = ? AND inv_type = 4
           GROUP BY item_id HAVING count(*) > 1 LIMIT 1""",
        (trade_id,),
    ).fetchone()
    if duplicate_slot:
        raise ValueError(f"Trade {trade_id}: duplicate inventory slot")
    inventory = """SELECT item_id, template_id, data FROM item_inventory
                   WHERE owner_id = ? AND inv_type = 4 AND template_id = ?
                   ORDER BY item_id"""
    stacks = [
        (row["item_id"], *decode_item(row, COST))
        for row in db.execute(inventory, (trade_id, OBSIDIAN))
    ]
    total = sum(stack[-1] for stack in stacks)
    if total < COST:
        return {"chest": trade_id, "obsidian": total, "batches": 0}
    batches = total // COST
    for slot, *_ in stacks:
        if db.execute(
            "SELECT 1 FROM item_properties WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
            (trade_id, slot),
        ).fetchone():
            raise ValueError("Obsidian slot contains unexpected item properties")
    donor = db.execute(inventory, (control_id, ELDARIUM)).fetchone()
    if donor is None:
        raise ValueError("Keep a sample of Decaying Eldarium in Control")

    reward_template, reward_identity, reward_offset, _ = decode_item(donor, 200)
    update = """UPDATE item_inventory SET template_id = ?, data = ?
                WHERE owner_id = ? AND inv_type = 4 AND item_id = ?"""
    remaining = batches * COST
    rewards_left = batches
    for slot, data, identity, offset, quantity in stacks:
        if remaining == 0:
            break
        taken = min(quantity, remaining)
        remaining -= taken
        if taken < quantity:
            struct.pack_into("<I", data, offset, quantity - taken)
            db.execute(update, (OBSIDIAN, data, trade_id, slot))
        elif rewards_left:
            # A fully consumed stack frees a slot and supplies a unique item identity.
            if len(identity[0]) != len(reward_identity[0]):
                raise ValueError(f"Trade {trade_id}: incompatible item identity lengths")
            reward_data = bytearray(reward_template)
            reward_data[reward_identity.start():reward_identity.end()] = identity[0]
            struct.pack_into("<I", reward_data, reward_offset, REWARD)
            db.execute(update, (ELDARIUM, reward_data, trade_id, slot))
            rewards_left -= 1
        else:
            db.execute(
                "DELETE FROM item_inventory WHERE owner_id = ? AND inv_type = 4 AND item_id = ?",
                (trade_id, slot),
            )
    if remaining or rewards_left:
        raise ValueError(f"Trade {trade_id}: exchange could not be completed")
    return {
        "chest": trade_id,
        "batches": batches,
        "consumed": batches * COST,
        "awarded": batches * REWARD,
        "obsidianRemaining": total % COST,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="Local copy of the game save")
    parser.add_argument("destination", type=Path, nargs="?", help="New output file. Omit for dry run.")
    args = parser.parse_args()
    source = args.source.resolve(strict=True)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-journal")):
        raise ValueError("Close the game and use a clean copy of the save")

    with tempfile.TemporaryDirectory(prefix="asura-trade-") as directory:
        work = Path(directory) / "save.db"
        shutil.copyfile(source, work)
        with closing(sqlite3.connect(work)) as db:
            db.row_factory = sqlite3.Row
            db.execute("PRAGMA journal_mode=DELETE")
            db.execute("BEGIN IMMEDIATE")
            result = exchange(db)
            if db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
                raise ValueError("SQLite integrity check failed")
            if args.destination is None:
                db.rollback()
            else:
                db.commit()
        if args.destination is not None:
            with work.open("rb") as original, args.destination.open("xb") as output:
                shutil.copyfileobj(original, output)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except (OSError, ValueError, sqlite3.Error, struct.error) as error:
        raise SystemExit(f"Error: {error}") from error

