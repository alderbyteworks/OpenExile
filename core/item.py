"""Path of Exile 2 item-text parser (PLT-03, CFT-05 backbone).

Turns the text the game puts on the clipboard for Ctrl+C (simple) and Ctrl+Alt+C (advanced modifier
descriptions) into a :class:`ParsedItem`. GTK-free, stdlib only, no I/O.

    from core.item import parse_item, try_parse_item, is_item_text

    item = parse_item(clipboard_text)           # raises ItemParseError when the text is not an item
    item.rarity, item.base_type, item.item_level
    for mod in item.mods("explicit"):
        mod.text, mod.template, mod.values, mod.tier
    item.pdps, item.total_resistances()["total"]

Design rules (see docs/dev/item.md for the full contract):

* The raw input is preserved byte-for-byte in ``ParsedItem.raw``.
* Nothing is thrown away: a line the parser cannot place ends up in ``unknown_sections`` or
  ``unresolved_lines`` verbatim, never silently dropped.
* A value that is absent from the text is ``None``; a value the game printed as 0 is ``0``.
* Modifier order is the order of the text.
* The parser needs no game database. Where a database would be required for certainty (the base type of a
  magic item copied without Ctrl+Alt+C) it says so through ``base_type_resolved`` and offers
  ``resolve_base_type()``.
"""
from __future__ import annotations

import math
import re
from dataclasses import dataclass, field, fields
from typing import Any, Iterable, Optional, Union

__all__ = [
    "PARSER_VERSION", "ItemParseError", "ParsedItem", "Modifier", "Property", "Requirements", "ItemFlags",
    "DamageRange", "FlaskInfo", "Price", "parse_item", "try_parse_item", "is_item_text", "classify_text",
    "normalize_stat_text", "stat_key", "supported_locales", "MODIFIER_KINDS", "EXPLICIT_KINDS",
]

#: Bump the minor version when output for existing input changes shape, the patch for fixes.
PARSER_VERSION = "1.1.0"

Number = Union[int, float]

#: Every value ``Modifier.kind`` can take, in the order the game prints the groups.
MODIFIER_KINDS = ("enchant", "rune", "implicit", "skill", "explicit", "fractured", "desecrated", "crafted")
#: Kinds that occupy a prefix/suffix (or unique) slot.
EXPLICIT_KINDS = ("explicit", "fractured", "desecrated", "crafted")


class ItemParseError(ValueError):
    """The text is not a Path of Exile 2 item description."""


