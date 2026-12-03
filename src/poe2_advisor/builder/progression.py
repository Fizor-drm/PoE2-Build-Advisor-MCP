"""Phase C build progression snapshots, bounded store, PoB encoding, and typed diffs."""

from __future__ import annotations

import base64
import json
import math
import re
import zlib
from dataclasses import dataclass
from typing import Any, Literal
from xml.etree import ElementTree as ET

from ..build import Build, Stats, active, index as parse_positive_int, number as parse_number
from ..codec import MAX_CODE, MAX_XML, InputError, too_large
from ..results import (
    BudgetOverrides,
    ConfigFieldChange,
    MainSkillSnapshot,
    NodeOverrideChange,
    NodeScope,
    NodeScopeChange,
    PointBudget,
    PointBudgets,
    ProgressionDiff,
    ProgressionSnapshotEntry,
    SkillGemChange,
    SkillGemSnapshot,
    SkillGroupDiff,
    SkillGroupSnapshot,
    SkillsDiff,
    SnapshotCreated,
    SnapshotNodeOverrideEntry,
    StatDelta,
    StatsDiff,
    TreeNodeRef,
)
from .index import AttrName, ClassInfo, GameIndex
from .tree import SpecTreeState

MAX_SNAPSHOTS = 32
MAX_LABEL_LENGTH = 120

_INT_RE = re.compile(r"-?[0-9]{1,9}")

_SCALAR_STAT_FIELDS: tuple[str, ...] = (
    "full_dps",
    "total_ehp",
    "life",
    "energy_shield",
    "mana",
    "spirit",
    "spirit_unreserved",
    "armour",
    "evasion",
    "block",
    "movement_speed",
    "crit_chance",
    "crit_multi",
)


def encode_pob_code(xml: str) -> str:
    """Encode PoB2 XML into the standard PoB2 share code, enforcing codec size limits."""
    raw = xml.encode("utf-8")
    if len(raw) > MAX_XML:
        raise too_large(MAX_XML)
    code = base64.urlsafe_b64encode(zlib.compress(raw)).decode("ascii")
    if len(code) > MAX_CODE:
        raise too_large(MAX_CODE)
    return code


@dataclass(frozen=True)
class CapturedNode:
    id: int
    name: str
    node_type: str


@dataclass(frozen=True)
class CapturedGem:
    name: str | None
    level: int | None
    quality: int | None
    enabled: bool


@dataclass(frozen=True)
class CapturedSkillGroup:
    index: int
    label: str
    enabled: bool
    is_main: bool
    main_active_skill_index: int | None
    weapon_set: Literal[1, 2] | None
    slot: str | None
    gems: tuple[CapturedGem, ...]


@dataclass(frozen=True)
class CapturedMainSkill:
    group_index: int | None
    group_label: str | None
    group_occurrence: int | None
    main_active_skill_index: int | None
    skill_name: str | None


@dataclass(frozen=True)
class BuildSnapshot:
    snapshot_id: str
    label: str
    slot: str
    patch: str
    league: str
    source: str
    xml: str
    character_class: str
    ascendancy: str | None
    level: int | None
    act: int | None
    bonus_points: int | None
    bonus_spirit: int | None
    tree_version: str
    points_passive: tuple[int, int]
    points_ascendancy: tuple[int, int]
    points_weapon_set: tuple[int, int]
    allocated_nodes: tuple[CapturedNode, ...]
    weapon_set_1_nodes: tuple[CapturedNode, ...]
    weapon_set_2_nodes: tuple[CapturedNode, ...]
    node_scopes: tuple[tuple[int, NodeScope], ...]
    node_overrides: tuple[tuple[int, str, AttrName, bool | None], ...]
    gear_template: str | None
    weapon_type: str | None
    level_band: int | None
    gear_customized: bool | None
    main_skill: CapturedMainSkill
    skill_groups: tuple[CapturedSkillGroup, ...]
    config_placeholders_json: str
    stats_json: str
    warnings: tuple[str, ...]

    def stats_model(self) -> Stats:
        return Stats.model_validate_json(self.stats_json)

    def config_placeholders_dict(self) -> dict[str, bool | float | str]:
        return json.loads(self.config_placeholders_json)

    def points_model(self) -> PointBudgets:
        return PointBudgets(
            passive=PointBudget(used=self.points_passive[0], available=self.points_passive[1]),
            ascendancy=PointBudget(used=self.points_ascendancy[0], available=self.points_ascendancy[1]),
            weapon_set=PointBudget(used=self.points_weapon_set[0], available=self.points_weapon_set[1]),
        )

    def budget_overrides_model(self) -> BudgetOverrides:
        return BudgetOverrides(
            act=self.act,
            bonus_points=self.bonus_points,
            bonus_spirit=self.bonus_spirit,
        )

    def node_overrides_model(self) -> dict[str, SnapshotNodeOverrideEntry]:
        return {
            str(nid): SnapshotNodeOverrideEntry(attr=attr, auto=is_auto)
            for nid, _name, attr, is_auto in self.node_overrides
        }

    def allocated_nodes_model(self) -> list[TreeNodeRef]:
        return [TreeNodeRef(id=n.id, name=n.name, type=n.node_type) for n in self.allocated_nodes]

    def weapon_set_1_nodes_model(self) -> list[TreeNodeRef]:
        return [TreeNodeRef(id=n.id, name=n.name, type=n.node_type) for n in self.weapon_set_1_nodes]

    def weapon_set_2_nodes_model(self) -> list[TreeNodeRef]:
        return [TreeNodeRef(id=n.id, name=n.name, type=n.node_type) for n in self.weapon_set_2_nodes]

    def main_skill_model(self) -> MainSkillSnapshot:
        return MainSkillSnapshot(
            group_index=self.main_skill.group_index,
            group_label=self.main_skill.group_label,
            group_occurrence=self.main_skill.group_occurrence,
            main_active_skill_index=self.main_skill.main_active_skill_index,
            skill_name=self.main_skill.skill_name,
        )

    def skill_groups_model(self) -> list[SkillGroupSnapshot]:
        return [_to_skill_group_model(g) for g in self.skill_groups]


