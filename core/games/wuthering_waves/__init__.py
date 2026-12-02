"""《鸣潮》游戏适配器包。"""

from .adapter import WutheringWavesAdapter
from .parser import (
    CANONICAL_SKILLS,
    CATALOGUE_API_URL,
    ELEMENT_KEY_MAP,
    HOME_URL,
    MATERIAL_RARITY_KEYWORDS,
    SCHEMA_VERSION,
    SKILL_ATTR_MAP,
    is_char_missing_data,
    parse_character_bundle,
)

__all__ = [
    "CANONICAL_SKILLS",
    "CATALOGUE_API_URL",
    "ELEMENT_KEY_MAP",
    "HOME_URL",
    "MATERIAL_RARITY_KEYWORDS",
    "SCHEMA_VERSION",
    "SKILL_ATTR_MAP",
    "WutheringWavesAdapter",
    "is_char_missing_data",
    "parse_character_bundle",
]