# --------------------------------------------------------------------------------------------------
# Localised client strings.
# Source: Exiled-Exchange-2 (MIT) renderer/public/data/<lang>/client_strings.js, which is generated from
# the game's own client string tables. Only the keys this parser needs are embedded. English is the
# verified path (golden corpus); the other languages give structural parsing (header, rarity, properties,
# requirements, flags, advanced modifier headers).
# --------------------------------------------------------------------------------------------------
_LEXICON_DATA: dict[str, dict[str, str]] = {
    'en': {
        'RARITY_NORMAL': 'Normal',
        'RARITY_MAGIC': 'Magic',
        'RARITY_RARE': 'Rare',
        'RARITY_UNIQUE': 'Unique',
        'RARITY_GEM': 'Gem',
        'RARITY_CURRENCY': 'Currency',
        'RARITY_DIVCARD': 'Divination Card',
        'RARITY_QUEST': 'Quest',
        'RARITY': 'Rarity',
        'ITEM_CLASS': 'Item Class',
        'ITEM_LEVEL': 'Item Level',
        'GEM_LEVEL': 'Level',
        'STACK_SIZE': 'Stack Size',
        'SOCKETS': 'Sockets',
        'QUALITY': 'Quality',
        'PHYSICAL_DAMAGE': 'Physical Damage',
        'ELEMENTAL_DAMAGE': 'Elemental Damage',
        'LIGHTNING_DAMAGE': 'Lightning Damage',
        'COLD_DAMAGE': 'Cold Damage',
        'FIRE_DAMAGE': 'Fire Damage',
        'CRIT_CHANCE': 'Critical Hit Chance',
        'ATTACK_SPEED': 'Attacks per Second',
        'ARMOUR': 'Armour',
        'EVASION': 'Evasion Rating',
        'ENERGY_SHIELD': 'Energy Shield',
        'RUNIC_WARD': 'Runic Ward',
        'BLOCK_CHANCE': 'Block chance',
        'CORRUPTED': 'Corrupted',
        'CANNOT_USE_ITEM': 'You cannot use this item. Its stats will be ignored',
        'AREA_LEVEL': 'Area Level',
        'MIRRORED': 'Mirrored',
        'PREFIX_MODIFIER': 'Prefix Modifier',
        'SUFFIX_MODIFIER': 'Suffix Modifier',
        'IMPLICIT_MODIFIER': 'Implicit Modifier',
        'ENCHANT_MODIFIER': 'Enhancement',
        'CORRUPTED_MODIFIER': 'Corruption Enhancement',
        'CRAFTED_MODIFIER': 'Crafted',
        'FRACTURED_MODIFIER': 'Fractured',
        'DESECRATED_MODIFIER': 'Desecrated',
        'UNSCALABLE_VALUE': '— Unscalable Value',
        'FOIL_UNIQUE': 'Foil Unique',
        'UNMODIFIABLE': 'Unmodifiable',
        'REQUIREMENTS': 'Requirements',
        'CHARM_SLOTS': 'Charm Slots',
        'BASE_SPIRIT': 'Spirit',
        'PRICE_NOTE': 'Note',
        'WAYSTONE_TIER': 'Waystone Tier',
        'TIMELESS_RADIUS': 'Radius',
        'REQUIRES': 'Requires',
        'GRANTS_SKILL': 'Grants Skill',
        'RELOAD_SPEED': 'Reload Time',
        'FRACTURED_ITEM': 'Fractured Item',
        'SANCTIFIED': 'Sanctified',
        'WAYSTONE_REVIVES': 'Revives Available',
        'WAYSTONE_PACK_SIZE': 'Pack Size',
        'WAYSTONE_MAGIC_MONSTERS': 'Magic Monsters',
        'WAYSTONE_RARE_MONSTERS': 'Rare Monsters',
        'WAYSTONE_DROP_CHANCE': 'Waystone Drop Chance',
        'WAYSTONE_RARITY': 'Item Rarity',
        'WAYSTONE_MONSTER_RARITY': 'Monster Rarity',
        'WAYSTONE_EFFECTIVENESS': 'Monster Effectiveness',
        'DOUBLE_CORRUPTED': 'Twice Corrupted',
        'UNIQUE_MODIFIER': 'Unique Modifier',
        'VAAL_UNIQUE_MODIFIER': 'Vaal Unique Modifier',
        'TRIAL_COUNT': 'Number of Trials',
        'ITEM_SUPERIOR': '^Superior (.*)$',
        'ITEM_EXCEPTIONAL': '^Exceptional (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(Tier: (?P<tier>\\d+)\\))?(?:\\s*\\(Rank: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)% Increased$',
        'REQUIRES_LINE': '^Requires: \\s*(?:Level[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Strength|Str))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Dexterity|Dex))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Intelligence|Int))?$',
        'UNIDENTIFIED': '^Unidentified(?:\\s*\\(Tier\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Desecrated Prefix',
        'VEILED_SUFFIX': 'Desecrated Suffix',
    },
    'de': {
        'RARITY_NORMAL': 'Normal',
        'RARITY_MAGIC': 'Magisch',
        'RARITY_RARE': 'Selten',
        'RARITY_UNIQUE': 'Einzigartig',
        'RARITY_GEM': 'Gemme',
        'RARITY_CURRENCY': 'Währung',
        'RARITY_DIVCARD': 'Weissagungskarte',
        'RARITY_QUEST': 'Quest',
        'RARITY': 'Seltenheit',
        'ITEM_CLASS': 'Gegenstandsklasse',
        'ITEM_LEVEL': 'Gegenstandsstufe',
        'GEM_LEVEL': 'Stufe',
        'STACK_SIZE': 'Stapelgröße',
        'SOCKETS': 'Fassungen',
        'QUALITY': 'Qualität',
        'PHYSICAL_DAMAGE': 'Physischer Schaden',
        'ELEMENTAL_DAMAGE': 'Elementarschaden',
        'LIGHTNING_DAMAGE': 'Blitzschaden',
        'COLD_DAMAGE': 'Kälteschaden',
        'FIRE_DAMAGE': 'Feuerschaden',
        'CRIT_CHANCE': 'Kritische Trefferchance',
        'ATTACK_SPEED': 'Angriffe pro Sekunde',
        'ARMOUR': 'Rüstung',
        'EVASION': 'Ausweichwert',
        'ENERGY_SHIELD': 'Energieschild',
        'RUNIC_WARD': 'Runenschutz',
        'BLOCK_CHANCE': 'Blockchance',
        'CORRUPTED': 'Verderbt',
        'CANNOT_USE_ITEM': 'Du kannst diesen Gegenstand nicht benutzen. Seine Eigenschaften werden ignoriert.',
        'AREA_LEVEL': 'Gebietsstufe',
        'MIRRORED': 'Gespiegelt',
        'PREFIX_MODIFIER': 'Präfix-Modifikator',
        'SUFFIX_MODIFIER': 'Suffix-Modifikator',
        'IMPLICIT_MODIFIER': 'Impliziter Modifikator',
        'ENCHANT_MODIFIER': 'Verstärkung',
        'CORRUPTED_MODIFIER': 'Verderbnis-Verstärkung',
        'CRAFTED_MODIFIER': 'Angefertigt',
        'FRACTURED_MODIFIER': 'Brüchig',
        'DESECRATED_MODIFIER': 'Entweiht',
        'UNSCALABLE_VALUE': '— Nicht skalierbarer Wert',
        'FOIL_UNIQUE': 'Foil-Relikt',
        'UNMODIFIABLE': 'Nicht modifizierbar',
        'REQUIREMENTS': 'Anforderungen',
        'CHARM_SLOTS': 'Phiolen-Plätze',
        'BASE_SPIRIT': 'Wille',
        'PRICE_NOTE': 'Hinweis',
        'WAYSTONE_TIER': 'Wegsteinlevel',
        'TIMELESS_RADIUS': 'Radius',
        'REQUIRES': 'Erfordert',
        'GRANTS_SKILL': 'Gewährt Fertigkeit',
        'RELOAD_SPEED': 'Nachladezeit',
        'FRACTURED_ITEM': 'Brüchiger Gegenstand',
        'SANCTIFIED': 'Geheiligt',
        'WAYSTONE_REVIVES': 'Wiederbelebungen verfügbar',
        'WAYSTONE_PACK_SIZE': 'Monstergruppengröße',
        'WAYSTONE_MAGIC_MONSTERS': 'Magische Monster',
        'WAYSTONE_RARE_MONSTERS': 'Seltene Monster',
        'WAYSTONE_DROP_CHANCE': 'Chance auf fallen gelassene Wegsteine',
        'WAYSTONE_RARITY': 'Gegenstandsseltenheit',
        'WAYSTONE_MONSTER_RARITY': 'Monsterseltenheit',
        'WAYSTONE_EFFECTIVENESS': 'Monster-Schlagkraft',
        'DOUBLE_CORRUPTED': 'Doppelt verderbt',
        'UNIQUE_MODIFIER': 'Einzigartiger Modifikator',
        'VAAL_UNIQUE_MODIFIER': 'Einzigartiger Vaal-Modifikator',
        'TRIAL_COUNT': 'Anzahl der Prüfungen',
        'ITEM_SUPERIOR': '^(.*) \\(hochwertig\\)$',
        'ITEM_EXCEPTIONAL': '^Außergewöhnliches (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(Level: (?P<tier>\\d+)\\))?(?:\\s*\\(Rang: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)% erhöht$',
        'REQUIRES_LINE': '^Erfordert: \\s*(?:Stufe[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Stärke|Str))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Geschick |Ges ))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Intelligenz|Int))?$',
        'UNIDENTIFIED': '^Nicht identifiziert(?:\\s*\\(Level\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Entweihtes Präfix',
        'VEILED_SUFFIX': 'Entweihtes Suffix',
    },
    'fr': {
        'RARITY_NORMAL': 'Normal',
        'RARITY_MAGIC': 'Magique',
        'RARITY_RARE': 'Rare',
        'RARITY_UNIQUE': 'Unique',
        'RARITY_GEM': 'Gemme',
        'RARITY_CURRENCY': 'Objet monétaire',
        'RARITY_DIVCARD': 'Carte divinatoire',
        'RARITY_QUEST': 'Quête',
        'RARITY': 'Rareté',
        'ITEM_CLASS': "Classe d'objet",
        'ITEM_LEVEL': "Niveau de l'objet",
        'GEM_LEVEL': 'Niveau',
        'STACK_SIZE': "Taille de l'ensemble",
        'SOCKETS': 'Châsses',
        'QUALITY': 'Qualité',
        'PHYSICAL_DAMAGE': 'Dégâts Physiques',
        'ELEMENTAL_DAMAGE': 'Dégâts Élémentaires',
        'LIGHTNING_DAMAGE': 'Dégâts de foudre',
        'COLD_DAMAGE': 'Dégâts de froid',
        'FIRE_DAMAGE': 'Dégâts de feu',
        'CRIT_CHANCE': 'Chances de Touche critique',
        'ATTACK_SPEED': 'Attaques par seconde',
        'ARMOUR': 'Armure',
        'EVASION': "Score d'Évasion",
        'ENERGY_SHIELD': "Bouclier d'énergie",
        'RUNIC_WARD': 'Sauvegarde runique',
        'BLOCK_CHANCE': 'Chances de Blocage',
        'CORRUPTED': 'Corrompu',
        'CANNOT_USE_ITEM': 'Vous ne pouvez pas utiliser cet objet ; ses stats sont ignorées.',
        'AREA_LEVEL': 'Niveau de la zone',
        'MIRRORED': 'Reflété',
        'PREFIX_MODIFIER': 'Préfixe : «',
        'SUFFIX_MODIFIER': 'Suffixe : «',
        'IMPLICIT_MODIFIER': 'Modificateur Implicite',
        'ENCHANT_MODIFIER': 'Amélioration',
        'CORRUPTED_MODIFIER': 'Amélioration de Corruption',
        'CRAFTED_MODIFIER': 'Artisanat',
        'FRACTURED_MODIFIER': 'Fissuré',
        'DESECRATED_MODIFIER': 'Profané',
        'UNSCALABLE_VALUE': '— Valeur fixe',
        'FOIL_UNIQUE': 'Unique en version surbrillante',
        'UNMODIFIABLE': 'Non modifiable',
        'REQUIREMENTS': 'Prérequis',
        'CHARM_SLOTS': 'Emplacements de Charmes',
        'BASE_SPIRIT': 'Esprit',
        'PRICE_NOTE': 'Commentaire',
        'WAYSTONE_TIER': 'Palier de Pierre de téléportation',
        'TIMELESS_RADIUS': 'Rayon',
        'REQUIRES': 'Prérequis',
        'GRANTS_SKILL': "Octroie l'Aptitude",
        'RELOAD_SPEED': 'Temps de rechargement',
        'FRACTURED_ITEM': 'Objet fissuré',
        'SANCTIFIED': 'Sanctifié',
        'WAYSTONE_REVIVES': 'Résurrections disponibles',
        'WAYSTONE_PACK_SIZE': 'Taille des Groupes',
        'WAYSTONE_MAGIC_MONSTERS': 'Monstres magiques',
        'WAYSTONE_RARE_MONSTERS': 'Monstres rares',
        'WAYSTONE_DROP_CHANCE': 'Chances de trouver des Pierres de téléportation',
        'WAYSTONE_RARITY': 'Rareté des objets',
        'WAYSTONE_MONSTER_RARITY': 'Rareté des Monstres',
        'WAYSTONE_EFFECTIVENESS': 'Efficacité des Monstres',
        'DOUBLE_CORRUPTED': 'Double Corruption',
        'UNIQUE_MODIFIER': "Modificateur d'Objet unique",
        'VAAL_UNIQUE_MODIFIER': 'Modificateur vaal unique',
        'TRIAL_COUNT': "Nombre d'Épreuves",
        'ITEM_SUPERIOR': '^(.*) supérieur$',
        'ITEM_EXCEPTIONAL': '^Exceptionnel (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+«(?P<name>[^»]*)»)?(?:\\s*\\(Palier : (?P<tier>\\d+)\\))?(?:\\s*\\(Rang : (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^Augmentation : (.*)%$',
        'REQUIRES_LINE': '^Prérequis : \\s*(?:Niveau[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Force|For))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Dextérité|Dex))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Intelligence|Int))?$',
        'UNIDENTIFIED': '^Non identifié(?:\\s*\\(Palier\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Préfixe profané',
        'VEILED_SUFFIX': 'Suffixe profané',
    },
    'es': {
        'RARITY_NORMAL': 'Normal',
        'RARITY_MAGIC': 'Mágico',
        'RARITY_RARE': 'Raro',
        'RARITY_UNIQUE': 'Único',
        'RARITY_GEM': 'Gema',
        'RARITY_CURRENCY': 'Objetos monetarios',
        'RARITY_DIVCARD': 'Carta de adivinación',
        'RARITY_QUEST': 'Misión',
        'RARITY': 'Rareza',
        'ITEM_CLASS': 'Clase de objeto',
        'ITEM_LEVEL': 'Nivel de objeto',
        'GEM_LEVEL': 'Nivel',
        'STACK_SIZE': 'Tamaño de la pila',
        'SOCKETS': 'Engarces',
        'QUALITY': 'Calidad',
        'PHYSICAL_DAMAGE': 'Daño físico',
        'ELEMENTAL_DAMAGE': 'Daño elemental',
        'LIGHTNING_DAMAGE': 'Daño de rayo',
        'COLD_DAMAGE': 'Daño de hielo',
        'FIRE_DAMAGE': 'Daño de fuego',
        'CRIT_CHANCE': 'Probabilidad de impacto crítico',
        'ATTACK_SPEED': 'Ataques por segundo',
        'ARMOUR': 'Armadura',
        'EVASION': 'Evasión',
        'ENERGY_SHIELD': 'Escudo de energía',
        'RUNIC_WARD': 'Barrera rúnica',
        'BLOCK_CHANCE': 'Probabilidad de bloqueo',
        'CORRUPTED': 'Corrupto',
        'CANNOT_USE_ITEM': 'No puedes usar este objeto. Sus estadísticas serán ignoradas',
        'AREA_LEVEL': 'Nivel del área',
        'MIRRORED': 'Reflejado',
        'PREFIX_MODIFIER': 'Mod. de prefijo',
        'SUFFIX_MODIFIER': 'Mod. de sufijo',
        'IMPLICIT_MODIFIER': 'Mod. implícito',
        'ENCHANT_MODIFIER': 'Mejoría',
        'CORRUPTED_MODIFIER': 'Mejoría de corrupción',
        'CRAFTED_MODIFIER': 'de fabricación',
        'FRACTURED_MODIFIER': 'fracturado',
        'DESECRATED_MODIFIER': 'profanado',
        'UNSCALABLE_VALUE': '— Valor fijo',
        'FOIL_UNIQUE': 'Único brillante',
        'UNMODIFIABLE': 'No se puede modificar',
        'REQUIREMENTS': 'Requisitos',
        'CHARM_SLOTS': 'Espacios para vial',
        'BASE_SPIRIT': 'Espíritu',
        'PRICE_NOTE': 'Nota',
        'WAYSTONE_TIER': 'Grado de la piedra guía',
        'TIMELESS_RADIUS': 'Radio',
        'REQUIRES': 'Requiere',
        'GRANTS_SKILL': 'Otorga la habilidad',
        'RELOAD_SPEED': 'Tiempo de recarga',
        'FRACTURED_ITEM': 'Objeto fracturado',
        'SANCTIFIED': 'Santificado',
        'WAYSTONE_REVIVES': 'Resurrecciones disponibles',
        'WAYSTONE_PACK_SIZE': 'Tamaño de los grupos de monstruos',
        'WAYSTONE_MAGIC_MONSTERS': 'Monstruos mágicos',
        'WAYSTONE_RARE_MONSTERS': 'Monstruos raros',
        'WAYSTONE_DROP_CHANCE': 'Probabilidad de que caigan piedras guía',
        'WAYSTONE_RARITY': 'Rareza de objetos',
        'WAYSTONE_MONSTER_RARITY': 'Rareza de los monstruos',
        'WAYSTONE_EFFECTIVENESS': 'Efectividad de los monstruos',
        'DOUBLE_CORRUPTED': 'Doblemente corrupto',
        'UNIQUE_MODIFIER': 'Mod. único',
        'VAAL_UNIQUE_MODIFIER': 'Modificador único vaal',
        'TRIAL_COUNT': 'Número de pruebas',
        'ITEM_SUPERIOR': '^(.*) Superior$',
        'ITEM_EXCEPTIONAL': '^(.*) excepcional$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)"(?:\\s*(?P<type2>[^(]+)\\s*)?)?(?:\\s*\\(Grado: (?P<tier>\\d+)\\))?(?:\\s*\\(Rango: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^Aumentado un (.*)%$',
        'REQUIRES_LINE': '^Requiere: \\s*(?:Nivel[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Fuerza|Fue))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Destreza|Des))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Inteligencia|Int))?$',
        'UNIDENTIFIED': '^Sin identificar(?:\\s*\\(Grado\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Prefijo profanado',
        'VEILED_SUFFIX': 'Sufijo profanado',
    },
    'pt': {
        'RARITY_NORMAL': 'Normal',
        'RARITY_MAGIC': 'Mágico',
        'RARITY_RARE': 'Raro',
        'RARITY_UNIQUE': 'Único',
        'RARITY_GEM': 'Gema',
        'RARITY_CURRENCY': 'Moeda',
        'RARITY_DIVCARD': 'Carta de Adivinhação',
        'RARITY_QUEST': 'Missão',
        'RARITY': 'Raridade',
        'ITEM_CLASS': 'Classe do Item',
        'ITEM_LEVEL': 'Nível do Item',
        'GEM_LEVEL': 'Nível',
        'STACK_SIZE': 'Tamanho da Pilha',
        'SOCKETS': 'Encaixes',
        'QUALITY': 'Qualidade',
        'PHYSICAL_DAMAGE': 'Dano Físico',
        'ELEMENTAL_DAMAGE': 'Dano Elemental',
        'LIGHTNING_DAMAGE': 'Dano Elétrico',
        'COLD_DAMAGE': 'Dano de Frio',
        'FIRE_DAMAGE': 'Dano de Fogo',
        'CRIT_CHANCE': 'Chance de Golpe Crítico',
        'ATTACK_SPEED': 'Ataques por Segundo',
        'ARMOUR': 'Armadura',
        'EVASION': 'Evasão',
        'ENERGY_SHIELD': 'Escudo de Energia',
        'RUNIC_WARD': 'Salvaguarda Rúnica',
        'BLOCK_CHANCE': 'Chance de Bloqueio',
        'CORRUPTED': 'Corrompido',
        'CANNOT_USE_ITEM': 'Você não pode usar este item. Os efeitos serão ignorados.',
        'AREA_LEVEL': 'Nível da Área',
        'MIRRORED': 'Espelhado',
        'PREFIX_MODIFIER': 'Modificador de Prefixo',
        'SUFFIX_MODIFIER': 'Modificador de Sufixo',
        'IMPLICIT_MODIFIER': 'Modificador Implícito',
        'ENCHANT_MODIFIER': 'Melhoria',
        'CORRUPTED_MODIFIER': 'Melhoria de Corrupção',
        'CRAFTED_MODIFIER': 'Criou',
        'FRACTURED_MODIFIER': 'Rompido',
        'DESECRATED_MODIFIER': 'Profanado',
        'UNSCALABLE_VALUE': '— Valor não escalável',
        'FOIL_UNIQUE': 'Único Metalizado',
        'UNMODIFIABLE': 'Não Modificável',
        'REQUIREMENTS': 'Requisitos',
        'CHARM_SLOTS': 'Espaços de Patuás',
        'BASE_SPIRIT': 'Espírito',
        'PRICE_NOTE': 'Nota',
        'WAYSTONE_TIER': 'Nível da Pedra-guia',
        'TIMELESS_RADIUS': 'Raio',
        'REQUIRES': 'Requer',
        'GRANTS_SKILL': 'Concede Habilidade',
        'RELOAD_SPEED': 'Tempo de Recarregamento',
        'FRACTURED_ITEM': 'Item Rompido',
        'SANCTIFIED': 'Santificado',
        'WAYSTONE_REVIVES': 'Renascimentos Disponíveis',
        'WAYSTONE_PACK_SIZE': 'Tamanho de Grupos de Monstros',
        'WAYSTONE_MAGIC_MONSTERS': 'Monstros Mágicos',
        'WAYSTONE_RARE_MONSTERS': 'Monstros Raros',
        'WAYSTONE_DROP_CHANCE': 'Chance de obtenção de Pedra-guia',
        'WAYSTONE_RARITY': 'Raridade de Itens',
        'WAYSTONE_MONSTER_RARITY': 'Raridade de Monstros',
        'WAYSTONE_EFFECTIVENESS': 'Efetividade do Monstro',
        'DOUBLE_CORRUPTED': 'Corrompido Duas Vezes',
        'UNIQUE_MODIFIER': 'Modificador Único',
        'VAAL_UNIQUE_MODIFIER': 'Modificador Único Vaal',
        'TRIAL_COUNT': 'Número de Provações',
        'ITEM_SUPERIOR': '^(.*) Superior$',
        'ITEM_EXCEPTIONAL': '^(.*) Excepcional$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(Nível: (?P<tier>\\d+)\\))?(?:\\s*\\(Ranque: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)% Aumentada$',
        'REQUIRES_LINE': '^Requer: \\s*(?:Nível[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Força|For))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Destreza|Des))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Inteligência|Int))?$',
        'UNIDENTIFIED': '^Sem Identificação(?:\\s*\\(Nível\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Prefixo Profanado',
        'VEILED_SUFFIX': 'Sufixo Profanado',
    },
    'ru': {
        'RARITY_NORMAL': 'Обычный',
        'RARITY_MAGIC': 'Волшебный',
        'RARITY_RARE': 'Редкий',
        'RARITY_UNIQUE': 'Уникальный',
        'RARITY_GEM': 'Камень',
        'RARITY_CURRENCY': 'Валюта',
        'RARITY_DIVCARD': 'Гадальная карта',
        'RARITY_QUEST': 'Задание',
        'RARITY': 'Редкость',
        'ITEM_CLASS': 'Класс предмета',
        'ITEM_LEVEL': 'Уровень предмета',
        'GEM_LEVEL': 'Уровень',
        'STACK_SIZE': 'Размер стопки',
        'SOCKETS': 'Гнезда',
        'QUALITY': 'Качество',
        'PHYSICAL_DAMAGE': 'Физический урон',
        'ELEMENTAL_DAMAGE': 'Урон от стихий',
        'LIGHTNING_DAMAGE': 'Урон от молнии',
        'COLD_DAMAGE': 'Урон от холода',
        'FIRE_DAMAGE': 'Урон от огня',
        'CRIT_CHANCE': 'Шанс крит. попадания',
        'ATTACK_SPEED': 'Атак в секунду',
        'ARMOUR': 'Броня',
        'EVASION': 'Уклонение',
        'ENERGY_SHIELD': 'Энергетический щит',
        'RUNIC_WARD': 'Рунический барьер',
        'BLOCK_CHANCE': 'Шанс блока',
        'CORRUPTED': 'Осквернено',
        'CANNOT_USE_ITEM': 'Вы не можете использовать этот предмет, его параметры не будут учтены',
        'AREA_LEVEL': 'Уровень области',
        'MIRRORED': 'Отражено',
        'PREFIX_MODIFIER': 'Префикс',
        'SUFFIX_MODIFIER': 'Суффикс',
        'IMPLICIT_MODIFIER': 'Собственное свойство',
        'ENCHANT_MODIFIER': 'Улучшение',
        'CORRUPTED_MODIFIER': 'Улучшение от осквернения',
        'CRAFTED_MODIFIER': 'Ремесленное',
        'FRACTURED_MODIFIER': 'Расколотое',
        'DESECRATED_MODIFIER': 'Очернённое',
        'UNSCALABLE_VALUE': '— Неизменяемое значение',
        'FOIL_UNIQUE': 'Особый уникальный предмет',
        'UNMODIFIABLE': 'Неизменяемый',
        'REQUIREMENTS': 'Требования',
        'CHARM_SLOTS': 'Ячейки оберегов',
        'BASE_SPIRIT': 'Дух',
        'PRICE_NOTE': 'Примечание',
        'WAYSTONE_TIER': 'Уровень путевого камня',
        'TIMELESS_RADIUS': 'Радиус',
        'REQUIRES': 'Требуется',
        'GRANTS_SKILL': 'Дарует умение',
        'RELOAD_SPEED': 'Время перезарядки',
        'FRACTURED_ITEM': 'Расколотый предмет',
        'SANCTIFIED': 'Освящено',
        'WAYSTONE_REVIVES': 'Доступно возрождений',
        'WAYSTONE_PACK_SIZE': 'Размер групп монстров',
        'WAYSTONE_MAGIC_MONSTERS': 'Волшебные монстры',
        'WAYSTONE_RARE_MONSTERS': 'Редкие монстры',
        'WAYSTONE_DROP_CHANCE': 'Шанс выпадения путевого камня',
        'WAYSTONE_RARITY': 'Редкость предметов',
        'WAYSTONE_MONSTER_RARITY': 'Редкость монстров',
        'WAYSTONE_EFFECTIVENESS': 'Эффективность монстров',
        'DOUBLE_CORRUPTED': 'Дважды осквернено',
        'UNIQUE_MODIFIER': 'Уникальное свойство',
        'VAAL_UNIQUE_MODIFIER': 'Уникальное свойство ваал',
        'TRIAL_COUNT': 'Число испытаний',
        'ITEM_SUPERIOR': '^(.*) высокого качества$',
        'ITEM_EXCEPTIONAL': '^Образцовое (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(Уровень: (?P<tier>\\d+)\\))?(?:\\s*\\(Ранг: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)% увеличение$',
        'REQUIRES_LINE': '^Требуется: \\s*(?:Уровень[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(Сила|Сила))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(Ловкость|Ловк))?\\D*(?:(?P<int>\\d+)[^\\d,]*(Интеллект|Инт))?$',
        'UNIDENTIFIED': '^Неопознано(?:\\s*\\(Ранг\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': 'Очернённый префикс',
        'VEILED_SUFFIX': 'Очернённый суффикс',
    },
    'ko': {
        'RARITY_NORMAL': '일반',
        'RARITY_MAGIC': '마법',
        'RARITY_RARE': '희귀',
        'RARITY_UNIQUE': '고유',
        'RARITY_GEM': '젬',
        'RARITY_CURRENCY': '화폐',
        'RARITY_DIVCARD': '점술 카드',
        'RARITY_QUEST': '퀘스트',
        'RARITY': '아이템 희귀도',
        'ITEM_CLASS': '아이템 종류',
        'ITEM_LEVEL': '아이템 레벨',
        'GEM_LEVEL': '레벨',
        'STACK_SIZE': '중첩 개수',
        'SOCKETS': '홈',
        'QUALITY': '퀄리티',
        'PHYSICAL_DAMAGE': '물리 피해',
        'ELEMENTAL_DAMAGE': '원소 피해',
        'LIGHTNING_DAMAGE': '번개 피해',
        'COLD_DAMAGE': '냉기 피해',
        'FIRE_DAMAGE': '화염 피해',
        'CRIT_CHANCE': '치명타 명중 확률',
        'ATTACK_SPEED': '초당 공격 횟수',
        'ARMOUR': '방어도',
        'EVASION': '회피',
        'ENERGY_SHIELD': '에너지 보호막',
        'RUNIC_WARD': '룬 수호',
        'BLOCK_CHANCE': '막기 확률',
        'CORRUPTED': '타락',
        'CANNOT_USE_ITEM': '아이템 착용 불가. 아이템 효과 미적용',
        'AREA_LEVEL': '지역 레벨',
        'MIRRORED': '복제',
        'PREFIX_MODIFIER': '접두어 속성 부여',
        'SUFFIX_MODIFIER': '접미어 속성 부여',
        'IMPLICIT_MODIFIER': '고정 속성 부여',
        'ENCHANT_MODIFIER': '향상',
        'CORRUPTED_MODIFIER': '타락 향상',
        'CRAFTED_MODIFIER': '제작된',
        'FRACTURED_MODIFIER': '분열된',
        'DESECRATED_MODIFIER': '훼손된',
        'UNSCALABLE_VALUE': '— 변경이 불가능한 값',
        'FOIL_UNIQUE': '반짝이 버전 고유 아이템',
        'UNMODIFIABLE': '속성 부여 불가',
        'REQUIREMENTS': '요구사항',
        'CHARM_SLOTS': '호신부 슬롯',
        'BASE_SPIRIT': '정신력',
        'PRICE_NOTE': '메모',
        'WAYSTONE_TIER': '경로석 등급',
        'TIMELESS_RADIUS': '적용 반경',
        'REQUIRES': '요구 사항',
        'GRANTS_SKILL': '스킬 부여',
        'RELOAD_SPEED': '재장전 시간',
        'FRACTURED_ITEM': '분열된 아이템',
        'SANCTIFIED': '축성',
        'WAYSTONE_REVIVES': '부활 횟수',
        'WAYSTONE_PACK_SIZE': '무리 규모',
        'WAYSTONE_MAGIC_MONSTERS': '마법 몬스터',
        'WAYSTONE_RARE_MONSTERS': '희귀 몬스터',
        'WAYSTONE_DROP_CHANCE': '경로석 출현 확률',
        'WAYSTONE_RARITY': '아이템 희귀도',
        'WAYSTONE_MONSTER_RARITY': '몬스터 희귀도',
        'WAYSTONE_EFFECTIVENESS': '몬스터 효율',
        'DOUBLE_CORRUPTED': '두 번 타락',
        'UNIQUE_MODIFIER': '고유 속성 부여',
        'VAAL_UNIQUE_MODIFIER': '바알 고유 속성',
        'TRIAL_COUNT': '시련 수',
        'ITEM_SUPERIOR': '^상급 (.*)$',
        'ITEM_EXCEPTIONAL': '^특출난 (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(등급: (?P<tier>\\d+)\\))?(?:\\s*\\(단계: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)% 증가$',
        'REQUIRES_LINE': '^요구 사항: \\s*(?:레벨[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(힘|힘))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(민첩|민첩))?\\D*(?:(?P<int>\\d+)[^\\d,]*(지능|지능))?$',
        'UNIDENTIFIED': '^미확인(?:\\s*\\(등급\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': '훼손된 접두어',
        'VEILED_SUFFIX': '훼손된 접미어',
    },
    'ja': {
        'RARITY_NORMAL': 'ノーマル',
        'RARITY_MAGIC': 'マジック',
        'RARITY_RARE': 'レア',
        'RARITY_UNIQUE': 'ユニーク',
        'RARITY_GEM': 'ジェム',
        'RARITY_CURRENCY': 'カレンシー',
        'RARITY_DIVCARD': '占いカード',
        'RARITY_QUEST': 'クエスト',
        'RARITY': 'レアリティ',
        'ITEM_CLASS': 'アイテムクラス',
        'ITEM_LEVEL': 'アイテムレベル',
        'GEM_LEVEL': 'レベル',
        'STACK_SIZE': 'スタック数',
        'SOCKETS': 'ソケット',
        'QUALITY': '品質',
        'PHYSICAL_DAMAGE': '物理ダメージ',
        'ELEMENTAL_DAMAGE': '元素ダメージ',
        'LIGHTNING_DAMAGE': '雷ダメージ',
        'COLD_DAMAGE': '冷気ダメージ',
        'FIRE_DAMAGE': '火ダメージ',
        'CRIT_CHANCE': 'クリティカルヒット率',
        'ATTACK_SPEED': '秒間アタック回数',
        'ARMOUR': 'アーマー',
        'EVASION': '回避力',
        'ENERGY_SHIELD': 'エナジーシールド',
        'RUNIC_WARD': 'ルーンワード',
        'BLOCK_CHANCE': 'ブロック率',
        'CORRUPTED': 'コラプト状態',
        'CANNOT_USE_ITEM': 'このアイテムを使用できません。アイテムの効果は無視されます',
        'AREA_LEVEL': 'エリアレベル',
        'MIRRORED': 'ミラー状態',
        'PREFIX_MODIFIER': 'プレフィックスモッド',
        'SUFFIX_MODIFIER': 'サフィックスモッド',
        'IMPLICIT_MODIFIER': '暗黙モッド',
        'ENCHANT_MODIFIER': 'エンハンス',
        'CORRUPTED_MODIFIER': 'コラプトエンハンス',
        'CRAFTED_MODIFIER': 'クラフト',
        'FRACTURED_MODIFIER': 'フラクチャー',
        'DESECRATED_MODIFIER': '冒涜',
        'UNSCALABLE_VALUE': '— スケールできない値',
        'FOIL_UNIQUE': 'フォイルユニーク',
        'UNMODIFIABLE': '変更不可',
        'REQUIREMENTS': '装備要求',
        'CHARM_SLOTS': 'チャームスロット',
        'BASE_SPIRIT': 'スピリット',
        'PRICE_NOTE': 'メモ',
        'WAYSTONE_TIER': 'ウェイストーンティア',
        'TIMELESS_RADIUS': '半径',
        'REQUIRES': '装備条件',
        'GRANTS_SKILL': 'スキルを付与',
        'RELOAD_SPEED': '再装填時間',
        'FRACTURED_ITEM': 'フラクチャーアイテム',
        'SANCTIFIED': '聖別化',
        'WAYSTONE_REVIVES': '復活が利用可能',
        'WAYSTONE_PACK_SIZE': 'パックサイズ',
        'WAYSTONE_MAGIC_MONSTERS': 'マジックモンスター',
        'WAYSTONE_RARE_MONSTERS': 'レアモンスター',
        'WAYSTONE_DROP_CHANCE': 'ウェイストーンドロップ確率',
        'WAYSTONE_RARITY': 'アイテムレアリティ',
        'WAYSTONE_MONSTER_RARITY': 'モンスターレアリティ',
        'WAYSTONE_EFFECTIVENESS': 'モンスターエフェクティブ',
        'DOUBLE_CORRUPTED': 'ダブルコラプト状態',
        'UNIQUE_MODIFIER': 'ユニークモッド',
        'VAAL_UNIQUE_MODIFIER': 'ヴァールユニークモッド',
        'TRIAL_COUNT': '試練数',
        'ITEM_SUPERIOR': '^上質な (.*)$',
        'ITEM_EXCEPTIONAL': '^規格外の (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(ティア: (?P<tier>\\d+)\\))?(?:\\s*\\(ランク: (?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^(.*)%増加$',
        'REQUIRES_LINE': '^装備条件：\\s*(?:レベル[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(筋力|筋力))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(器用さ|器用さ))?\\D*(?:(?P<int>\\d+)[^\\d,]*(知性|知性))?$',
        'UNIDENTIFIED': '^未鑑定(?:\\s*\\(ティア\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': '冒涜プレフィックス',
        'VEILED_SUFFIX': '冒涜サフィックス',
    },
    'zh-Hant': {
        'RARITY_NORMAL': '中',
        'RARITY_MAGIC': '魔法',
        'RARITY_RARE': '稀有',
        'RARITY_UNIQUE': '傳奇',
        'RARITY_GEM': '寶石',
        'RARITY_CURRENCY': '通貨',
        'RARITY_DIVCARD': '命運卡',
        'RARITY_QUEST': '任務',
        'RARITY': '稀有度',
        'ITEM_CLASS': '物品種類',
        'ITEM_LEVEL': '物品等級',
        'GEM_LEVEL': '等級',
        'STACK_SIZE': '堆疊數量',
        'SOCKETS': '插槽',
        'QUALITY': '品質',
        'PHYSICAL_DAMAGE': '物理傷害',
        'ELEMENTAL_DAMAGE': '元素傷害',
        'LIGHTNING_DAMAGE': '閃電傷害',
        'COLD_DAMAGE': '冰冷傷害',
        'FIRE_DAMAGE': '火焰傷害',
        'CRIT_CHANCE': '暴擊率',
        'ATTACK_SPEED': '每秒攻擊次數',
        'ARMOUR': '護甲值',
        'EVASION': '閃避值',
        'ENERGY_SHIELD': '能量護盾',
        'RUNIC_WARD': '保護',
        'BLOCK_CHANCE': '格擋機率',
        'CORRUPTED': '已汙染',
        'CANNOT_USE_ITEM': '你無法使用這項裝備，它的數值將被忽略',
        'AREA_LEVEL': '區域等級',
        'MIRRORED': '已複製',
        'PREFIX_MODIFIER': '前綴',
        'SUFFIX_MODIFIER': '後綴',
        'IMPLICIT_MODIFIER': '固定詞綴',
        'ENCHANT_MODIFIER': '附魔',
        'CORRUPTED_MODIFIER': '汙染附魔',
        'CRAFTED_MODIFIER': '已工藝',
        'FRACTURED_MODIFIER': '已破裂',
        'DESECRATED_MODIFIER': '已褻瀆',
        'UNSCALABLE_VALUE': '— 無法變動的值',
        'FOIL_UNIQUE': '貼模傳奇',
        'UNMODIFIABLE': '不可調整的',
        'REQUIREMENTS': '需求',
        'CHARM_SLOTS': '護符欄位',
        'BASE_SPIRIT': '精魂',
        'PRICE_NOTE': '備註',
        'WAYSTONE_TIER': '換界石階級',
        'TIMELESS_RADIUS': '範圍',
        'REQUIRES': '需求',
        'GRANTS_SKILL': '賦予技能',
        'RELOAD_SPEED': '重新裝填時間',
        'FRACTURED_ITEM': '破裂之物',
        'SANCTIFIED': '聖化的',
        'WAYSTONE_REVIVES': '可用的復活數',
        'WAYSTONE_PACK_SIZE': '怪群大小',
        'WAYSTONE_MAGIC_MONSTERS': '魔法怪物',
        'WAYSTONE_RARE_MONSTERS': '稀有怪物',
        'WAYSTONE_DROP_CHANCE': '換界石掉落機率',
        'WAYSTONE_RARITY': '物品稀有度',
        'WAYSTONE_MONSTER_RARITY': '怪物稀有度',
        'WAYSTONE_EFFECTIVENESS': '怪物效能',
        'DOUBLE_CORRUPTED': '雙重 Corrupted',
        'UNIQUE_MODIFIER': '傳奇詞綴',
        'VAAL_UNIQUE_MODIFIER': '瓦爾傳奇終結特效',
        'TRIAL_COUNT': '試煉數量',
        'ITEM_SUPERIOR': '^精良的 (.*)$',
        'ITEM_EXCEPTIONAL': '^卓越 (.*)$',
        'MODIFIER_LINE': '^(?P<type>[^"]+)(?:\\s+"(?P<name>[^"]*)")?(?:\\s*\\(階層：(?P<tier>\\d+)\\))?(?:\\s*\\(階級：(?P<rank>\\d+)\\))?$',
        'MODIFIER_INCREASED': '^增加 (.*)%$',
        'REQUIRES_LINE': '^需求: \\s*(?:等級[^\\d,]*(?P<level>\\d+))?\\D*(?:(?P<str>\\d+)[^\\d,]*(力量|力量))?\\D*(?:(?P<dex>\\d+)[^\\d,]*(敏捷|敏捷))?\\D*(?:(?P<int>\\d+)[^\\d,]*(智慧|智慧))?$',
        'UNIDENTIFIED': '^未鑑定(?:\\s*\\(階級\\s*(?P<tier>\\d+)\\))?$',
        'VEILED_PREFIX': '褻瀆前綴',
        'VEILED_SUFFIX': '褻瀆後綴',
    },
}