def _to_gem_model(gem: CapturedGem) -> SkillGemSnapshot:
    return SkillGemSnapshot(
        name=gem.name,
        level=gem.level,
        quality=gem.quality,
        enabled=gem.enabled,
    )


def _to_skill_group_model(group: CapturedSkillGroup) -> SkillGroupSnapshot:
    return SkillGroupSnapshot(
        index=group.index,
        label=group.label,
        enabled=group.enabled,
        is_main=group.is_main,
        main_active_skill_index=group.main_active_skill_index,
        weapon_set=group.weapon_set,
        slot=group.slot,
        gems=[_to_gem_model(g) for g in group.gems],
    )


def _parse_optional_int(value: str | None, *, min_value: int = 0) -> int | None:
    if value is None:
        return None
    stripped = value.strip()
    if not _INT_RE.fullmatch(stripped):
        return None
    parsed = int(stripped)
    return parsed if parsed >= min_value else None


def _weapon_set_from_slot(slot_attr: str | None) -> Literal[1, 2] | None:
    if slot_attr in ("Weapon 1", "Weapon 2"):
        return 1
    if slot_attr in ("Weapon 1 Swap", "Weapon 2 Swap"):
        return 2
    return None


def _resolve_certain_main_skill(
    *,
    main_active_skill_index: int | None,
    group_enabled: bool,
    gems: list[CapturedGem],
    index: GameIndex,
) -> str | None:
    """Resolve main active skill name only when deterministically provable without guessing expanded effects.

    PoB2's mainActiveSkill indexes the expanded active granted-effect list (multi-effect gems like
    Infernal Cry expand to multiple entries, and support gems like Impending Doom can grant an
    active effect such as Doom Blast before subsequent active gems). Without expanded effect
    metadata, only index == 1 whose first enabled gem is a recognized non-support gem can be
    proven; any preceding enabled support gem, unrecognized gem, or index != 1 returns None while
    preserving main_active_skill_index verbatim.
    """
    if not group_enabled or main_active_skill_index != 1:
        return None

    for gem in gems:
        if not gem.enabled:
            continue
        if not gem.name:
            return None
        info = index.gems_by_name.get(gem.name.strip().lower())
        if info is None or info.support:
            return None
        return gem.name

    return None


