"""Recover both real return points for an item received twice."""

# A file invocation uses this checkout, just like the module entry point.
if not __package__:
    import sys
    from pathlib import Path

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pathlib import Path
from drill_dispatch.codec import read_json
from drill_dispatch.inspector import query_service

runtime = Path("drill_dispatch/runtime")
cabinet = runtime / "prod/vault-main"
actions = query_service(str(runtime), "prod", "vault-main")["actions"]
item_steps = []
for action in actions:
    path = cabinet / "receipts" / f"{action['seq']:06d}-{action['kind']}.json"
    receipt = read_json(str(path))
    if receipt["item_id"] == "ITEM-A":
        item_steps.append((receipt["kind"], receipt["seq"]))
assert item_steps == [("take", 1), ("return", 3), ("take", 4), ("return", 5)]
print("ITEM-A has two distinct formal take/return cycles, ending at receipts 3 and 5.")