_COLON = ":："  # ASCII and full-width (Japanese client)
_MAX_LABEL = 60       # longest "Label" accepted in a "Label: value" line
_SEPARATOR_RE = re.compile(r"^-{4,}$")
# Digit runs are bounded everywhere: no real item prints more than a handful of digits, and unbounded runs
# would let hostile clipboard text hit CPython's int-conversion limit or overflow a float.
_INT_RE = re.compile(r"(?<!\d)\d{1,18}(?!\d)")
_NUM = r"(?:\d{1,3}(?:,\d{3}){1,8}|\d{1,24})(?!\d)(?:\.\d{1,24}(?!\d))?"
_SIGN = r"(?:\+-?|-)?"     # "+12", "-12" and the "+-12" a negative roll of a "+#" stat can print as
_NUM_RE = re.compile(r"(?<![\w.])" + _SIGN + _NUM)
_RANGE_NUM = r"-?\d{1,24}(?:\.\d{1,24})?"
# One alternation that walks a modifier line left to right:
#   roll   12(10-15) | +4(3) | 4.4(3.81-4.4)      advanced format: rolled value and its range
#   bare   (9-12)                                 a range with no rolled value (currency descriptions)
#   opt    Topaz(Amethyst-Topaz) | Incendiary()   advanced format: non-numeric option range, dropped
#   num    +12 | 1,043 | 0.75                     a plain number
_TOKEN_RE = re.compile(
    r"(?P<roll>(?<![\w.])(?P<rv>" + _SIGN + _NUM + r")\((?P<rlo>" + _RANGE_NUM + r")(?:-(?P<rhi>" + _RANGE_NUM + r"))?\))"
    r"|(?P<bare>(?<![\w)])\((?P<blo>" + _RANGE_NUM + r")-(?P<bhi>" + _RANGE_NUM + r")\))"
    r"|(?P<opt>(?<=[^\W\d])\((?:[^()\d][^()]*)?\))"
    r"|(?P<num>(?<![\w.])" + _SIGN + _NUM + r"(?![\w]))"
)
_DAMAGE_RANGE_RE = re.compile(r"(" + _NUM + r")\s*-\s*(" + _NUM + r")(?:\s*\((\w+)\))?")
_PAREN_MARK_RE = re.compile(r"(?<!\s)\s*\((augmented|unmet)\)")
_DASH_SPLIT_RE = re.compile(r"(?<!\s)\s+[—–]\s+")
_USES_RE = re.compile(r"^(\d{1,9}) uses? remaining$")
_PRICE_RE = re.compile(r"^~(b/o|price)\s+([\d.,/]{1,40})\s+(\S.*)$")
# Both are used with .search(); the text before the match is the name without the suffix.
_PAREN_SUFFIX_RE = re.compile(r"(?<!\s)\s*\((?P<word>Level|Tier)\s+(?P<number>\d{1,9})\)$")
_WAYSTONE_NAME_RE = re.compile(r"\b(?P<base>Waystone) \(Tier (?P<number>\d{1,9})\)")
_HEADER_NUMBER_RE = re.compile(r"(?<!\s)\s*\([^():：]+[:：]\s*(?P<number>\d{1,9})\)$")