def extract_skills_from_xml(
    root: ET.Element,
    index: GameIndex,
) -> tuple[CapturedMainSkill, tuple[CapturedSkillGroup, ...]]:
    """Extract real active SkillSet groups and main skill from PoB2 XML without fabrication."""
    skills_el = active(root, "Skills", "SkillSet", "activeSkillSet", [])
    raw_groups = (
        [el for el in skills_el.findall("Skill") if el.get("removed") != "true"]
        if skills_el is not None
        else []
    )
    header = root.find("Build")
    raw_main_ix = parse_positive_int(header.get("mainSocketGroup", "1")) if header is not None else None
    valid_main_ix = raw_main_ix if raw_main_ix is not None and 1 <= raw_main_ix <= len(raw_groups) else None

    captured_groups: list[CapturedSkillGroup] = []
    label_counts: dict[str, int] = {}
    main_label: str | None = None
    main_occurrence: int | None = None
    main_active_ix_out: int | None = None
    main_skill_name: str | None = None

    for idx_g, sk_el in enumerate(raw_groups, 1):
        label = sk_el.get("label") or ""
        norm_label = label.strip().lower()
        occ: int | None = None
        if norm_label:
            occ = label_counts.get(norm_label, 0)
            label_counts[norm_label] = occ + 1

        enabled = sk_el.get("enabled", "true") != "false"
        slot_attr = sk_el.get("slot") or None
        weapon_set = _weapon_set_from_slot(slot_attr)
        main_active_ix = _parse_optional_int(sk_el.get("mainActiveSkill"), min_value=1)
        is_main = valid_main_ix == idx_g

        gems: list[CapturedGem] = []
        for gem_el in sk_el.findall("Gem"):
            raw_name = gem_el.get("nameSpec") or gem_el.get("skillId") or None
            gems.append(
                CapturedGem(
                    name=raw_name,
                    level=_parse_optional_int(gem_el.get("level"), min_value=1),
                    quality=_parse_optional_int(gem_el.get("quality"), min_value=0),
                    enabled=gem_el.get("enabled", "true") != "false",
                )
            )

        captured_groups.append(
            CapturedSkillGroup(
                index=idx_g,
                label=label,
                enabled=enabled,
                is_main=is_main,
                main_active_skill_index=main_active_ix,
                weapon_set=weapon_set,
                slot=slot_attr,
                gems=tuple(gems),
            )
        )

        if is_main:
            main_label = label
            main_occurrence = occ
            main_active_ix_out = main_active_ix
            main_skill_name = _resolve_certain_main_skill(
                main_active_skill_index=main_active_ix,
                group_enabled=enabled,
                gems=gems,
                index=index,
            )

    if valid_main_ix is None:
        return (
            CapturedMainSkill(
                group_index=None,
                group_label=None,
                group_occurrence=None,
                main_active_skill_index=None,
                skill_name=None,
            ),
            tuple(captured_groups),
        )

    return (
        CapturedMainSkill(
            group_index=valid_main_ix,
            group_label=main_label,
            group_occurrence=main_occurrence,
            main_active_skill_index=main_active_ix_out,
            skill_name=main_skill_name,
        ),
        tuple(captured_groups),
    )


def extract_config_placeholders(root: ET.Element) -> dict[str, bool | float | str]:
    """Extract active ConfigSet <Placeholder> elements separately from <Input>."""
    config = active(root, "Config", "ConfigSet", "activeConfigSet", [])
    placeholders: dict[str, bool | float | str] = {}
    for entry in config.findall("Placeholder") if config is not None else ():
        name = entry.get("name")
        if not name:
            continue
        if entry.get("boolean") in ("true", "false"):
            placeholders[name] = entry.get("boolean") == "true"
        elif (val := parse_number(entry.get("number"))) is not None:
            placeholders[name] = val
        elif (raw_str := entry.get("string")) is not None:
            placeholders[name] = raw_str
    return placeholders


def _node_scope(nid: int, spec_state: SpecTreeState) -> NodeScope:
    in_ws1 = nid in spec_state.weapon_set_1
    in_ws2 = nid in spec_state.weapon_set_2
    if in_ws1 and in_ws2:
        return "weapon_set_both"
    if in_ws1:
        return "weapon_set_1"
    if in_ws2:
        return "weapon_set_2"
    if nid in spec_state.normal_nodes:
        return "normal"
    return "other"


def _make_captured_node(nid: int, index: GameIndex) -> CapturedNode:
    node = index.nodes.get(nid)
    if node is not None:
        return CapturedNode(id=nid, name=node.name, node_type=node.node_type)
    return CapturedNode(id=nid, name=f"Node {nid}", node_type="unknown")


