"""Starter regex presets: the twelve searches a fresh install begins with, grouped by profile and slot.

``STARTERS`` feed ``core.regex.PresetStore`` (seeded once, by migration "regex" v2); each entry is
``(profile, slot name, builder model dict)``.  Option ids are the ids in ``data/regex/<builder>.json``
(Campaign / Vendor) or the modifier text template from ``core.gamedata`` (Waystone / Tablet / Relic).

``PROFILES`` and ``GROUPS`` are the legacy four-field starter table of the old ``multitool.py``
builder.  They stay importable (the shell still imports them) and ``PROFILES`` tells the migration
which slot a legacy "Profile / Slot" preset row belongs to.
"""

STARTERS = (
    ("Campaign", "Act I", {"builder": "Campaign", "include": ["movement_speed", "max_life"],
                           "values": {"movement_speed": 10}}),
    ("Campaign", "Act II", {"builder": "Campaign", "include": ["movement_speed", "fire_res", "cold_res"],
                            "values": {"movement_speed": 10}}),
    ("Campaign", "Act III", {"builder": "Campaign", "include": ["movement_speed", "lightning_res", "max_life"],
                             "values": {"movement_speed": 15}}),
    ("Campaign", "Act IV", {"builder": "Campaign", "include": ["movement_speed", "chaos_res", "max_life"],
                            "values": {"movement_speed": 20}}),
    ("Campaign", "Vendor Regex", {"builder": "Vendor", "include": ["movement_speed", "rarity"],
                                  "values": {"movement_speed": 20}}),
    ("General", "Vendor boots", {"builder": "Vendor", "include": ["movement_speed"], "values": {"movement_speed": 25},
                                 "filters": {"class": ["boots"]}}),
    ("General", "Vendor resistances", {"builder": "Vendor", "include": ["fire_res", "cold_res", "lightning_res"]}),
    ("General", "Waystone rewards", {"builder": "Waystone", "include": [
        "#% increased Rarity of Items found in this Area", "#% increased Quantity of Items found in this Area",
        "#% increased Pack size"]}),
    ("General", "Tablet rewards", {"builder": "Tablet", "include": [
        "#% increased Quantity of Items found in Map", "#% increased Pack Size in Map"]}),
    ("General", "Trial relics", {"builder": "Relic", "include": ["+#% to Honour Resistance", "#% increased maximum Honour"]}),
    ("Mercenary Campaign (Grenade)", "Vendor", {"builder": "Vendor", "include": [
        "grenade", "grenade_cooldown", "projectile_skills"]}),
    ("Ritual Tablets", "Ritual", {"builder": "Tablet", "filters": {"type": ["ritual"]}, "include": [
        "Monsters Sacrificed at Ritual Altars in Map grant #% increased Tribute",
        "Ritual Favours in Map have #% increased chance to be Omens"]}),
)

# ---- legacy (old multitool.py build_editor) ------------------------------------------------------
PROFILES = {
    "Campaign": {
        "Act I": ("Campaign", "movement speed\nmaximum life"),
        "Act II": ("Campaign", "movement speed\nfire resistance\ncold resistance"),
        "Act III": ("Campaign", "movement speed\nlightning resistance\nmaximum life"),
        "Act IV": ("Campaign", "movement speed\nchaos resistance\nmaximum life"),
        "Vendor Regex": ("Vendor", "movement speed\nrarity of items"),
    },
    "General": {
        "Vendor boots": ("Vendor", "movement speed"),
        "Vendor resistances": ("Vendor", "fire resistance\ncold resistance\nlightning resistance"),
        "Waystone rewards": ("Waystone", "quantity of items\nrarity of items"),
        "Tablet rewards": ("Tablet", "quantity of items\npack size"),
        "Trial relics": ("Relic", "honour resistance\nmaximum honour"),
    },
    "Mercenary Campaign (Grenade)": {"Vendor": ("Vendor", "grenade skills\nprojectile skills")},
    "Ritual Tablets": {"Ritual": ("Tablet", "ritual\ntribute")},
}
GROUPS = {
    "Movement speed": ["movement speed", "10% increased movement speed", "15% increased movement speed", "20% increased movement speed", "25% increased movement speed", "30% increased movement speed"],
    "Resistances": ["fire resistance", "cold resistance", "lightning resistance", "chaos resistance"],
    "Good mods": ["physical damage", "elemental damage", "spell damage", "attack speed", "cast speed", "maximum life", "rarity of items", "maximum mana", "spirit"],
    "Waystone modifiers": ["quantity of items", "rarity of items", "pack size", "extra damage", "elemental weakness"],
    "Tablet modifiers": ["ritual", "tribute", "expedition", "breach", "delirium", "quantity of items", "pack size"],
    "Relic properties": ["honour resistance", "maximum honour", "sacred water", "merchant"],
    "Item class": ["boots", "rings", "amulets", "crossbows", "wands", "staves", "shields"],
}

LEGACY_SLOT_NAMES = {profile: tuple(slots) for profile, slots in PROFILES.items()}