#: Trailing markers the game appends to a modifier line in every language.
_LINE_MARKERS = {
    " (rune)": "rune", " (added rune)": "rune", " (enchant)": "enchant", " (implicit)": "implicit",
    " (fractured)": "fractured", " (desecrated)": "desecrated", " (crafted)": "crafted",
}

_FLASK_RECOVERS_RE = re.compile(r"^Recovers (" + _NUM + r") (Life|Mana) over (" + _NUM + r") Seconds?$")
_FLASK_CONSUMES_RE = re.compile(r"^Consumes (" + _NUM + r") of (" + _NUM + r") Charges on use$")
_FLASK_CURRENT_RE = re.compile(r"^Currently has (" + _NUM + r") Charges?$")
_FLASK_LASTS_RE = re.compile(r"^Lasts (" + _NUM + r") Seconds?$")

#: First words of the usage hint the game prints at the bottom of an item (English client).
_HELP_PREFIXES = (
    "Right click", "Right Click", "Shift click", "Place into", "Place this item", "Place one or more",
    "Can be used in", "Can only be equipped", "Used automatically", "Take this item", "Skills can be managed",
    "Socket this", "Travel to", "Use this", "This item can", "Combine ", "Unstack", "Can be combined",
)

_CATEGORY_BY_CLASS = {
    "weapon": ("One Hand Maces", "Two Hand Maces", "One Hand Swords", "Two Hand Swords", "One Hand Axes",
               "Two Hand Axes", "Daggers", "Claws", "Flails", "Spears", "Quarterstaves", "Bows", "Crossbows",
               "Wands", "Sceptres", "Staves", "Talismans", "Traps", "Fishing Rods"),
    "offhand": ("Shields", "Bucklers", "Foci", "Quivers"),
    "armour": ("Helmets", "Body Armours", "Gloves", "Boots"),
    "accessory": ("Amulets", "Rings", "Belts"),
    "flask": ("Life Flasks", "Mana Flasks"),
    "charm": ("Charms",),
    "jewel": ("Jewels",),
    "gem": ("Skill Gems", "Support Gems", "Spirit Gems", "Meta Gems", "Uncut Skill Gems", "Uncut Support Gems",
            "Uncut Spirit Gems"),
    "waystone": ("Waystones",),
    "tablet": ("Tablet", "Tablets"),
    "relic": ("Relics",),
    "socketable": ("Augment", "Socketable"),
    "fragment": ("Map Fragments", "Pinnacle Keys", "Vault Keys"),
    "logbook": ("Expedition Logbooks",),
    "trial": ("Inscribed Ultimatum", "Trial Coins"),
    "currency": ("Stackable Currency", "Omen", "Omens"),
}
_CLASS_CATEGORY = {cls: cat for cat, classes in _CATEGORY_BY_CLASS.items() for cls in classes}

_RARITY_KEYS = (("RARITY_NORMAL", "Normal"), ("RARITY_MAGIC", "Magic"), ("RARITY_RARE", "Rare"),
                ("RARITY_UNIQUE", "Unique"), ("RARITY_GEM", "Gem"), ("RARITY_CURRENCY", "Currency"),
                ("RARITY_DIVCARD", "Divination Card"), ("RARITY_QUEST", "Quest"))

#: Localised property label key -> canonical (English) property name used in ``Property.name``.
_PROPERTY_KEYS = {
    "QUALITY": "Quality", "ARMOUR": "Armour", "EVASION": "Evasion Rating", "ENERGY_SHIELD": "Energy Shield",
    "RUNIC_WARD": "Runic Ward", "BLOCK_CHANCE": "Block chance", "BASE_SPIRIT": "Spirit",
    "PHYSICAL_DAMAGE": "Physical Damage", "ELEMENTAL_DAMAGE": "Elemental Damage", "FIRE_DAMAGE": "Fire Damage",
    "COLD_DAMAGE": "Cold Damage", "LIGHTNING_DAMAGE": "Lightning Damage", "CRIT_CHANCE": "Critical Hit Chance",
    "ATTACK_SPEED": "Attacks per Second", "RELOAD_SPEED": "Reload Time", "STACK_SIZE": "Stack Size",
    "GEM_LEVEL": "Level", "AREA_LEVEL": "Area Level", "CHARM_SLOTS": "Charm Slots", "WAYSTONE_TIER": "Waystone Tier",
    "TIMELESS_RADIUS": "Radius", "TRIAL_COUNT": "Number of Trials", "WAYSTONE_REVIVES": "Revives Available",
    "WAYSTONE_PACK_SIZE": "Pack Size", "WAYSTONE_MAGIC_MONSTERS": "Magic Monsters",
    "WAYSTONE_RARE_MONSTERS": "Rare Monsters", "WAYSTONE_DROP_CHANCE": "Waystone Drop Chance",
    "WAYSTONE_RARITY": "Item Rarity", "WAYSTONE_MONSTER_RARITY": "Monster Rarity",
    "WAYSTONE_EFFECTIVENESS": "Monster Effectiveness",
}
#: English labels the client-string table does not carry but the game prints.
_EXTRA_PROPERTY_NAMES = ("Chaos Damage", "Critical Strike Chance", "Monster Pack Size", "Limited to", "Reservation",
                         "Weapon Range", "Category", "Cost Multiplier", "Attack Damage", "Cooldown Time",
                         "Cast Time", "Mana Cost", "Talisman Tier", "Map Tier")