def resolve_snapshot_overrides(
    build: Build,
    spec_state: SpecTreeState,
    all_node_ids: list[int],
    index: GameIndex,
) -> tuple[tuple[int, str, AttrName, bool | None], ...]:
    """Resolve attribute overrides for all allocated nodes (normal + weapon sets) with honest auto provenance."""
    out: list[tuple[int, str, AttrName, bool | None]] = []
    for nid in all_node_ids:
        xml_attr = spec_state.existing_overrides.get(nid)
        node = index.nodes.get(nid)
        node_name = node.name if node is not None else f"Node {nid}"

        if nid in spec_state.normal_nodes and nid in build.resolved_overrides:
            res_attr, is_auto = build.resolved_overrides[nid]
            if xml_attr is None or xml_attr == res_attr:
                out.append((nid, node_name, res_attr, bool(is_auto)))  # type: ignore[arg-type]
            else:
                out.append((nid, node_name, xml_attr, None))
        elif nid in spec_state.normal_nodes and nid in build.manual_overrides:
            man_attr = build.manual_overrides[nid]
            if xml_attr is None or xml_attr == man_attr:
                out.append((nid, node_name, man_attr, False))  # type: ignore[arg-type]
            else:
                out.append((nid, node_name, xml_attr, None))
        elif xml_attr is not None:
            # Loaded from XML or weapon-set override without session provenance: auto is unknown (None).
            out.append((nid, node_name, xml_attr, None))
    return tuple(out)


def capture_build_snapshot(
    *,
    snapshot_id: str,
    label: str,
    slot: str,
    patch: str,
    league: str,
    build: Build,
    root: ET.Element,
    class_info: ClassInfo,
    spec_state: SpecTreeState,
    points: PointBudgets,
    index: GameIndex,
) -> BuildSnapshot:
    """Create an immutable snapshot capturing XML and structured metadata atomically."""
    # Validate XML and encoded PoB share code size before accepting the snapshot.
    encode_pob_code(build.xml)

    all_node_ids = sorted(
        spec_state.normal_nodes
        | set(spec_state.preserved_non_normal)
        | spec_state.weapon_set_1
        | spec_state.weapon_set_2
    )
    allocated_nodes = tuple(_make_captured_node(nid, index) for nid in all_node_ids)
    ws1_nodes = tuple(_make_captured_node(nid, index) for nid in sorted(spec_state.weapon_set_1))
    ws2_nodes = tuple(_make_captured_node(nid, index) for nid in sorted(spec_state.weapon_set_2))
    node_scopes = tuple((nid, _node_scope(nid, spec_state)) for nid in all_node_ids)
    overrides_tuple = resolve_snapshot_overrides(build, spec_state, all_node_ids, index)

    main_skill, skill_groups = extract_skills_from_xml(root, index)
    placeholders = extract_config_placeholders(root)

    ascendancy = build.ascendancy
    if ascendancy in ("", "None"):
        ascendancy = None

    # gear_customized is only provable when a session gear_template was established;
    # XML-loaded builds only know whether items were present, so report None.
    gear_customized: bool | None = bool(build.gear_customized) if build.gear_template is not None else None

    # Synchronize snapshot-only Stats.config_summary.main_skill with the strictly resolved main_skill
    # (including None for support-only or uncertain expanded-effect selections) without mutating source slot.
    snapshot_stats = build.stats.model_copy(deep=True)
    snapshot_stats.config_summary.main_skill = main_skill.skill_name

    return BuildSnapshot(
        snapshot_id=snapshot_id,
        label=label,
        slot=slot,
        patch=patch,
        league=league,
        source=build.source,
        xml=build.xml,
        character_class=class_info.name,
        ascendancy=ascendancy,
        level=build.level,
        act=build.act,
        bonus_points=build.bonus_points,
        bonus_spirit=build.bonus_spirit,
        tree_version=spec_state.tree_version or index.tree_version,
        points_passive=(points.passive.used, points.passive.available),
        points_ascendancy=(points.ascendancy.used, points.ascendancy.available),
        points_weapon_set=(points.weapon_set.used, points.weapon_set.available),
        allocated_nodes=allocated_nodes,
        weapon_set_1_nodes=ws1_nodes,
        weapon_set_2_nodes=ws2_nodes,
        node_scopes=node_scopes,
        node_overrides=overrides_tuple,
        gear_template=build.gear_template,
        weapon_type=build.weapon_type,
        level_band=build.level_band,
        gear_customized=gear_customized,
        main_skill=main_skill,
        skill_groups=skill_groups,
        config_placeholders_json=json.dumps(placeholders, sort_keys=True),
        stats_json=snapshot_stats.model_dump_json(),
        warnings=tuple(build.warnings),
    )


