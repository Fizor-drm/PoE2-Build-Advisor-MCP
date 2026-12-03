"""Versioned canonical game index built directly from live PoB2 runtime data."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal

from ..codec import InputError

AttrName = Literal["str", "dex", "int"]

NODE_TYPE_MAP = {
    "Normal": "small",
    "Notable": "notable",
    "Keystone": "keystone",
    "Mastery": "mastery",
    "Socket": "jewel_socket",
    "ClassStart": "class_start",
    "AscendClassStart": "ascendancy_start",
}


@dataclass(frozen=True)
class AscendancyInfo:
    id: int
    name: str
    internal_id: str
    start_node_id: int | None


@dataclass(frozen=True)
class ClassInfo:
    id: int
    integer_id: int
    name: str
    start_node_id: int
    base_str: int
    base_dex: int
    base_int: int
    ascendancies: tuple[AscendancyInfo, ...]

    @property
    def primary_attribute(self) -> AttrName:
        pairs: list[tuple[int, int, AttrName]] = [
            (self.base_str, 0, "str"),
            (self.base_dex, 1, "dex"),
            (self.base_int, 2, "int"),
        ]
        # Highest base stat wins; deterministic tie-break str -> dex -> int.
        pairs.sort(key=lambda item: (-item[0], item[1]))
        return pairs[0][2]


@dataclass(frozen=True)
class NodeInfo:
    id: int
    name: str
    raw_type: str
    node_type: str
    stats: tuple[str, ...]
    connections: tuple[int, ...]
    attribute_choice: bool
    ascendancy_name: str | None
    is_multiple_choice_option: bool
    options: dict[str, tuple[str, ...]] | None = None

    @property
    def is_normal_passive(self) -> bool:
        return (
            self.ascendancy_name is None
            and self.raw_type not in ("ClassStart", "AscendClassStart", "OnlyImage")
        )


@dataclass(frozen=True)
class GemLevelInfo:
    req_level: int
    spirit_flat: float | None = None
    spirit_percent: float | None = None


@dataclass(frozen=True)
class GemInfo:
    id: str
    name: str
    base_type_name: str
    game_id: str
    variant_id: str
    granted_effect_id: str
    gem_type: str
    support: bool
    req_str: int
    req_dex: int
    req_int: int
    natural_max_level: int
    is_reservation: bool
    levels: dict[int, GemLevelInfo]

    def has_level(self, level: int) -> bool:
        if self.levels:
            return level in self.levels
        return 1 <= level <= self.natural_max_level

    def valid_level_bounds(self) -> tuple[int, int]:
        if self.levels:
            keys = sorted(self.levels)
            return keys[0], keys[-1]
        return 1, self.natural_max_level

    def level_requirement(self, level: int) -> int:
        if not self.levels:
            return 0
        if level in self.levels:
            return self.levels[level].req_level
        keys = sorted(self.levels)
        if level < keys[0]:
            return self.levels[keys[0]].req_level
        return self.levels[keys[-1]].req_level


@dataclass(frozen=True)
class QuestRewardInfo:
    act: int
    description: str
    area: str
    info: str
    stat: str | None
    quest_points: int
    area_level: int
    use_config: bool
    config_key: str | None


@dataclass
class GameIndex:
    commit: str
    target_version: str
    tree_version: str
    max_enemy_level: int
    classes: tuple[ClassInfo, ...]
    nodes: dict[int, NodeInfo]
    gems: tuple[GemInfo, ...]
    quest_rewards: tuple[QuestRewardInfo, ...]
    config_vars: frozenset[str]
    classes_by_name: dict[str, ClassInfo] = field(init=False)
    classes_by_id: dict[int, ClassInfo] = field(init=False)
    classes_by_internal_id: dict[int, ClassInfo] = field(init=False)
    normal_adj: dict[int, tuple[int, ...]] = field(init=False)
    start_adj: dict[int, tuple[int, ...]] = field(init=False)
    gems_by_name: dict[str, GemInfo] = field(init=False)

    def __post_init__(self) -> None:
        self.classes_by_name = {c.name.lower(): c for c in self.classes}
        self.classes_by_id = {c.id: c for c in self.classes}
        self.classes_by_internal_id = {c.integer_id: c for c in self.classes}

        normal_passive_ids = {
            nid for nid, node in self.nodes.items() if node.is_normal_passive
        }
        self.normal_adj = {
            nid: tuple(cid for cid in self.nodes[nid].connections if cid in normal_passive_ids)
            for nid in normal_passive_ids
        }
        self.start_adj = {
            c.start_node_id: tuple(
                cid for cid in self.nodes[c.start_node_id].connections if cid in normal_passive_ids
            )
            for c in self.classes
            if c.start_node_id in self.nodes
        }

        self.gems_by_name = {}
        # Prefer primary/non-support duplicates only if exact match is not overridden;
        # index both canonical name and base_type_name.
        for gem in sorted(self.gems, key=lambda g: (g.support, g.name, g.id)):
            for key in (gem.name.lower(), gem.base_type_name.lower()):
                if key and key not in self.gems_by_name:
                    self.gems_by_name[key] = gem

    @classmethod
    def from_raw(cls, raw: dict, commit: str) -> GameIndex:
        classes_list: list[ClassInfo] = []
        for c in raw.get("classes") or []:
            ascs = tuple(
                AscendancyInfo(
                    id=int(a["id"]),
                    name=str(a["name"]),
                    internal_id=str(a.get("internal_id") or ""),
                    start_node_id=int(a["start_node_id"]) if a.get("start_node_id") is not None else None,
                )
                for a in (c.get("ascendancies") or [])
            )
            classes_list.append(
                ClassInfo(
                    id=int(c["id"]),
                    integer_id=int(c.get("integer_id", c["id"])),
                    name=str(c["name"]),
                    start_node_id=int(c["start_node_id"]),
                    base_str=int(c.get("base_str") or 0),
                    base_dex=int(c.get("base_dex") or 0),
                    base_int=int(c.get("base_int") or 0),
                    ascendancies=ascs,
                )
            )
        classes_list.sort(key=lambda item: item.id)

        nodes_map: dict[int, NodeInfo] = {}
        for n in raw.get("nodes") or []:
            nid = int(n["id"])
            raw_type = str(n.get("t") or "Normal")
            attr_choice = bool(n.get("a"))
            node_type = "travel_attribute" if attr_choice else NODE_TYPE_MAP.get(raw_type, raw_type.lower())
            stats_raw = n.get("s")
            stats = tuple(str(s) for s in stats_raw) if isinstance(stats_raw, list) else ()
            conns_raw = n.get("c")
            conns = tuple(int(c) for c in conns_raw) if isinstance(conns_raw, list) else ()
            opts_parsed: dict[str, tuple[str, ...]] | None = None
            raw_opts = n.get("o")
            if isinstance(raw_opts, dict):
                opts_parsed = {}
                key_map = {"1": "str", "2": "dex", "3": "int"}
                for k, v in raw_opts.items():
                    mapped = key_map.get(str(k), str(k).lower())
                    if isinstance(v, dict):
                        ost = v.get("stats")
                        opts_parsed[mapped] = tuple(str(s) for s in ost) if isinstance(ost, list) else ()
            nodes_map[nid] = NodeInfo(
                id=nid,
                name=str(n.get("n") or ""),
                raw_type=raw_type,
                node_type=node_type,
                stats=stats,
                connections=conns,
                attribute_choice=attr_choice,
                ascendancy_name=str(n["asc"]) if n.get("asc") else None,
                is_multiple_choice_option=bool(n.get("mco")),
                options=opts_parsed,
            )

        gems_list: list[GemInfo] = []
        for g in raw.get("gems") or []:
            lvls: dict[int, GemLevelInfo] = {}
            raw_lvls = g.get("levels")
            if isinstance(raw_lvls, dict):
                for k, v in raw_lvls.items():
                    if isinstance(v, dict):
                        lvls[int(k)] = GemLevelInfo(
                            req_level=int(v.get("r") or 0),
                            spirit_flat=float(v["sf"]) if v.get("sf") is not None else None,
                            spirit_percent=float(v["sp"]) if v.get("sp") is not None else None,
                        )
            gems_list.append(
                GemInfo(
                    id=str(g["id"]),
                    name=str(g.get("name") or ""),
                    base_type_name=str(g.get("base_type_name") or g.get("name") or ""),
                    game_id=str(g.get("game_id") or g["id"]),
                    variant_id=str(g.get("variant_id") or ""),
                    granted_effect_id=str(g.get("granted_effect_id") or ""),
                    gem_type=str(g.get("gem_type") or ""),
                    support=bool(g.get("support")),
                    req_str=int(g.get("req_str") or 0),
                    req_dex=int(g.get("req_dex") or 0),
                    req_int=int(g.get("req_int") or 0),
                    natural_max_level=int(g.get("natural_max_level") or 20),
                    is_reservation=bool(g.get("is_reservation")),
                    levels=lvls,
                )
            )

        quests_list: list[QuestRewardInfo] = []
        for q in raw.get("quest_rewards") or []:
            quests_list.append(
                QuestRewardInfo(
                    act=int(q.get("act") or 0),
                    description=str(q.get("description") or ""),
                    area=str(q.get("area") or ""),
                    info=str(q.get("info") or ""),
                    stat=str(q["stat"]) if q.get("stat") else None,
                    quest_points=int(q.get("quest_points") or 0),
                    area_level=int(q.get("area_level") or 0),
                    use_config=bool(q.get("use_config")),
                    config_key=str(q["config_key"]) if q.get("config_key") else None,
                )
            )

        cfg_raw = raw.get("config_vars")
        cfg_vars = frozenset(str(k) for k in cfg_raw) if isinstance(cfg_raw, list) else frozenset()

        return cls(
            commit=commit,
            target_version=str(raw["target_version"]),
            tree_version=str(raw["tree_version"]),
            max_enemy_level=int(raw.get("max_enemy_level") or 85),
            classes=tuple(classes_list),
            nodes=nodes_map,
            gems=tuple(gems_list),
            quest_rewards=tuple(quests_list),
            config_vars=cfg_vars,
        )

    def resolve_class(
        self, class_name: str, ascendancy: str | None = None
    ) -> tuple[ClassInfo, AscendancyInfo | None]:
        cleaned = class_name.strip().lower()
        cls = self.classes_by_name.get(cleaned)
        if cls is None:
            available = ", ".join(c.name for c in self.classes)
            raise InputError(
                "unknown_class",
                f"Unknown PoE2 class {class_name!r} in pinned PoB2 data ({self.tree_version}).",
                f"Use a supported class: {available}.",
            )
        if ascendancy is None or ascendancy.strip() == "" or ascendancy.strip().lower() == "none":
            return cls, None
        asc_clean = ascendancy.strip().lower()
        for asc in cls.ascendancies:
            if asc.name.lower() == asc_clean or (asc.internal_id and asc.internal_id.lower() == asc_clean):
                return cls, asc
        asc_names = ", ".join(a.name for a in cls.ascendancies)
        raise InputError(
            "unknown_ascendancy",
            f"Unknown ascendancy {ascendancy!r} for class {cls.name}.",
            f"Use one of: {asc_names}, or omit ascendancy.",
        )

    def resolve_gem(self, name: str) -> GemInfo:
        cleaned = name.strip().lower()
        gem = self.gems_by_name.get(cleaned)
        if gem is None and cleaned.endswith(" support"):
            gem = self.gems_by_name.get(cleaned.removesuffix(" support").strip())
        if gem is None:
            raise InputError(
                "unknown_gem",
                f"Unknown gem {name!r} in pinned PoB2 data.",
                "Use the exact English PoE2 gem name.",
            )
        return gem

    def check_tree_version(self, tree_version: str | None) -> None:
        if not tree_version or tree_version != self.tree_version:
            raise InputError(
                "tree_data_version_mismatch",
                f"Build tree version {tree_version!r} does not match indexed PoB2 tree version {self.tree_version!r}.",
                f"Convert or recreate the build on tree version {self.tree_version}.",
            )

    def lookup_nodes(self, query: str | int, limit: int = 50) -> tuple[list[NodeInfo], int]:
        if isinstance(query, int) or (isinstance(query, str) and query.strip().isdigit()):
            nid = int(query) if isinstance(query, int) else int(query.strip())
            node = self.nodes.get(nid)
            return ([node] if node is not None else [], 1 if node is not None else 0)
        needle = str(query).strip().lower()
        if not needle:
            return [], 0
        matches = [n for n in self.nodes.values() if needle in n.name.lower()]
        rank = {"keystone": 0, "notable": 1, "travel_attribute": 2, "small": 3, "jewel_socket": 4}
        matches.sort(
            key=lambda n: (
                0 if n.name.lower() == needle else 1,
                0 if n.ascendancy_name is None else 1,
                rank.get(n.node_type, 5),
                n.id,
            )
        )
        return matches[:limit], len(matches)

    def quest_points_for(self, level: int, act: int | None = None) -> int:
        if act is not None:
            return sum(q.quest_points for q in self.quest_rewards if q.quest_points and q.act <= act)
        return sum(q.quest_points for q in self.quest_rewards if q.quest_points and q.area_level <= level)

    def max_weapon_set_points(self) -> int:
        return sum(q.quest_points for q in self.quest_rewards if q.quest_points)

    def spirit_quest_rewards(self) -> list[QuestRewardInfo]:
        return [
            q
            for q in self.quest_rewards
            if q.use_config and q.config_key and q.stat and "spirit" in q.stat.lower()
        ]

    def stat_quest_rewards(self) -> list[QuestRewardInfo]:
        return [q for q in self.quest_rewards if q.use_config and q.config_key and q.stat]

    def compute_budgets(
        self,
        *,
        level: int,
        passive_used: int,
        asc_used: int,
        ws1_used: int,
        ws2_used: int,
        act: int | None = None,
        bonus_points: int | None = None,
        extra_points: int = 0,
        extra_weapon_set_points: int = 0,
    ) -> dict[str, dict[str, int]]:
        quest_pts = self.quest_points_for(level, act)
        effective_bonus = bonus_points if bonus_points is not None else quest_pts
        passive_available = max(0, level - 1) + effective_bonus + extra_points
        ws_available = min(quest_pts, self.max_weapon_set_points()) + extra_weapon_set_points
        return {
            "passive": {"used": passive_used, "available": passive_available},
            "ascendancy": {"used": asc_used, "available": 8},
            "weapon_set": {"used": max(ws1_used, ws2_used), "available": ws_available},
        }