_DAMAGE_ELEMENTS = {"Physical Damage": "physical", "Fire Damage": "fire", "Cold Damage": "cold",
                    "Lightning Damage": "lightning", "Chaos Damage": "chaos"}


class _Lexicon:
    """Compiled client strings of one game language."""

    def __init__(self, code: str, data: dict[str, str]):
        self.code = code
        get = data.get
        self.rarity_label = get("RARITY", "")
        self.item_class_label = get("ITEM_CLASS", "")
        self.item_level_label = get("ITEM_LEVEL", "")
        self.sockets_label = get("SOCKETS", "")
        self.note_label = get("PRICE_NOTE", "")
        self.requires_label = get("REQUIRES", "")
        self.requirements_label = get("REQUIREMENTS", "")
        self.grants_skill_label = get("GRANTS_SKILL", "")
        self.cannot_use = get("CANNOT_USE_ITEM", "")
        self.unscalable = get("UNSCALABLE_VALUE", "").lstrip("—– ").strip()
        # placeholder line of a desecrated modifier that has not been revealed yet -> its slot
        self.unrevealed = {get(key): slot for key, slot in (("VEILED_PREFIX", "prefix"), ("VEILED_SUFFIX", "suffix"))
                           if get(key)}
        self.rarities = {get(key): canonical for key, canonical in _RARITY_KEYS if get(key)}
        self.properties = {get(key): name for key, name in _PROPERTY_KEYS.items() if get(key)}
        if code == "en":
            self.properties.update({name: name for name in _EXTRA_PROPERTY_NAMES})
        self.flags = {}
        for key, flag in (("CORRUPTED", "corrupted"), ("DOUBLE_CORRUPTED", "twice_corrupted"), ("MIRRORED", "mirrored"),
                          ("UNMODIFIABLE", "unmodifiable"), ("FRACTURED_ITEM", "fractured"),
                          ("SANCTIFIED", "sanctified"), ("FOIL_UNIQUE", "foil")):
            if get(key):
                self.flags[get(key)] = flag
        def bounded(pattern: str) -> str:      # "(?P<tier>\d+)" -> at most 9 digits, so int() is always safe
            return pattern.replace(r">\d+)", r">\d{1,9})")
        self.unidentified_re = re.compile(bounded(get("UNIDENTIFIED", r"^Unidentified(?:\s*\(Tier\s*(?P<tier>\d+)\))?$")))
        self.superior_re = re.compile(get("ITEM_SUPERIOR", r"^Superior (.*)$"))
        self.exceptional_re = re.compile(get("ITEM_EXCEPTIONAL", r"^Exceptional (.*)$"))
        self.modifier_line_re = re.compile(bounded(get("MODIFIER_LINE", r"^(?P<type>[^\"]+)$")))
        self.increased_re = re.compile(get("MODIFIER_INCREASED", r"^(.*)% Increased$"))
        self.header_flags = [(get(key), kind) for key, kind in (("FRACTURED_MODIFIER", "fractured"),
                                                                 ("DESECRATED_MODIFIER", "desecrated"),
                                                                 ("CRAFTED_MODIFIER", "crafted")) if get(key)]
        # (kind, generation) per header type
        self.header_types = {}
        for key, kind, generation in (("PREFIX_MODIFIER", "explicit", "prefix"), ("SUFFIX_MODIFIER", "explicit", "suffix"),
                                      ("IMPLICIT_MODIFIER", "implicit", None), ("ENCHANT_MODIFIER", "enchant", None),
                                      ("CORRUPTED_MODIFIER", "enchant", "corruption"),
                                      ("UNIQUE_MODIFIER", "explicit", "unique"),
                                      ("VAAL_UNIQUE_MODIFIER", "explicit", "vaal_unique")):
            if get(key):
                self.header_types[get(key)] = (kind, generation)
        # attribute words used by "Requires:" lines, pulled out of the upstream REQUIRES_LINE expression
        self.requirement_words: dict[str, str] = {}
        line_re = get("REQUIRES_LINE", "")
        level = re.search(r"\(\?:([^\[(]+)\[\^\\d,\]\*\(\?P<level>", line_re)
        if level:
            self.requirement_words[level.group(1).strip().lower()] = "level"
        for attr, words in re.findall(r"\(\?P<(str|dex|int)>\\d\+\)\[\^\\d,\]\*\(([^)]*)\)", line_re):
            for word in words.split("|"):
                if word.strip():
                    self.requirement_words[word.strip().lower()] = {"str": "strength", "dex": "dexterity",
                                                                    "int": "intelligence"}[attr]
        if code == "en":
            self.requirement_words.update({"level": "level", "str": "strength", "strength": "strength",
                                           "dex": "dexterity", "dexterity": "dexterity", "int": "intelligence",
                                           "intelligence": "intelligence"})


_LEXICONS: dict[str, _Lexicon] = {}


def _lexicon(code: str) -> _Lexicon:
    lex = _LEXICONS.get(code)
    if lex is None:
        lex = _LEXICONS[code] = _Lexicon(code, _LEXICON_DATA[code])
    return lex


def supported_locales() -> tuple[str, ...]:
    """Game languages whose item text can be recognised (``"en"`` is the fully verified one)."""
    return tuple(_LEXICON_DATA)


# label ("Rarity", "Seltenheit", ...) -> locale codes, for cheap detection
_RARITY_LABELS: dict[str, list[str]] = {}
for _code, _data in _LEXICON_DATA.items():
    _RARITY_LABELS.setdefault(_data["RARITY"], []).append(_code)
_RARITY_LINE_RE = re.compile(
    r"^(?:" + "|".join(sorted((re.escape(label) for label in _RARITY_LABELS), key=len, reverse=True)) + r")\s*[:：]\s*\S")


# --------------------------------------------------------------------------------------------------
# Data model
# --------------------------------------------------------------------------------------------------
def _num(text: str) -> Number:
    """'1,043' -> 1043, '5.00' -> 5.0, '+12' -> 12. Integers stay int so 0 and 0.0 are both falsy-but-present."""
    text = text.replace(",", "").lstrip("+")
    return float(text) if "." in text else int(text)


@dataclass
class DamageRange:
    """One ``min-max`` damage line of a weapon."""
    min: Number
    max: Number

    @property
    def average(self) -> float:
        return (self.min + self.max) / 2


@dataclass
class Property:
    """One line of the property block under the item name (``Armour: 174 (augmented)``).

    ``name`` is the canonical English label when the label is a known one (also for non-English clients),
    otherwise the label as printed. Lines without a ``label: value`` shape (``Rune``, gem tag lists, charm
    effects) have ``name`` set to the whole line and an empty ``text``.
    """
    name: str
    text: str = ""
    values: list[Number] = field(default_factory=list)
    augmented: bool = False
    raw: str = ""

    @property
    def value(self) -> Optional[Number]:
        """First number of the line, or None when the line carries none."""
        return self.values[0] if self.values else None


@dataclass
class Modifier:
    """One stat line of an item.

    A hybrid modifier (one affix, several lines) yields several ``Modifier`` objects sharing ``group``,
    ``name``, ``tier`` and ``tags``.
    """
    kind: str                       #: one of MODIFIER_KINDS
    text: str                       #: display text: markers and roll ranges removed ("+8 to Strength")
    raw: str = ""                   #: the line exactly as copied
    template: str = ""              #: numbers replaced by '#', sign canonicalised ("+# to Strength")
    values: list[Optional[Number]] = field(default_factory=list)   #: rolled numbers in text order; None = not rolled
    ranges: list[Optional[tuple[Number, Number]]] = field(default_factory=list)  #: (min, max) per value or None
    generation: Optional[str] = None  #: "prefix" | "suffix" | "unique" | "vaal_unique" | "corruption" | None (unknown)
    name: Optional[str] = None      #: affix name from the advanced header ("of the Brute")
    tier: Optional[int] = None      #: tier from the advanced header; None when not shown
    rank: Optional[int] = None
    tags: list[str] = field(default_factory=list)
    group: Optional[int] = None     #: index of the advanced header this line belongs to; None in simple text
    unscalable: bool = False        #: line carried the "— Unscalable Value" note
    #: placeholder of a desecrated modifier not revealed yet ("Desecrated Prefix"): kind "desecrated",
    #: generation "prefix"/"suffix", no values. The real stat is unknown until revealed in game.
    unrevealed: bool = False
    magnitude_bonus: Optional[Number] = None  #: "22% Increased" header note (e.g. from a Verisium craft)
    target: Optional[str] = None    #: for socketable effect lines: the item classes the effect applies to
    header: Optional[str] = None    #: raw advanced header line

    @property
    def value(self) -> Optional[Number]:
        """First rolled number, or None for a line without numbers."""
        for value in self.values:
            if value is not None:
                return value
        return None

    @property
    def average(self) -> Optional[float]:
        """Mean of the rolled numbers ("Adds 10 to 20" -> 15.0), or None."""
        present = [v for v in self.values if v is not None]
        return sum(present) / len(present) if present else None

    @property
    def key(self) -> str:
        """Case/sign-insensitive form of ``template`` for dictionary lookups."""
        return stat_key(self.template)

    @property
    def is_prefix(self) -> bool:
        return self.generation == "prefix"

    @property
    def is_suffix(self) -> bool:
        return self.generation == "suffix"


@dataclass
class Requirements:
    """Level/attribute requirements. A field is None when the item text does not mention it."""
    level: Optional[int] = None
    strength: Optional[int] = None
    dexterity: Optional[int] = None
    intelligence: Optional[int] = None
    other: list[str] = field(default_factory=list)       #: non-numeric requirements ("Spear", "Any Martial Weapon")
    unmet: list[str] = field(default_factory=list)       #: field names the character does not meet
    augmented: list[str] = field(default_factory=list)   #: field names modified by the item itself
    support: dict[str, int] = field(default_factory=dict)  #: support gem attribute requirements
    raw: list[str] = field(default_factory=list)

    def __bool__(self) -> bool:
        return bool(self.raw)


@dataclass
class ItemFlags:
    corrupted: bool = False
    twice_corrupted: bool = False
    mirrored: bool = False
    unidentified: bool = False
    unidentified_tier: Optional[int] = None
    fractured: bool = False
    sanctified: bool = False
    unmodifiable: bool = False
    foil: bool = False
    unusable: bool = False          #: "You cannot use this item. Its stats will be ignored"

    def active(self) -> list[str]:
        """Names of the flags that are set, in declaration order."""
        return [f.name for f in fields(self) if getattr(self, f.name) is True]


@dataclass
class FlaskInfo:
    """Flask and charm numbers (English client). Absent values are None."""
    recovery_amount: Optional[Number] = None
    recovery_resource: Optional[str] = None      #: "Life" | "Mana"
    recovery_seconds: Optional[Number] = None
    duration_seconds: Optional[Number] = None    #: charms: "Lasts 3.40 Seconds"
    charges_per_use: Optional[Number] = None
    charges_max: Optional[Number] = None
    charges_current: Optional[Number] = None


@dataclass
class Price:
    """Parsed ``Note: ~b/o 10 divine``."""
    kind: str        #: "b/o" (buyout) or "price" (exact price)
    amount: float
    currency: str