class SnapshotStore:
    """Bounded in-memory snapshot store separate from build slots (max 32, no eviction)."""

    def __init__(self, max_snapshots: int = MAX_SNAPSHOTS) -> None:
        self._max_snapshots = max_snapshots
        self._items: dict[str, BuildSnapshot] = {}
        self._seq: int = 0

    @property
    def max_snapshots(self) -> int:
        return self._max_snapshots

    def __len__(self) -> int:
        return len(self._items)

    def clear(self) -> None:
        self._items.clear()
        self._seq = 0

    def ensure_capacity(self) -> None:
        if len(self._items) >= self._max_snapshots:
            raise InputError(
                "snapshot_limit_reached",
                f"Snapshot store has reached its maximum capacity of {self._max_snapshots} snapshots.",
                "Export existing snapshots or start a new session before taking more snapshots.",
                context="snapshot",
            )

    def peek_next_id(self) -> str:
        return f"snap_{self._seq + 1:04d}"

    def add(self, snapshot: BuildSnapshot) -> int:
        self.ensure_capacity()
        if snapshot.snapshot_id in self._items:
            raise InputError(
                "snapshot_id_conflict",
                f"Snapshot ID {snapshot.snapshot_id!r} already exists.",
                "Retry snapshot capture.",
                context="snapshot",
            )
        self._seq += 1
        self._items[snapshot.snapshot_id] = snapshot
        return len(self._items)

    def get_many(self, snapshot_ids: list[str]) -> list[BuildSnapshot]:
        if not snapshot_ids:
            raise InputError(
                "invalid_arguments",
                "snapshots must contain at least one snapshot_id.",
                "Capture snapshots with poe2_pob_snapshot and pass one or more snapshot IDs.",
                context="export_progression",
            )
        if len(snapshot_ids) > self._max_snapshots:
            raise InputError(
                "invalid_arguments",
                f"snapshots may contain at most {self._max_snapshots} entries (got {len(snapshot_ids)}).",
                f"Pass between 1 and {self._max_snapshots} snapshot IDs.",
                context="export_progression",
            )
        missing = [sid for sid in snapshot_ids if sid not in self._items]
        if missing:
            raise InputError(
                "snapshot_not_found",
                f"Unknown snapshot ID(s): {', '.join(missing)}.",
                "Pass snapshot IDs returned by poe2_pob_snapshot.",
                context=missing[0],
            )
        return [self._items[sid] for sid in snapshot_ids]

    def list_all(self) -> list[BuildSnapshot]:
        return list(self._items.values())


def _stat_delta(before: float | None, after: float | None) -> StatDelta:
    if before is None and after is None:
        return StatDelta(before=None, after=None, delta=None, status="unknown_both")
    if before is None:
        return StatDelta(before=None, after=after, delta=None, status="unknown_before")
    if after is None:
        return StatDelta(before=before, after=None, delta=None, status="unknown_after")
    diff = after - before
    if not math.isfinite(diff):
        return StatDelta(before=before, after=after, delta=None, status="unknown_both")
    rounded = round(diff, 10)
    if rounded == 0.0:
        return StatDelta(before=before, after=after, delta=0.0, status="unchanged")
    return StatDelta(before=before, after=after, delta=rounded, status="changed")


def diff_stats(before: Stats, after: Stats) -> StatsDiff:
    scalar_deltas: dict[str, StatDelta] = {}
    unknown_fields: list[str] = []

    for field_name in _SCALAR_STAT_FIELDS:
        sd = _stat_delta(getattr(before, field_name), getattr(after, field_name))
        scalar_deltas[field_name] = sd
        if sd.status.startswith("unknown_"):
            unknown_fields.append(field_name)

    def _dict_deltas(prefix: str, b_map: dict[str, float | None], a_map: dict[str, float | None]) -> dict[str, StatDelta]:
        keys = list(dict.fromkeys([*b_map.keys(), *a_map.keys()]))
        out: dict[str, StatDelta] = {}
        for k in keys:
            sd = _stat_delta(b_map.get(k), a_map.get(k))
            out[k] = sd
            if sd.status.startswith("unknown_"):
                unknown_fields.append(f"{prefix}.{k}")
        return out

    res_deltas = _dict_deltas("resistances", before.resistances, after.resistances)
    hit_deltas = _dict_deltas("max_hit", before.max_hit, after.max_hit)
    elem_hit_deltas = _dict_deltas("max_hit_by_element", before.max_hit_by_element, after.max_hit_by_element)

    return StatsDiff(
        **scalar_deltas,
        resistances=res_deltas,
        max_hit=hit_deltas,
        max_hit_by_element=elem_hit_deltas,
        unknown_fields=unknown_fields,
    )


