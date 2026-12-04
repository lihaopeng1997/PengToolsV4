# -*- coding: utf-8 -*-
"""Three-level progressive Skill Pack catalog and controlled read-only asset loader.

Level 1: Lightweight metadata catalog (``SkillCatalogEntry`` parsed from YAML frontmatter)
Level 2: On-demand skill body loading (``load_skill``)
Level 3: Strictly contained, read-only reference assets (``read_skill_asset``; zero script execution)
"""

from __future__ import annotations

from .catalog import (
    SKILL_SCOPES,
    SkillCatalogEntry,
    parse_skill_frontmatter,
    scan_skill_catalog,
)
from .loader import (
    ALLOWED_ASSET_EXTENSIONS,
    FORBIDDEN_SCRIPT_EXTENSIONS,
    MAX_ASSET_BYTES,
    MAX_SKILL_BYTES,
    LoadedSkill,
    SkillPackSecurityError,
    list_skill_assets,
    load_skill,
    read_skill_asset,
)

__all__ = [
    'ALLOWED_ASSET_EXTENSIONS',
    'FORBIDDEN_SCRIPT_EXTENSIONS',
    'LoadedSkill',
    'MAX_ASSET_BYTES',
    'MAX_SKILL_BYTES',
    'SKILL_SCOPES',
    'SkillCatalogEntry',
    'SkillPackSecurityError',
    'list_skill_assets',
    'load_skill',
    'parse_skill_frontmatter',
    'read_skill_asset',
    'scan_skill_catalog',
]