@dataclass
class ParsedItem:
    raw: str                                   #: input exactly as given
    locale: str = "en"
    parser_version: str = PARSER_VERSION
    format: str = "simple"                     #: "advanced" when the text carries { ... } modifier headers
    item_class: Optional[str] = None           #: as printed (localised); None when the game omits the line
    category: Optional[str] = None             #: coarse family: weapon, armour, gem, currency, waystone ...
    rarity: Optional[str] = None               #: canonical English: Normal, Magic, Rare, Unique, Gem, Currency ...
    name: Optional[str] = None                 #: rare/unique name, or the single name line
    base_type: Optional[str] = None
    base_type_resolved: bool = True            #: False when base_type may still contain magic affixes
    properties: list[Property] = field(default_factory=list)
    quality: Optional[Number] = None
    armour: Optional[Number] = None
    evasion: Optional[Number] = None
    energy_shield: Optional[Number] = None
    runic_ward: Optional[Number] = None
    block_chance: Optional[Number] = None
    spirit: Optional[Number] = None
    damage: dict[str, DamageRange] = field(default_factory=dict)   #: physical / fire / cold / lightning / chaos
    crit_chance: Optional[Number] = None
    attacks_per_second: Optional[Number] = None
    reload_time: Optional[Number] = None
    stack_size: Optional[int] = None
    stack_max: Optional[int] = None
    waystone_tier: Optional[int] = None
    gem_level: Optional[int] = None
    area_level: Optional[int] = None
    charm_slots: Optional[int] = None
    uses_remaining: Optional[int] = None       #: tablets
    gem_tags: list[str] = field(default_factory=list)
    flask: Optional[FlaskInfo] = None
    requirements: Requirements = field(default_factory=Requirements)
    sockets: list[str] = field(default_factory=list)   #: ["S", "S"] rune sockets, ["G", ...] gem sockets
    item_level: Optional[int] = None
    modifiers: list[Modifier] = field(default_factory=list)
    flags: ItemFlags = field(default_factory=ItemFlags)
    flavour_text: Optional[str] = None
    help_text: Optional[str] = None
    description: list[list[str]] = field(default_factory=list)   #: gem/currency description sections, verbatim
    note: Optional[str] = None                 #: text after "Note: "
    price: Optional[Price] = None
    unknown_sections: list[list[str]] = field(default_factory=list)
    unresolved_lines: list[str] = field(default_factory=list)

    # ---- flag shortcuts -------------------------------------------------------------------------
    @property
    def corrupted(self) -> bool:
        return self.flags.corrupted

    @property
    def mirrored(self) -> bool:
        return self.flags.mirrored

    @property
    def unidentified(self) -> bool:
        return self.flags.unidentified

    @property
    def identified(self) -> bool:
        return not self.flags.unidentified

    @property
    def sanctified(self) -> bool:
        return self.flags.sanctified

    @property
    def fractured(self) -> bool:
        return self.flags.fractured or any(m.kind == "fractured" for m in self.modifiers)

    @property
    def display_name(self) -> str:
        """Best single-line label for UIs."""
        if self.name and self.base_type and self.name != self.base_type:
            return f"{self.name}, {self.base_type}"
        return self.name or self.base_type or ""

    @property
    def socket_count(self) -> int:
        return len(self.sockets)

    # ---- modifier access ------------------------------------------------------------------------
    def mods(self, *kinds: str) -> list[Modifier]:
        """Modifiers of the given kinds in text order; all modifiers when called without arguments."""
        if not kinds:
            return list(self.modifiers)
        return [m for m in self.modifiers if m.kind in kinds]

    @property
    def implicits(self) -> list[Modifier]:
        return self.mods("implicit")

    @property
    def enchants(self) -> list[Modifier]:
        return self.mods("enchant")

    @property
    def runes(self) -> list[Modifier]:
        return self.mods("rune")

    @property
    def explicits(self) -> list[Modifier]:
        """Explicit modifiers including fractured, desecrated and crafted ones."""
        return self.mods(*EXPLICIT_KINDS)

    @property
    def granted_skills(self) -> list[dict[str, Any]]:
        """``[{"name": "Chaos Bolt", "level": 20}]``; level is None when the game prints none."""
        out = []
        for mod in self.mods("skill"):
            label = mod.text.split(":", 1)[-1].strip()
            match = re.match(r"^Level (\d{1,9}) (.+)$", label)
            out.append({"name": match.group(2), "level": int(match.group(1))} if match
                       else {"name": label, "level": None})
        return out

    def find_mods(self, template: str, *kinds: str) -> list[Modifier]:
        """Modifiers whose template matches ``template`` ignoring case and sign ("#% to Fire Resistance")."""
        wanted = stat_key(template)
        return [m for m in self.mods(*kinds) if m.key == wanted]

    def stat_total(self, template: str, *kinds: str) -> Optional[Number]:
        """Sum of the first value of every matching modifier; None when no modifier matches."""
        found = [m.value for m in self.find_mods(template, *kinds) if m.value is not None]
        return sum(found) if found else None

    def prop(self, name: str) -> Optional[Property]:
        """Property by canonical name ("Pack Size"), case-insensitive; None when absent."""
        wanted = name.lower()
        for prop in self.properties:
            if prop.name.lower() == wanted:
                return prop
        return None

    def prop_value(self, name: str) -> Optional[Number]:
        prop = self.prop(name)
        return prop.value if prop else None

    def affix_count(self) -> dict[str, Optional[int]]:
        """Prefix/suffix counts. Only knowable from advanced text; simple text gives None for both."""
        if self.format != "advanced":
            return {"prefix": None, "suffix": None}
        groups: dict[str, set] = {"prefix": set(), "suffix": set()}
        for mod in self.explicits:
            if mod.generation in groups:
                groups[mod.generation].add(mod.group)
        return {key: len(value) for key, value in groups.items()}

    def unrevealed_count(self) -> dict[str, int]:
        """Unrevealed desecrated modifiers: ``{"prefix": n, "suffix": n, "total": n}``.

        Works for simple and advanced text (the placeholder line names its slot). The trade site's
        ``pseudo.pseudo_number_of_unrevealed_mods`` filter takes ``total``.
        """
        out = {"prefix": 0, "suffix": 0}
        for mod in self.modifiers:
            if mod.unrevealed and mod.generation in out:
                out[mod.generation] += 1
        out["total"] = out["prefix"] + out["suffix"]
        return out

    # ---- derived weapon numbers -----------------------------------------------------------------
    def _dps(self, elements: Iterable[str]) -> Optional[float]:
        if self.attacks_per_second is None or not self.damage:
            return None
        return sum(self.damage[e].average for e in elements if e in self.damage) * self.attacks_per_second

    @property
    def pdps(self) -> Optional[float]:
        """Physical damage per second; None when the item is not a weapon with damage and attack speed."""
        return self._dps(("physical",))

    @property
    def edps(self) -> Optional[float]:
        """Fire + cold + lightning damage per second."""
        return self._dps(("fire", "cold", "lightning"))

    @property
    def chaos_dps(self) -> Optional[float]:
        return self._dps(("chaos",))

    @property
    def dps(self) -> Optional[float]:
        """Total damage per second of all damage types."""
        return self._dps(("physical", "fire", "cold", "lightning", "chaos"))

    # ---- derived totals (English stat text) -----------------------------------------------------
    def total_resistances(self, *kinds: str) -> dict[str, Number]:
        """Summed resistances from modifiers (all kinds unless given).

        Returns ``fire``, ``cold``, ``lightning``, ``chaos``, ``elemental`` (fire+cold+lightning) and
        ``total`` (elemental + chaos). "all Elemental Resistances" counts once per element; maximum
        resistance lines are ignored.
        """
        out: dict[str, Number] = {"fire": 0, "cold": 0, "lightning": 0, "chaos": 0}
        for mod in self.mods(*kinds):
            if mod.kind == "skill" or mod.value is None or mod.target:
                continue
            match = _RESIST_RE.match(mod.key)
            if not match:
                continue
            if match.group("all"):
                for element in ("fire", "cold", "lightning"):
                    out[element] += mod.value
            else:
                for element in (match.group("a"), match.group("b")):
                    if element:
                        out[element] += mod.value
        out["elemental"] = out["fire"] + out["cold"] + out["lightning"]
        out["total"] = out["elemental"] + out["chaos"]
        return out

    def total_attributes(self, *kinds: str) -> dict[str, Number]:
        """Summed ``strength``, ``dexterity``, ``intelligence`` and their ``total`` from modifiers."""
        out: dict[str, Number] = {"strength": 0, "dexterity": 0, "intelligence": 0}
        for mod in self.mods(*kinds):
            if mod.kind == "skill" or mod.value is None or mod.target:
                continue
            match = _ATTRIBUTE_RE.match(mod.key)
            if not match:
                continue
            if match.group("all"):
                for attribute in out:
                    out[attribute] += mod.value
            else:
                for attribute in (match.group("a"), match.group("b")):
                    if attribute:
                        out[attribute] += mod.value
        out["total"] = out["strength"] + out["dexterity"] + out["intelligence"]
        return out

    def resolve_base_type(self, known_bases: Iterable[str]) -> Optional[str]:
        """Find the base type of a magic item from a list of base names (longest match wins).

        Updates ``base_type``/``base_type_resolved`` and returns the match, or None when nothing matches.
        """
        haystack = self.name or self.base_type or ""
        best = None
        for base in known_bases:
            if base and base in haystack and (best is None or len(base) > len(best)):
                best = base
        if best:
            self.base_type = best
            self.base_type_resolved = True
        return best

    # ---- serialisation --------------------------------------------------------------------------
    def derived(self) -> dict[str, Any]:
        """Computed numbers in one JSON-safe dict (DPS rounded to 2 decimals; None when not applicable)."""
        def rounded(value: Optional[float]) -> Optional[float]:
            return None if value is None else round(value, 2)
        return {"pdps": rounded(self.pdps), "edps": rounded(self.edps), "chaos_dps": rounded(self.chaos_dps),
                "dps": rounded(self.dps), "resistances": self.total_resistances(),
                "attributes": self.total_attributes(), "affixes": self.affix_count(),
                "unrevealed": self.unrevealed_count()}

    def to_dict(self, include_raw: bool = True, include_derived: bool = False) -> dict[str, Any]:
        """JSON-safe dict. ``from_dict(to_dict())`` gives back an equal item.

        ``include_derived`` adds a ``"derived"`` key (see :meth:`derived`); ``from_dict`` ignores it.
        """
        data = _plain(self)
        if not include_raw:
            data.pop("raw", None)
        if include_derived:
            data["derived"] = self.derived()
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "ParsedItem":
        known = {f.name for f in fields(cls)}
        kwargs = {key: value for key, value in data.items() if key in known}
        kwargs.setdefault("raw", "")
        for name in ("gem_tags", "sockets", "description", "unknown_sections", "unresolved_lines"):
            if kwargs.get(name) is None:
                kwargs.pop(name, None)          # absent or null list: fall back on the field default
        kwargs["properties"] = [_build(Property, p) for p in kwargs.get("properties") or []]
        kwargs["damage"] = {k: _build(DamageRange, v) for k, v in (kwargs.get("damage") or {}).items()}
        kwargs["flask"] = _build(FlaskInfo, kwargs["flask"]) if kwargs.get("flask") else None
        kwargs["requirements"] = _build(Requirements, kwargs.get("requirements") or {})
        kwargs["flags"] = _build(ItemFlags, kwargs.get("flags") or {})
        kwargs["price"] = _build(Price, kwargs["price"]) if kwargs.get("price") else None
        mods = []
        for entry in kwargs.get("modifiers") or []:
            mod = _build(Modifier, entry)
            mod.ranges = [tuple(r) if r is not None else None for r in mod.ranges]
            mods.append(mod)
        kwargs["modifiers"] = mods
        return cls(**kwargs)


_ELEMENT = r"(?P<a>fire|cold|lightning|chaos)"
_RESIST_RE = re.compile(
    r"^#% to (?:(?P<all>all elemental resistances)|" + _ELEMENT
    + r"(?: and (?P<b>fire|cold|lightning|chaos))? resistances?)$")
_ATTR = r"strength|dexterity|intelligence"
_ATTRIBUTE_RE = re.compile(r"^# to (?:(?P<all>all attributes)|(?P<a>" + _ATTR + r")(?: and (?P<b>" + _ATTR + r"))?)$")


def _plain(obj: Any) -> Any:
    if hasattr(obj, "__dataclass_fields__"):
        return {f.name: _plain(getattr(obj, f.name)) for f in fields(obj)}
    if isinstance(obj, dict):
        return {key: _plain(value) for key, value in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_plain(value) for value in obj]
    return obj


def _build(cls: type, data: dict[str, Any]) -> Any:
    known = {f.name for f in fields(cls)}
    return cls(**{key: value for key, value in data.items() if key in known})


# --------------------------------------------------------------------------------------------------
# Stat text normalisation
# --------------------------------------------------------------------------------------------------
def _scan_stat(text: str) -> tuple[str, str, list[Optional[Number]], list[Optional[tuple[Number, Number]]]]:
    """Return (display text, template, values, ranges) for one modifier line without markers."""
    display: list[str] = []
    template: list[str] = []
    values: list[Optional[Number]] = []
    ranges: list[Optional[tuple[Number, Number]]] = []
    pos = 0
    for match in _TOKEN_RE.finditer(text):
        plain = text[pos:match.start()]
        display.append(plain)
        template.append(plain)
        pos = match.end()
        if match.group("opt") is not None:
            continue
        if match.group("bare") is not None:
            low, high = _num(match.group("blo")), _num(match.group("bhi"))
            values.append(None)
            ranges.append((min(low, high), max(low, high)))
            display.append(match.group("bare"))
            template.append("#")
            continue
        token = match.group("rv") if match.group("roll") is not None else match.group("num")
        values.append(_num(token))
        if match.group("roll") is not None:
            low = _num(match.group("rlo"))
            high = _num(match.group("rhi")) if match.group("rhi") is not None else low
            ranges.append((min(low, high), max(low, high)))
        else:
            ranges.append(None)
        display.append(token)
        template.append("+#" if token[0] in "+-" else "#")
    tail = text[pos:]
    display.append(tail)
    template.append(tail)
    return "".join(display), "".join(template), values, ranges


def normalize_stat_text(text: str, signed: bool = True) -> str:
    """Replace the numbers of a modifier line with ``#`` for stat matching.

    ``"+32% to Fire Resistance (rune)"`` -> ``"+#% to Fire Resistance"``; with ``signed=False`` ->
    ``"#% to Fire Resistance"``. Advanced roll ranges (``12(10-15)``), trailing kind markers and the
    "— Unscalable Value" note are removed first. A negative roll also becomes ``+#`` (the sign lives in
    the value), matching the official trade site's stat text.
    """
    clean, _marker = _strip_markers(text.strip())
    clean = _strip_unscalable(clean, _lexicon("en"))[0]
    template = _scan_stat(clean)[1]
    return template if signed else template.replace("+#", "#")