def _group_match_keys(groups: tuple[CapturedSkillGroup, ...]) -> list[tuple[tuple[str, Any, int], CapturedSkillGroup]]:
    counts: dict[str, int] = {}
    keyed: list[tuple[tuple[str, Any, int], CapturedSkillGroup]] = []
    for g in groups:
        norm = g.label.strip().lower()
        if norm:
            occ = counts.get(norm, 0)
            counts[norm] = occ + 1
            keyed.append((("label", norm, occ), g))
        else:
            keyed.append((("index", g.index, 0), g))
    return keyed


def _gem_match_keys(gems: tuple[CapturedGem, ...]) -> list[tuple[tuple[str, int], CapturedGem]]:
    counts: dict[str, int] = {}
    keyed: list[tuple[tuple[str, int], CapturedGem]] = []
    for idx_gem, gem in enumerate(gems):
        norm = gem.name.strip().lower() if gem.name else f"__unnamed_{idx_gem}"
        occ = counts.get(norm, 0)
        counts[norm] = occ + 1
        keyed.append(((norm, occ), gem))
    return keyed


def diff_skills(before: BuildSnapshot, after: BuildSnapshot) -> SkillsDiff:
    b_main = before.main_skill
    a_main = after.main_skill
    if (b_main.group_label or "").strip() and (a_main.group_label or "").strip():
        main_changed = (
            b_main.group_label != a_main.group_label
            or b_main.group_occurrence != a_main.group_occurrence
            or b_main.main_active_skill_index != a_main.main_active_skill_index
            or b_main.skill_name != a_main.skill_name
        )
    else:
        main_changed = (
            b_main.group_index != a_main.group_index
            or b_main.group_label != a_main.group_label
            or b_main.main_active_skill_index != a_main.main_active_skill_index
            or b_main.skill_name != a_main.skill_name
        )

    b_keyed = _group_match_keys(before.skill_groups)
    a_keyed = _group_match_keys(after.skill_groups)
    b_map = dict(b_keyed)
    a_map = dict(a_keyed)

    matched_order_before = [k for k, _ in b_keyed if k in a_map]
    matched_order_after = [k for k, _ in a_keyed if k in b_map]
    group_order_changed = matched_order_before != matched_order_after

    groups_added = [_to_skill_group_model(g) for k, g in a_keyed if k not in b_map]
    groups_removed = [_to_skill_group_model(g) for k, g in b_keyed if k not in a_map]
    groups_modified: list[SkillGroupDiff] = []

    for k, ag in a_keyed:
        bg = b_map.get(k)
        if bg is None:
            continue
        b_gems = _gem_match_keys(bg.gems)
        a_gems = _gem_match_keys(ag.gems)
        b_gem_map = dict(b_gems)
        a_gem_map = dict(a_gems)

        matched_gems_before = [gk for gk, _ in b_gems if gk in a_gem_map]
        matched_gems_after = [gk for gk, _ in a_gems if gk in b_gem_map]
        gem_order_changed = matched_gems_before != matched_gems_after

        gems_added = [_to_gem_model(g) for gk, g in a_gems if gk not in b_gem_map]
        gems_removed = [_to_gem_model(g) for gk, g in b_gems if gk not in a_gem_map]
        gems_changed: list[SkillGemChange] = []
        for gk, agem in a_gems:
            bgem = b_gem_map.get(gk)
            if bgem is not None and bgem != agem:
                gems_changed.append(
                    SkillGemChange(
                        name=agem.name,
                        before=_to_gem_model(bgem),
                        after=_to_gem_model(agem),
                    )
                )

        main_flag_changed = bg.is_main != ag.is_main
        main_active_skill_changed = bg.main_active_skill_index != ag.main_active_skill_index
        enabled_changed = bg.enabled != ag.enabled
        weapon_set_changed = bg.weapon_set != ag.weapon_set
        slot_changed = bg.slot != ag.slot

        if any(
            (
                gems_added,
                gems_removed,
                gems_changed,
                gem_order_changed,
                main_flag_changed,
                main_active_skill_changed,
                enabled_changed,
                weapon_set_changed,
                slot_changed,
            )
        ):
            groups_modified.append(
                SkillGroupDiff(
                    label=ag.label or bg.label,
                    before=_to_skill_group_model(bg),
                    after=_to_skill_group_model(ag),
                    main_changed=main_flag_changed,
                    main_active_skill_changed=main_active_skill_changed,
                    enabled_changed=enabled_changed,
                    weapon_set_changed=weapon_set_changed,
                    gem_order_changed=gem_order_changed,
                    gems_added=gems_added,
                    gems_removed=gems_removed,
                    gems_changed=gems_changed,
                )
            )

    changed = bool(
        main_changed or group_order_changed or groups_added or groups_removed or groups_modified
    )
    return SkillsDiff(
        changed=changed,
        main_skill_changed=main_changed,
        group_order_changed=group_order_changed,
        main_skill_before=before.main_skill_model(),
        main_skill_after=after.main_skill_model(),
        groups_added=groups_added,
        groups_removed=groups_removed,
        groups_modified=groups_modified,
    )


