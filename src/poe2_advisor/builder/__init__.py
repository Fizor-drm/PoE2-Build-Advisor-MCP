"""PoE2 Phase A build creation and editing domain package."""

from .editor import (
    apply_config_xml,
    apply_gear_xml,
    apply_quest_and_spirit_config,
    apply_skills_xml,
    apply_tree_xml,
    build_empty_xml,
    ensure_pinned_enemy_level_xml,
    serialize_xml,
    verify_gear_template_applied,
)
from .index import AscendancyInfo, AttrName, ClassInfo, GameIndex, GemInfo, NodeInfo, QuestRewardInfo
from .templates import (
    GearTemplateName,
    load_template_catalog,
    render_template_items,
    resolve_weapon_type,
    select_level_band,
)
from .tree import (
    SpecTreeState,
    TreeOpPlan,
    apply_tree_op,
    extract_spec_state,
    resolve_auto_overrides,
    validate_node_overrides,
)

__all__ = [
    "AscendancyInfo",
    "AttrName",
    "ClassInfo",
    "GameIndex",
    "GearTemplateName",
    "GemInfo",
    "NodeInfo",
    "QuestRewardInfo",
    "SpecTreeState",
    "TreeOpPlan",
    "apply_config_xml",
    "apply_gear_xml",
    "apply_quest_and_spirit_config",
    "apply_skills_xml",
    "apply_tree_op",
    "apply_tree_xml",
    "build_empty_xml",
    "ensure_pinned_enemy_level_xml",
    "extract_spec_state",
    "load_template_catalog",
    "render_template_items",
    "resolve_auto_overrides",
    "resolve_weapon_type",
    "select_level_band",
    "serialize_xml",
    "validate_node_overrides",
    "verify_gear_template_applied",
]