def stat_key(template: str) -> str:
    """Lookup key for a template: lower-case, unsigned, single spaces."""
    return " ".join(template.replace("+#", "#").lower().split())


def _strip_markers(text: str) -> tuple[str, Optional[str]]:
    kind = None
    changed = True
    while changed:
        changed = False
        for marker, marker_kind in _LINE_MARKERS.items():
            if text.endswith(marker):
                text = text[: -len(marker)]
                kind = kind or marker_kind
                changed = True
    return text, kind


def _strip_unscalable(text: str, lex: _Lexicon) -> tuple[str, bool]:
    for note in (lex.unscalable, "Unscalable Value"):
        if note and text.endswith(note):
            head = text[: -len(note)].rstrip()
            if head.endswith(("—", "–")):
                return head[:-1].rstrip(), True
    return text, False


def _kv(line: str) -> Optional[tuple[str, str]]:
    """Split ``"Label: value"`` at the first colon (ASCII or full-width) into ``(label, value)``.

    None when there is no colon, the label is empty or longer than ``_MAX_LABEL`` characters. Written
    without a regular expression so that a hostile line cannot make it backtrack.
    """
    positions = [index for index in (line.find(":"), line.find("：")) if index >= 0]
    if not positions:
        return None
    index = min(positions)
    label = line[:index].strip()
    if not label or len(label) > _MAX_LABEL:
        return None
    return label, line[index + 1:].strip()


def _header_body(line: str) -> Optional[str]:
    """Inside of an advanced ``{ ... }`` modifier header with single spaces, or None for any other line."""
    if len(line) >= 2 and line[0] == "{" and line[-1] == "}":
        return " ".join(line[1:-1].split())
    return None


# --------------------------------------------------------------------------------------------------
# Recognition
# --------------------------------------------------------------------------------------------------
def _clean_lines(text: str) -> list[str]:
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("﻿", "").replace("\x00", "")
    return [line.rstrip() for line in text.split("\n")]


_HEAD_WINDOW = 4096   # characters is_item_text() inspects


def is_item_text(text: Any) -> bool:
    """True when ``text`` looks like a PoE2 item copy (any supported game language).

    Cheap enough to run on every clipboard change: it looks for a ``Rarity:`` line among the first lines
    followed by a name line. Chat messages, URLs, trade whispers and arbitrary text return False.
    """
    if not isinstance(text, str) or len(text) < 12:
        return False
    # Only the head decides, so the gate stays O(1) on a huge clipboard. Four non-blank lines of a real
    # item never exceed a few hundred characters; the window is generous for padded or hostile input.
    lines = [line for line in _clean_lines(text[:_HEAD_WINDOW]) if line.strip()][:4]
    for index, line in enumerate(lines[:3]):
        line = line.strip()
        if _SEPARATOR_RE.match(line):
            return False            # the rarity line belongs to the first section
        if _RARITY_LINE_RE.match(line):
            return index + 1 < len(lines) and not _SEPARATOR_RE.match(lines[index + 1].strip())
    return False


def classify_text(text: Any) -> str:
    """``"item"``, ``"empty"`` (None, empty or whitespace) or ``"unrelated"`` — drives the copy prompt."""
    if text is None or not isinstance(text, str) or not text.strip():
        return "empty"
    return "item" if is_item_text(text) else "unrelated"


def try_parse_item(text: Any, locale: Optional[str] = None) -> Optional[ParsedItem]:
    """Like :func:`parse_item` but returns None instead of raising when the text is not an item."""
    try:
        return parse_item(text, locale)
    except ItemParseError:
        return None


# --------------------------------------------------------------------------------------------------
# Parser
# --------------------------------------------------------------------------------------------------
def parse_item(text: str, locale: Optional[str] = None) -> ParsedItem:
    """Parse item text copied from the game.

    ``locale`` is an optional hint (``"en"``, ``"de"`` ... see :func:`supported_locales`); the language is
    detected from the ``Rarity:`` line either way and stored in ``ParsedItem.locale``.
    Raises :class:`ItemParseError` when the text is not an item. Never raises for unknown content inside
    an item: such lines are kept in ``unknown_sections`` / ``unresolved_lines``.
    """
    if not isinstance(text, str):
        raise ItemParseError("item text must be a string")
    if not is_item_text(text):
        raise ItemParseError("text does not look like a Path of Exile 2 item")
    return _Parser(text, locale).run()