def diff_node_overrides(before: BuildSnapshot, after: BuildSnapshot) -> list[NodeOverrideChange]:
    b_map = {nid: (name, attr, auto) for nid, name, attr, auto in before.node_overrides}
    a_map = {nid: (name, attr, auto) for nid, name, attr, auto in after.node_overrides}
    changes: list[NodeOverrideChange] = []

    for nid in sorted(b_map.keys() | a_map.keys()):
        b = b_map.get(nid)
        a = a_map.get(nid)
        if b is None and a is not None:
            changes.append(
                NodeOverrideChange(
                    node_id=nid,
                    name=a[0],
                    before=None,
                    after=SnapshotNodeOverrideEntry(attr=a[1], auto=a[2]),
                    change_type="added",
                )
            )
        elif b is not None and a is None:
            changes.append(
                NodeOverrideChange(
                    node_id=nid,
                    name=b[0],
                    before=SnapshotNodeOverrideEntry(attr=b[1], auto=b[2]),
                    after=None,
                    change_type="removed",
                )
            )
        elif b is not None and a is not None:
            attr_diff = b[1] != a[1]
            auto_diff = b[2] != a[2]
            if not attr_diff and not auto_diff:
                continue
            if attr_diff and auto_diff:
                ctype: Literal["attr_changed", "auto_changed", "attr_and_auto_changed"] = "attr_and_auto_changed"
            elif attr_diff:
                ctype = "attr_changed"
            else:
                ctype = "auto_changed"
            changes.append(
                NodeOverrideChange(
                    node_id=nid,
                    name=a[0],
                    before=SnapshotNodeOverrideEntry(attr=b[1], auto=b[2]),
                    after=SnapshotNodeOverrideEntry(attr=a[1], auto=a[2]),
                    change_type=ctype,
                )
            )
    return changes


def diff_config(before: Stats, after: Stats) -> dict[str, ConfigFieldChange]:
    bc = before.config_summary
    ac = after.config_summary
    changes: dict[str, ConfigFieldChange] = {}

    for field_name in ("boss", "enemy_level", "enemy_level_effective", "enemy_level_pinned"):
        bv = getattr(bc, field_name)
        av = getattr(ac, field_name)
        if bv != av:
            changes[field_name] = ConfigFieldChange(before=bv, after=av)

    for key in sorted(set(bc.inputs) | set(ac.inputs)):
        bv = bc.inputs.get(key)
        av = ac.inputs.get(key)
        if bv != av:
            changes[f"inputs.{key}"] = ConfigFieldChange(before=bv, after=av)

    return changes


def diff_config_placeholders(
    before: dict[str, bool | float | str],
    after: dict[str, bool | float | str],
) -> dict[str, ConfigFieldChange]:
    changes: dict[str, ConfigFieldChange] = {}
    for key in sorted(set(before) | set(after)):
        bv = before.get(key)
        av = after.get(key)
        if bv != av:
            changes[key] = ConfigFieldChange(before=bv, after=av)
    return changes


