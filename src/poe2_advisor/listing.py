"""Convert official listing fields into an item the PoB2 clipboard parser accepts."""

import re

from .codec import InputError


def plain(text: str) -> str:
    return re.sub(r"\[([^\]|]+)(?:\|([^\]]+))?\]", lambda m: m[2] or m[1], text)


def item_text(item: dict) -> str:
    def invalid(reason):
        return InputError("item_parse_failed", reason, "Use an identified listing with complete item data.")

    if not item.get("identified") or not item.get("typeLine") or not item.get("rarity"):
        raise invalid("Item is unidentified or lacks its base or rarity.")
    lines = [f"Rarity: {item['rarity'].upper()}"]
    if item.get("name"):
        lines.append(plain(item["name"]))
    lines.append(plain(item["typeLine"]))
    if "ilvl" in item:
        lines.append(f"Item Level: {item['ilvl']}")
    for prop in item.get("properties", []):
        values = prop.get("values")
        if values:
            name = plain(prop["name"])
            value = ", ".join(plain(str(v[0])) for v in values)
            if name == "Quality":
                value = value.strip("+%")
            lines.append(f"{name}: {value}")
    sockets = item.get("sockets", [])
    if sockets:
        if any(s.get("type") != "rune" for s in sockets):
            raise invalid("Unsupported socket type.")
        lines.append("Sockets: " + " ".join("S" for _ in sockets))
        runes = ["None"] * len(sockets)
        for rune in item.get("socketedItems", []):
            ix = rune.get("socket")
            if ix is None and rune.get("frameType") == 4 and item.get("grantedSkills"):
                continue  # Granted skills are listed separately from augment sockets.
            if not isinstance(ix, int) or not 0 <= ix < len(runes) or not rune.get("baseType"):
                raise invalid("Incomplete socketed item.")
            runes[ix] = plain(rune["baseType"])
        lines.extend(f"Rune: {rune}" for rune in runes)
    for req in item.get("requirements", []):
        if req["name"] == "Level":
            lines.append(f"LevelReq: {req['values'][0][0]}")
    implicit, explicit = [], []
    flags = {
        "enchantMods": "{enchant}",
        "runeMods": "{rune}",
        "implicitMods": "",
        "explicitMods": "",
        "craftedMods": "{crafted}",
        "fracturedMods": "{fractured}",
        "desecratedMods": "{desecrated}",
        "mutatedMods": "{mutated}",
    }
    if any(k.endswith("Mods") and k not in flags and v for k, v in item.items()):
        raise invalid("Listing contains an unsupported modifier group.")
    for key, prefix in flags.items():
        dest = implicit if key in ("enchantMods", "runeMods", "implicitMods") else explicit
        for mod in item.get(key, []):
            text = mod.get("description") if isinstance(mod, dict) else mod
            if not isinstance(text, str) or not text.strip():
                raise invalid("Missing modifier description.")
            dest.extend(prefix + plain(line) for line in text.splitlines())
    for skill in item.get("grantedSkills", []):
        implicit.append(plain(f"{skill['name']}: {skill['values'][0][0]}"))
    lines += [f"Implicits: {len(implicit)}", *implicit, *explicit]
    for key in ("corrupted", "mirrored", "sanctified"):
        if item.get(key):
            lines.append(key.title())
    return "\n".join(lines)