class _Parser:
    def __init__(self, text: str, locale: Optional[str]):
        self.item = ParsedItem(raw=text)
        self.hint = locale
        sections: list[list[str]] = [[]]
        for line in _clean_lines(text):
            stripped = line.strip()
            if _SEPARATOR_RE.match(stripped):
                sections.append([])
            elif stripped:
                sections[-1].append(stripped)
        self.sections = [section for section in sections if section]
        self.lex = _lexicon("en")
        self.plain: list[list[str]] = []        # sections decided after the walk
        self.seen_item_level = False
        self.seen_modifiers = False
        self.explicit_seen = False
        self.group = -1

    # ---- driver ---------------------------------------------------------------------------------
    def run(self) -> ParsedItem:
        item = self.item
        rest = self._header()
        for index, section in enumerate(rest):
            self._section(section, first=index == 0)
        self._resolve_plain()
        self._finish()
        return item

    def _label(self, line: str) -> tuple[Optional[str], str]:
        pair = _kv(line)
        return pair if pair else (None, line)

    # ---- header ---------------------------------------------------------------------------------
    def _header(self) -> list[list[str]]:
        item = self.item
        sections = self.sections
        head = sections[0]
        rarity_index = next((i for i, line in enumerate(head[:3]) if _RARITY_LINE_RE.match(line)), None)
        if rarity_index is None:
            raise ItemParseError("no rarity line")
        label, value = self._label(head[rarity_index])
        candidates = _RARITY_LABELS.get(label or "", ["en"])
        code = self.hint if self.hint in candidates else candidates[0]
        if len(candidates) > 1 and rarity_index > 0:
            class_label = self._label(head[0])[0]
            for candidate in candidates:
                if _LEXICON_DATA[candidate]["ITEM_CLASS"] == class_label:
                    code = candidate
                    break
        self.lex = lex = _lexicon(code)
        item.locale = code
        item.rarity = lex.rarities.get(value, value)
        for line in head[:rarity_index]:
            label, value = self._label(line)
            if label == lex.item_class_label:
                item.item_class = value
            else:
                item.unresolved_lines.append(line)
        names = head[rarity_index + 1:]
        rest = sections[1:]
        cannot_use = lex.cannot_use.rstrip(".")
        if cannot_use and any(name.rstrip(".") == cannot_use for name in names):
            item.flags.unusable = True
            names = [name for name in names if name.rstrip(".") != cannot_use]
            if not names and rest:          # the warning pushes the name into its own section
                names, rest = rest[0], rest[1:]
        if not names:
            pass                            # only the "cannot use" warning followed the rarity: name stays None
        elif len(names) >= 2:
            item.name, item.base_type = names[0], names[1]
            item.unresolved_lines.extend(names[2:])
        else:
            item.name = item.base_type = names[0]
        if item.item_class:
            item.category = _CLASS_CATEGORY.get(item.item_class)
        if item.category is None:
            item.category = {"Gem": "gem", "Currency": "currency"}.get(item.rarity or "")
        return rest

    # ---- one section ----------------------------------------------------------------------------
    def _section(self, section: list[str], first: bool) -> None:
        item, lex = self.item, self.lex
        # status lines: Corrupted / Mirrored / Unidentified ...
        if all(self._flag(line, probe=True) for line in section):
            for line in section:
                self._flag(line)
            return
        label, value = self._label(section[0])
        if label == lex.note_label and len(section) == 1:
            item.note = value
            match = _PRICE_RE.match(value)
            if match:
                amount = _fraction(match.group(2))
                if amount is not None:
                    item.price = Price(match.group(1), amount, match.group(3))
            return
        if label in (lex.requires_label, lex.requirements_label, "Support Requirements") or \
                section[0].rstrip(_COLON + " ") == lex.requirements_label:
            self._requirements(section)
            return
        if label == lex.sockets_label and len(section) == 1:
            item.sockets = value.split()
            return
        level_lines = [line for line in section if self._label(line)[0] == lex.item_level_label]
        if level_lines:
            found = _INT_RE.search(self._label(level_lines[0])[1])
            item.item_level = int(found.group()) if found else None
            self.seen_item_level = True
            for line in section:
                if line not in level_lines:
                    self._property(line)
            return
        if any(_header_body(line) is not None for line in section):
            self._advanced(section)
            return
        if any(self._marker(line) or self._is_skill(line) for line in section):
            self._marked(section)
            return
        if self._is_property_section(section, first):
            for position, line in enumerate(section):
                if item.category == "gem" and position == 0 and not _kv(line) and first:
                    item.gem_tags = [tag.strip() for tag in line.split(",") if tag.strip()]
                    item.properties.append(Property(name=line, raw=line))
                else:
                    self._property(line)
            return
        self.plain.append(section)

    def _flag(self, line: str, probe: bool = False) -> bool:
        flags, lex = self.item.flags, self.lex
        name = lex.flags.get(line)
        if name:
            if not probe:
                setattr(flags, name, True)
                if name == "twice_corrupted":
                    flags.corrupted = True
            return True
        match = lex.unidentified_re.match(line)
        if match:
            if not probe:
                flags.unidentified = True
                tier = match.groupdict().get("tier")
                flags.unidentified_tier = int(tier) if tier else None
            return True
        return False

    def _marker(self, line: str) -> Optional[str]:
        return _strip_markers(_strip_unscalable(line, self.lex)[0])[1]

    def _is_skill(self, line: str) -> bool:
        return self._label(line)[0] == self.lex.grants_skill_label

    def _is_property_section(self, section: list[str], first: bool) -> bool:
        if self.seen_item_level or self.seen_modifiers or self.plain:
            return False
        if first:
            return self.item.rarity == "Gem" or any(self._looks_like_property(line) for line in section)
        if self.item.category == "gem":
            return False
        label = self._label(section[0])[0]
        return label in self.lex.properties

    def _looks_like_property(self, line: str) -> bool:
        pair = _kv(line)
        if pair and pair[1] and len(pair[0]) <= 40 and not any(char.isdigit() for char in pair[0]):
            return True
        return bool(_FLASK_RECOVERS_RE.match(_PAREN_MARK_RE.sub("", line)) or
                    _FLASK_CONSUMES_RE.match(_PAREN_MARK_RE.sub("", line)) or
                    _FLASK_CURRENT_RE.match(line) or _FLASK_LASTS_RE.match(_PAREN_MARK_RE.sub("", line)))

    # ---- properties -----------------------------------------------------------------------------
    def _property(self, line: str) -> None:
        item, lex = self.item, self.lex
        augmented = "(augmented)" in line
        bare = _PAREN_MARK_RE.sub("", line)
        flask = self._flask_line(bare)
        if flask:
            item.properties.append(Property(name=flask, text=bare, values=[_num(v) for v in _NUM_RE.findall(bare)],
                                            augmented=augmented, raw=line))
            return
        pair = _kv(bare)
        if not pair or not pair[1]:
            item.properties.append(Property(name=bare, values=[], augmented=augmented, raw=line))
            return
        label, value = pair
        name = lex.properties.get(label, label)
        quality_type = None
        if name not in lex.properties.values():
            # "Quality (Fire Modifiers): +20%" style labels
            sub = re.match(r"^(.*?)\s*\((.+)\)$", label)
            if sub and lex.properties.get(sub.group(1)) == "Quality":
                name, quality_type = "Quality", sub.group(2)
        values = [_num(v) for v in _NUM_RE.findall(value)]
        prop = Property(name=name if not quality_type else f"Quality ({quality_type})", text=value, values=values,
                        augmented=augmented, raw=line)
        item.properties.append(prop)
        first = values[0] if values else None
        if name == "Quality" and not quality_type:
            item.quality = first
        elif name == "Armour":
            item.armour = first
        elif name == "Evasion Rating":
            item.evasion = first
        elif name == "Energy Shield":
            item.energy_shield = first
        elif name == "Runic Ward":
            item.runic_ward = first
        elif name == "Block chance":
            item.block_chance = first
        elif name == "Spirit":
            item.spirit = first
        elif name in ("Critical Hit Chance", "Critical Strike Chance"):
            item.crit_chance = first
        elif name == "Attacks per Second":
            item.attacks_per_second = first
        elif name == "Reload Time":
            item.reload_time = first
        elif name == "Stack Size":
            parts = [p for p in re.split(r"\s*/\s*", value) if p]
            numbers = [_NUM_RE.search(p) for p in parts]
            if numbers and numbers[0]:
                item.stack_size = int(_num(numbers[0].group()))
            if len(numbers) > 1 and numbers[1]:
                item.stack_max = int(_num(numbers[1].group()))
        elif name == "Waystone Tier" and first is not None:
            item.waystone_tier = int(first)
        elif name == "Level" and first is not None:
            item.gem_level = int(first)
        elif name == "Area Level" and first is not None:
            item.area_level = int(first)
        elif name == "Charm Slots" and first is not None:
            item.charm_slots = int(first)
        elif name in _DAMAGE_ELEMENTS:
            found = _DAMAGE_RANGE_RE.search(value)
            if found:
                item.damage[_DAMAGE_ELEMENTS[name]] = DamageRange(_num(found.group(1)), _num(found.group(2)))
        elif name == "Elemental Damage":
            for low, high, element in _DAMAGE_RANGE_RE.findall(value):
                if element in ("fire", "cold", "lightning", "chaos"):
                    item.damage[element] = DamageRange(_num(low), _num(high))

    def _flask_line(self, bare: str) -> Optional[str]:
        item = self.item
        for pattern, name in ((_FLASK_RECOVERS_RE, "Recovers"), (_FLASK_CONSUMES_RE, "Consumes"),
                              (_FLASK_CURRENT_RE, "Currently has"), (_FLASK_LASTS_RE, "Lasts")):
            match = pattern.match(bare)
            if not match:
                continue
            info = item.flask = item.flask or FlaskInfo()
            if name == "Recovers":
                info.recovery_amount = _num(match.group(1))
                info.recovery_resource = match.group(2)
                info.recovery_seconds = _num(match.group(3))
            elif name == "Consumes":
                info.charges_per_use, info.charges_max = _num(match.group(1)), _num(match.group(2))
            elif name == "Currently has":
                info.charges_current = _num(match.group(1))
            else:
                info.duration_seconds = _num(match.group(1))
            return name
        return None

    # ---- requirements ---------------------------------------------------------------------------
    def _requirements(self, section: list[str]) -> None:
        req, lex = self.item.requirements, self.lex
        for line in section:
            req.raw.append(line)
            label, value = self._label(line)
            if label == "Support Requirements":
                for part in value.split(","):
                    number = _INT_RE.search(part)
                    word = re.sub(r"[\d+\s]", "", part).lower()
                    target = lex.requirement_words.get(word)
                    if number and target:
                        req.support[target] = int(number.group())
                    else:
                        req.other.append(part.strip())
                continue
            if line.rstrip(_COLON + " ") == lex.requirements_label:
                continue                                     # "Requirements:" block heading
            if label == lex.requires_label:
                parts = [part.strip() for part in value.split(",")]
            else:
                parts = [line]                               # "Level: 28" / "Int: 133 (unmet)" block rows
            for part in parts:
                if part:
                    self._requirement_part(part)

    def _requirement_part(self, part: str) -> None:
        req, lex = self.item.requirements, self.lex
        unmet, augmented = "(unmet)" in part, "(augmented)" in part
        bare = _PAREN_MARK_RE.sub("", part)
        number = _INT_RE.search(bare)
        word = re.sub(r"[\d:：,.]", " ", bare).strip().lower()
        target = lex.requirement_words.get(word)
        if not number or not target:
            req.other.append(bare.strip())
            return
        setattr(req, target, int(number.group()))
        if unmet:
            req.unmet.append(target)
        if augmented:
            req.augmented.append(target)

    # ---- modifiers ------------------------------------------------------------------------------
    def _modifier(self, line: str, kind: str, **info: Any) -> Modifier:
        text, unscalable = _strip_unscalable(line, self.lex)
        text, marker_kind = _strip_markers(text)
        if marker_kind and (kind == "explicit" or (kind in EXPLICIT_KINDS and marker_kind == "fractured")):
            # a line marker is more specific than the section default ("... (fractured)" under a Prefix header)
            kind = marker_kind
        if self._is_skill(text):
            kind = "skill"
        slot = self.lex.unrevealed.get(text) or _lexicon("en").unrevealed.get(text)
        if slot and kind in EXPLICIT_KINDS:
            # unrevealed desecrated modifier: no stat yet, but it occupies a prefix/suffix slot
            info = dict(info, generation=info.get("generation") or slot)
            mod = Modifier(kind="desecrated", text=text, raw=line, template=text, unrevealed=True, **info)
            self.item.modifiers.append(mod)
            self.seen_modifiers = self.explicit_seen = True
            return mod
        display, template, values, ranges = _scan_stat(text)
        mod = Modifier(kind=kind, text=display, raw=line, template=template, values=values, ranges=ranges,
                       unscalable=unscalable, **info)
        self.item.modifiers.append(mod)
        self.seen_modifiers = True
        if kind in EXPLICIT_KINDS:
            self.explicit_seen = True
        uses = _USES_RE.match(display)
        if uses and kind == "implicit":
            self.item.uses_remaining = int(uses.group(1))
        return mod

    def _advanced(self, section: list[str]) -> None:
        self.item.format = "advanced"
        info: Optional[dict[str, Any]] = None
        kind = "explicit"
        for line in section:
            header = _header_body(line)
            if header is not None:
                self.group += 1
                kind, info = self._parse_header(header, line)
                info["group"] = self.group
                continue
            if info is None:                      # line before any header: fall back on its own marker
                self._modifier(line, self._marker(line) or "explicit")
            else:
                self._modifier(line, kind, **info)

    def _parse_header(self, body: str, raw: str) -> tuple[str, dict[str, Any]]:
        lex = self.lex
        parts = _DASH_SPLIT_RE.split(body)
        info: dict[str, Any] = {"header": raw, "tags": [], "generation": None, "name": None, "tier": None,
                                "rank": None, "magnitude_bonus": None}
        kind = "explicit"
        match = lex.modifier_line_re.match(parts[0].strip())
        type_text = parts[0].strip()
        extra = ""
        if match:
            groups = match.groupdict()
            type_text = (groups.get("type") or "").strip()
            info["name"] = groups.get("name")
            info["tier"] = int(groups["tier"]) if groups.get("tier") else None
            info["rank"] = int(groups["rank"]) if groups.get("rank") else None
            extra = (groups.get("type2") or "").strip()      # Spanish puts the flag after the name
        # a header without a quoted name lets the type swallow "(Tier: 1)": peel such groups off again
        numbers: list[int] = []
        while True:
            trailing = _HEADER_NUMBER_RE.search(type_text)
            if not trailing:
                break
            type_text = type_text[:trailing.start()]
            numbers.insert(0, int(trailing.group("number")))
        if numbers and info["tier"] is None:
            info["tier"] = numbers[0]
            if len(numbers) > 1 and info["rank"] is None:
                info["rank"] = numbers[1]
        found: list[str] = []
        changed = True
        while changed:
            changed = False
            for flag, flag_kind in lex.header_flags:
                if type_text == flag or type_text.startswith(flag + " "):
                    type_text = type_text[len(flag):].strip()
                    found.append(flag_kind)
                    changed = True
        found.extend(flag_kind for flag, flag_kind in lex.header_flags if extra.startswith(flag))
        # fractured wins over desecrated/crafted: the fracture is what locks the modifier
        override = "fractured" if "fractured" in found else (found[0] if found else None)
        known = lex.header_types.get(type_text)
        if known:
            kind, info["generation"] = known
        if override and kind in EXPLICIT_KINDS:
            kind = override
        for part in parts[1:]:
            part = part.strip()
            bonus = lex.increased_re.match(part)
            if bonus and _NUM_RE.fullmatch(bonus.group(1).strip() or "x"):
                info["magnitude_bonus"] = _num(bonus.group(1).strip())
            elif part:
                info["tags"].extend(tag.strip() for tag in part.split(",") if tag.strip())
        return kind, info

    def _marked(self, section: list[str]) -> None:
        """Simple-format section in which at least one line carries a kind marker or grants a skill."""
        kinds = {self._marker(line) for line in section} - {None}
        has_skill = any(self._is_skill(line) for line in section)
        explicit_family = bool(kinds) and kinds <= set(EXPLICIT_KINDS) and not has_skill
        for line in section:
            marker = self._marker(line)
            if self._is_skill(line):
                self._modifier(line, "skill")
            elif marker:
                self._modifier(line, marker)
            elif explicit_family:
                self._modifier(line, "explicit")
            else:
                self.item.unresolved_lines.append(line)

    # ---- sections that need the whole picture -----------------------------------------------------
    def _is_help(self, section: list[str], last: bool) -> bool:
        if section[0].startswith(_HELP_PREFIXES):
            return True
        return self.lex.code != "en" and last and section[-1].endswith((".", "。"))

    def _resolve_plain(self) -> None:
        item = self.item
        plain = self.plain
        remaining: list[list[str]] = []
        for index, section in enumerate(plain):
            if self._is_help(section, last=index == len(plain) - 1):
                text = "\n".join(section)
                item.help_text = f"{item.help_text}\n{text}" if item.help_text else text
            else:
                remaining.append(section)
        if item.rarity in ("Gem", "Currency", "Quest", "Divination Card") or item.category in ("gem", "currency"):
            item.description = remaining
            if item.category == "socketable":
                self._socketable_effects(remaining)
            return
        if item.flags.unidentified or item.rarity == "Normal" or item.rarity not in ("Magic", "Rare", "Unique"):
            self._take_base_flavour(remaining)
            item.unknown_sections.extend(remaining)
            return
        if item.rarity == "Unique":
            if not self.explicit_seen and remaining:
                if len(remaining) >= 2 or _looks_like_modifiers(remaining[0]):
                    for line in remaining.pop(0):
                        self._modifier(line, "explicit")
            if remaining:
                item.flavour_text = "\n".join(remaining.pop(0))
        else:
            if not self.explicit_seen and remaining and _looks_like_modifiers(remaining[0]):
                for line in remaining.pop(0):
                    self._modifier(line, "explicit")
            self._take_base_flavour(remaining)
        item.unknown_sections.extend(remaining)

    def _take_base_flavour(self, remaining: list[list[str]]) -> None:
        """Some bases print lore under the modifiers (``We grasp the eternal unborn...``). Take the first
        prose section (no digits, ends a sentence) as flavour text; anything else stays unknown."""
        if self.item.flavour_text is not None:
            return
        for index, section in enumerate(remaining):
            if not any(_INT_RE.search(line) for line in section) and \
                    section[-1].rstrip().endswith((".", "!", "?", "…", '"', "'", "。")):
                self.item.flavour_text = "\n".join(remaining.pop(index))
                return

    def _socketable_effects(self, sections: list[list[str]]) -> None:
        """Rune / soul core effect lines: ``Gloves: +12% to Fire Resistance``."""
        for section in sections:
            if not all(_kv(line) for line in section):
                continue
            for line in section:
                target, effect = self._label(line)
                display, template, values, ranges = _scan_stat(effect)
                self.item.modifiers.append(Modifier(kind="rune", text=display, raw=line, template=template,
                                                    values=values, ranges=ranges, target=target))

    # ---- post-processing ------------------------------------------------------------------------
    def _finish(self) -> None:
        item, lex = self.item, self.lex
        single = item.name == item.base_type
        base = item.base_type or ""
        suffix = _PAREN_SUFFIX_RE.search(base)
        if suffix and (single or item.category == "waystone"):
            # "Waystone (Tier 14)", "Uncut Skill Gem (Level 19)"
            number = int(suffix.group("number"))
            if suffix.group("word") == "Tier":
                if item.waystone_tier is None and item.category in ("waystone", None):
                    item.waystone_tier = number
            elif item.gem_level is None:
                item.gem_level = number
            base = base[:suffix.start()]
        elif item.category == "waystone":
            # magic waystone: the affixes wrap the base, "Bountiful Waystone (Tier 15) of Penetration"
            inner = _WAYSTONE_NAME_RE.search(base)
            if inner:
                if item.waystone_tier is None:
                    item.waystone_tier = int(inner.group("number"))
                item.base_type, item.base_type_resolved = inner.group("base"), True
                return
        if single and item.rarity in ("Normal", "Magic", "Rare", "Unique"):
            for quality_prefix in (lex.superior_re, lex.exceptional_re):
                wrapped = quality_prefix.match(base)
                if wrapped:
                    base = wrapped.group(1)
            if item.rarity == "Magic" and not item.flags.unidentified:
                stripped, complete = self._strip_affixes(base)
                base = stripped
                item.base_type_resolved = complete
            if item.rarity in ("Rare", "Unique"):
                item.name = None                 # only the base line is printed (unidentified)
        item.base_type = base or item.base_type

    def _strip_affixes(self, name: str) -> tuple[str, bool]:
        """Remove magic prefix/suffix names known from advanced headers. Returns (base, certain)."""
        if self.item.format != "advanced":
            return name, False
        for mod in self.item.explicits:
            if not mod.name:
                continue
            if mod.generation == "prefix" and name.startswith(mod.name + " "):
                name = name[len(mod.name) + 1:]
            elif mod.generation == "suffix" and name.endswith(" " + mod.name):
                name = name[: -len(mod.name) - 1]
        return name, True


def _looks_like_modifiers(section: list[str]) -> bool:
    """Lone unmarked section of a unique: stat lines carry numbers and never end a sentence."""
    if any(_INT_RE.search(line) for line in section):
        return True
    return not any(line.rstrip().endswith((".", ",", "!", "?", '"', "'", "…")) for line in section)


def _fraction(text: str) -> Optional[float]:
    text = text.replace(",", ".")
    try:
        if "/" in text:
            top, bottom = text.split("/", 1)
            value = float(top) / float(bottom)
        else:
            value = float(text)
    except (ValueError, ZeroDivisionError, OverflowError):
        return None
    return value if math.isfinite(value) else None