def diff_snapshots(before: BuildSnapshot, after: BuildSnapshot) -> ProgressionDiff:
    b_nodes = {n.id: n for n in before.allocated_nodes}
    a_nodes = {n.id: n for n in after.allocated_nodes}
    nodes_added = [
        TreeNodeRef(id=nid, name=a_nodes[nid].name, type=a_nodes[nid].node_type)
        for nid in sorted(a_nodes.keys() - b_nodes.keys())
    ]
    nodes_removed = [
        TreeNodeRef(id=nid, name=b_nodes[nid].name, type=b_nodes[nid].node_type)
        for nid in sorted(b_nodes.keys() - a_nodes.keys())
    ]

    b_scopes = dict(before.node_scopes)
    a_scopes = dict(after.node_scopes)
    nodes_moved = [
        NodeScopeChange(
            node_id=nid,
            name=a_nodes[nid].name,
            type=a_nodes[nid].node_type,
            before_scope=b_scopes[nid],
            after_scope=a_scopes[nid],
        )
        for nid in sorted(b_nodes.keys() & a_nodes.keys())
        if b_scopes.get(nid) != a_scopes.get(nid)
    ]

    b_stats = before.stats_model()
    a_stats = after.stats_model()
    cfg_changes = diff_config(b_stats, a_stats)
    placeholder_changes = diff_config_placeholders(
        before.config_placeholders_dict(), after.config_placeholders_dict()
    )

    level_delta = (
        after.level - before.level
        if before.level is not None and after.level is not None
        else None
    )
    gear_changed = (
        before.gear_template != after.gear_template
        or before.weapon_type != after.weapon_type
        or before.level_band != after.level_band
    )

    return ProgressionDiff(
        from_snapshot_id=before.snapshot_id,
        from_label=before.label,
        from_slot=before.slot,
        from_source=before.source,
        to_snapshot_id=after.snapshot_id,
        to_label=after.label,
        to_slot=after.slot,
        to_source=after.source,
        level_before=before.level,
        level_after=after.level,
        level_delta=level_delta,
        act_before=before.act,
        act_after=after.act,
        gear_template_before=before.gear_template,
        gear_template_after=after.gear_template,
        weapon_type_before=before.weapon_type,
        weapon_type_after=after.weapon_type,
        level_band_before=before.level_band,
        level_band_after=after.level_band,
        gear_template_changed=gear_changed,
        nodes_added=nodes_added,
        nodes_removed=nodes_removed,
        nodes_moved=nodes_moved,
        node_overrides_changed=diff_node_overrides(before, after),
        skills=diff_skills(before, after),
        config_changed=bool(cfg_changes or placeholder_changes),
        config_changes=cfg_changes,
        config_placeholder_changes=placeholder_changes,
        stats=diff_stats(b_stats, a_stats),
    )


def snapshot_to_created_result(
    snapshot: BuildSnapshot,
    *,
    stored_count: int,
    max_snapshots: int,
) -> SnapshotCreated:
    stats = snapshot.stats_model()
    return SnapshotCreated(
        patch=snapshot.patch,
        league=snapshot.league,
        source=snapshot.source,
        slot=snapshot.slot,
        snapshot_id=snapshot.snapshot_id,
        label=snapshot.label,
        stored_count=stored_count,
        max_snapshots=max_snapshots,
        character_class=snapshot.character_class,
        ascendancy=snapshot.ascendancy,
        level=snapshot.level,
        act=snapshot.act,
        budget_overrides=snapshot.budget_overrides_model(),
        tree_version=snapshot.tree_version,
        points=snapshot.points_model(),
        allocated_count=len(snapshot.allocated_nodes),
        weapon_set_1_nodes=snapshot.weapon_set_1_nodes_model(),
        weapon_set_2_nodes=snapshot.weapon_set_2_nodes_model(),
        node_overrides=snapshot.node_overrides_model(),
        gear_template=snapshot.gear_template,
        weapon_type=snapshot.weapon_type,
        level_band=snapshot.level_band,
        gear_customized=snapshot.gear_customized,
        main_skill=snapshot.main_skill_model(),
        skill_groups=snapshot.skill_groups_model(),
        config_summary=stats.config_summary,
        config_placeholders=snapshot.config_placeholders_dict(),
        stats=stats,
        warnings=list(snapshot.warnings),
    )


def snapshot_to_progression_entry(snapshot: BuildSnapshot) -> ProgressionSnapshotEntry:
    stats = snapshot.stats_model()
    return ProgressionSnapshotEntry(
        snapshot_id=snapshot.snapshot_id,
        label=snapshot.label,
        slot=snapshot.slot,
        patch=snapshot.patch,
        league=snapshot.league,
        source=snapshot.source,
        code=encode_pob_code(snapshot.xml),
        character_class=snapshot.character_class,
        ascendancy=snapshot.ascendancy,
        level=snapshot.level,
        act=snapshot.act,
        budget_overrides=snapshot.budget_overrides_model(),
        tree_version=snapshot.tree_version,
        points=snapshot.points_model(),
        allocated_nodes=snapshot.allocated_nodes_model(),
        weapon_set_1_nodes=snapshot.weapon_set_1_nodes_model(),
        weapon_set_2_nodes=snapshot.weapon_set_2_nodes_model(),
        node_overrides=snapshot.node_overrides_model(),
        gear_template=snapshot.gear_template,
        weapon_type=snapshot.weapon_type,
        level_band=snapshot.level_band,
        gear_customized=snapshot.gear_customized,
        main_skill=snapshot.main_skill_model(),
        skill_groups=snapshot.skill_groups_model(),
        config_summary=stats.config_summary,
        config_placeholders=snapshot.config_placeholders_dict(),
        stats=stats,
        warnings=list(snapshot.warnings),
    )
