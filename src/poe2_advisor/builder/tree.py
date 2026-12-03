"""Pure-Python passive tree graph operations, validation, and attribute override resolution."""

from __future__ import annotations

from collections import deque
from dataclasses import dataclass
from xml.etree.ElementTree import Element

from ..codec import InputError
from .index import AttrName, ClassInfo, GameIndex

VALID_ATTRS: dict[str, AttrName] = {
    "str": "str",
    "strength": "str",
    "dex": "dex",
    "dexterity": "dex",
    "int": "int",
    "intelligence": "int",
}


@dataclass(frozen=True)
class SpecTreeState:
    tree_version: str | None
    start_node_id: int
    normal_nodes: set[int]
    preserved_non_normal: list[int]
    weapon_set_1: set[int]
    weapon_set_2: set[int]
    existing_overrides: dict[int, AttrName]


@dataclass(frozen=True)
class TreeOpPlan:
    normal_nodes: set[int]
    path_nodes_added: list[int]
    nodes_cascade_removed: list[int]


FRONTIER_TYPE_RANK: dict[str, int] = {
    "keystone": 0,
    "notable": 1,
    "small": 2,
    "travel_attribute": 2,
}


@dataclass(frozen=True)
class FrontierCandidate:
    node_id: int
    name: str
    node_type: str
    path: tuple[int, ...]
    path_cost: int
    radius_expanded: bool
    on_path_to: tuple[int, ...] = ()


def _parse_int_csv(value: str | None) -> list[int]:
    if not value:
        return []
    out: list[int] = []
    for part in value.split(","):
        part = part.strip()
        if part.isdigit():
            out.append(int(part))
    return out


def extract_spec_state(spec_el: Element, class_info: ClassInfo, index: GameIndex) -> SpecTreeState:
    ws1_el = spec_el.find("WeaponSet1")
    ws2_el = spec_el.find("WeaponSet2")
    ws1 = set(_parse_int_csv(ws1_el.get("nodes") if ws1_el is not None else None))
    ws2 = set(_parse_int_csv(ws2_el.get("nodes") if ws2_el is not None else None))
    weapon_set_nodes = ws1 | ws2

    all_nodes = _parse_int_csv(spec_el.get("nodes"))
    normal_nodes: set[int] = set()
    preserved: list[int] = []
    seen_preserved: set[int] = set()

    for nid in all_nodes:
        if nid == class_info.start_node_id:
            continue
        node = index.nodes.get(nid)
        if node is None or not node.is_normal_passive or nid in weapon_set_nodes:
            if nid not in seen_preserved:
                preserved.append(nid)
                seen_preserved.add(nid)
        else:
            normal_nodes.add(nid)

    # Ensure weapon set nodes are always retained in preserved list if present on spec.
    for nid in sorted(weapon_set_nodes):
        if nid not in seen_preserved and nid != class_info.start_node_id:
            preserved.append(nid)
            seen_preserved.add(nid)

    existing_overrides: dict[int, AttrName] = {}
    overrides_el = spec_el.find("Overrides")
    if overrides_el is not None:
        for child in overrides_el.findall("AttributeOverride"):
            for attr_key, attr_val in (("strNodes", "str"), ("dexNodes", "dex"), ("intNodes", "int")):
                for nid in _parse_int_csv(child.get(attr_key)):
                    existing_overrides[nid] = attr_val

    return SpecTreeState(
        tree_version=spec_el.get("treeVersion"),
        start_node_id=class_info.start_node_id,
        normal_nodes=normal_nodes,
        preserved_non_normal=preserved,
        weapon_set_1=ws1,
        weapon_set_2=ws2,
        existing_overrides=existing_overrides,
    )


def _neighbors(node_id: int, start_id: int, index: GameIndex, blocked: set[int]) -> tuple[int, ...]:
    raw = index.start_adj.get(start_id, ()) if node_id == start_id else index.normal_adj.get(node_id, ())
    if not blocked:
        return raw
    return tuple(cid for cid in raw if cid not in blocked)


def _reachable_from_start(
    start_id: int, allowed: set[int], index: GameIndex, blocked: set[int]
) -> set[int]:
    visited: set[int] = {start_id}
    queue: deque[int] = deque([start_id])
    while queue:
        cur = queue.popleft()
        for nxt in _neighbors(cur, start_id, index, blocked):
            if nxt in allowed and nxt not in visited:
                visited.add(nxt)
                queue.append(nxt)
    return visited


def _shortest_path(
    sources: set[int], target: int, start_id: int, index: GameIndex, blocked: set[int]
) -> list[int] | None:
    if target in sources:
        return [target]
    parent: dict[int, int | None] = {s: None for s in sources}
    queue: deque[int] = deque(sorted(sources))
    while queue:
        cur = queue.popleft()
        for nxt in _neighbors(cur, start_id, index, blocked):
            if nxt in parent:
                continue
            parent[nxt] = cur
            if nxt == target:
                path: list[int] = []
                node: int | None = target
                while node is not None and node not in sources:
                    path.append(node)
                    node = parent[node]
                path.reverse()
                return path
            queue.append(nxt)
    return None


def deterministic_shortest_path(
    sources: set[int],
    target: int,
    start_id: int,
    index: GameIndex,
    blocked: set[int] | None = None,
) -> tuple[int, ...] | None:
    """Return the lexicographically smallest shortest path of unallocated nodes to target."""
    if target in sources:
        return ()
    forbidden = (blocked or set()) - sources
    if target in forbidden:
        return None
    dist: dict[int, int] = {s: 0 for s in sources}
    best_path: dict[int, tuple[int, ...]] = {s: () for s in sources}
    current_level = sorted(sources)
    while current_level:
        next_level: dict[int, tuple[int, ...]] = {}
        for u in current_level:
            base_path = best_path[u]
            for v in sorted(_neighbors(u, start_id, index, forbidden)):
                if v in dist:
                    continue
                cand = base_path + (v,)
                prev = next_level.get(v)
                if prev is None or cand < prev:
                    next_level[v] = cand
        if not next_level:
            break
        if target in next_level:
            return next_level[target]
        next_d = len(next(iter(next_level.values())))
        for v, path in next_level.items():
            dist[v] = next_d
            best_path[v] = path
        current_level = sorted(next_level)
    return None


def compute_frontier(
    *,
    allocated_normal: set[int],
    class_info: ClassInfo,
    index: GameIndex,
    max_hops: int = 4,
    blocked_nodes: set[int] | None = None,
    exclude_nodes: set[int] | None = None,
) -> list[FrontierCandidate]:
    """Unified deterministic multi-source BFS frontier for tree_info, eval_neighbors, and optimizer.

    - Finds all unallocated normal notable / keystone nodes reachable within max_hops.
    - If none exist within max_hops, expands radius to the nearest reachable notable / keystone
      and marks those candidates with radius_expanded=True.
    - Includes 1-hop adjacent small / travel_attribute nodes only if they lie on the shortest
      path to a collected frontier notable / keystone.
    - Never emits jewel_socket, mastery, ascendancy, class_start, weapon-set, or excluded nodes.
    - Breaks equal-length shortest-path ties deterministically by lexicographically smallest path.
    - Orders output by static priority: keystone -> notable -> on-path small, path_cost asc, node_id asc.
    """
    if max_hops < 1:
        raise InputError(
            "invalid_arguments",
            f"max_hops must be >= 1 (got {max_hops}).",
            "Pass a positive integer for max_hops.",
        )

    start_id = class_info.start_node_id
    sources = set(allocated_normal) | {start_id}
    forbidden = set(blocked_nodes or ()) | (set(exclude_nodes or ()) - sources)

    dist: dict[int, int] = {s: 0 for s in sources}
    best_path: dict[int, tuple[int, ...]] = {s: () for s in sources}
    current_level = sorted(sources)

    primary_targets: dict[int, tuple[tuple[int, ...], bool]] = {}
    depth = 0
    while current_level:
        depth += 1
        next_level: dict[int, tuple[int, ...]] = {}
        for u in current_level:
            base_path = best_path[u]
            for v in sorted(_neighbors(u, start_id, index, forbidden)):
                if v in dist:
                    continue
                cand_path = base_path + (v,)
                prev = next_level.get(v)
                if prev is None or cand_path < prev:
                    next_level[v] = cand_path
        if not next_level:
            break

        expanded = depth > max_hops
        found_this_level = False
        for v, path in next_level.items():
            dist[v] = depth
            best_path[v] = path
            node = index.nodes.get(v)
            if node is not None and node.node_type in ("notable", "keystone"):
                primary_targets[v] = (path, expanded)
                found_this_level = True

        if depth >= max_hops and (primary_targets or found_this_level):
            break
        current_level = sorted(next_level)

    if not primary_targets:
        return []

    candidates: list[FrontierCandidate] = []
    on_path_small: dict[int, list[int]] = {}
    on_path_expanded: dict[int, bool] = {}

    for nid, (path, expanded) in primary_targets.items():
        node = index.nodes[nid]
        candidates.append(
            FrontierCandidate(
                node_id=nid,
                name=node.name,
                node_type=node.node_type,
                path=path,
                path_cost=len(path),
                radius_expanded=expanded,
            )
        )
        if len(path) > 1:
            first_hop = path[0]
            first_node = index.nodes.get(first_hop)
            if first_node is not None and first_node.node_type in ("small", "travel_attribute"):
                on_path_small.setdefault(first_hop, []).append(nid)
                on_path_expanded[first_hop] = on_path_expanded.get(first_hop, False) or expanded

    for nid, targets in on_path_small.items():
        node = index.nodes[nid]
        candidates.append(
            FrontierCandidate(
                node_id=nid,
                name=node.name,
                node_type=node.node_type,
                path=(nid,),
                path_cost=1,
                radius_expanded=on_path_expanded[nid],
                on_path_to=tuple(sorted(targets)),
            )
        )

    candidates.sort(key=lambda c: (FRONTIER_TYPE_RANK.get(c.node_type, 3), c.path_cost, c.node_id))
    return candidates


def apply_tree_op(
    *,
    current_normal: set[int],
    target_nodes: list[int],
    mode: str,
    cascade: bool,
    class_info: ClassInfo,
    index: GameIndex,
    blocked_nodes: set[int] | None = None,
) -> TreeOpPlan:
    if mode not in ("replace", "add", "remove"):
        raise InputError(
            "invalid_tree_mode",
            f"Unsupported set_tree mode {mode!r}.",
            "Use 'replace', 'add', or 'remove'.",
        )

    start_id = class_info.start_node_id
    blocked = set(blocked_nodes or ())
    for nid in target_nodes:
        node = index.nodes.get(nid)
        if node is None:
            raise InputError(
                "unknown_node_id",
                f"Passive node ID {nid} does not exist in tree version {index.tree_version}.",
                "Use poe2_tree_lookup to find valid node IDs.",
            )
        if nid != start_id and not node.is_normal_passive:
            raise InputError(
                "unknown_node_id",
                f"Node {nid} ({node.name}) is not an editable normal passive node.",
                "poe2_pob_set_tree edits normal passives only.",
            )
        if nid in blocked:
            raise InputError(
                "unknown_node_id",
                f"Node {nid} ({node.name}) belongs to a weapon-set passive subgraph and cannot be edited here.",
                "poe2_pob_set_tree edits normal passives only and preserves weapon-set passives.",
            )

    requested = [nid for nid in target_nodes if nid != start_id]
    requested_set = set(requested)

    if mode == "replace":
        allowed = requested_set | {start_id}
        reachable = _reachable_from_start(start_id, allowed, index, blocked)
        disconnected = sorted(requested_set - reachable)
        if disconnected:
            raise InputError(
                "tree_disconnected",
                f"Nodes are not connected to {class_info.name} start ({start_id}): {disconnected[:10]}.",
                "Include a connected path from the class start or use mode='add'.",
            )
        return TreeOpPlan(normal_nodes=set(requested_set), path_nodes_added=[], nodes_cascade_removed=[])

    if mode == "add":
        accumulated = set(current_normal)
        path_added: list[int] = []
        path_added_set: set[int] = set()
        for target in requested:
            if target in accumulated:
                continue
            path = _shortest_path(accumulated | {start_id}, target, start_id, index, blocked)
            if path is None:
                raise InputError(
                    "tree_disconnected",
                    f"Node {target} cannot be reached from the {class_info.name} normal passive tree.",
                    "Verify the node belongs to the main passive graph.",
                )
            for nid in path:
                if nid != target and nid not in accumulated and nid not in requested_set and nid not in path_added_set:
                    path_added.append(nid)
                    path_added_set.add(nid)
                accumulated.add(nid)
        return TreeOpPlan(normal_nodes=accumulated, path_nodes_added=path_added, nodes_cascade_removed=[])

    # mode == "remove"
    remaining = set(current_normal) - requested_set
    reachable = _reachable_from_start(start_id, remaining | {start_id}, index, blocked)
    orphaned = sorted(remaining - reachable)
    if orphaned and not cascade:
        raise InputError(
            "tree_disconnected",
            f"Removing nodes would orphan {len(orphaned)} node(s): {orphaned[:10]}.",
            "Pass cascade=true to also remove dependent nodes.",
        )
    final_normal = remaining - set(orphaned)
    return TreeOpPlan(normal_nodes=final_normal, path_nodes_added=[], nodes_cascade_removed=orphaned)


def validate_node_overrides(
    raw_overrides: dict[str | int, str] | None,
    allocated_normal: set[int],
    index: GameIndex,
) -> dict[int, AttrName]:
    if not raw_overrides:
        return {}
    validated: dict[int, AttrName] = {}
    for raw_key, raw_attr in raw_overrides.items():
        if isinstance(raw_key, int):
            nid = raw_key
        elif isinstance(raw_key, str) and raw_key.strip().isdigit():
            nid = int(raw_key.strip())
        else:
            raise InputError(
                "unknown_node_id",
                f"Invalid node_overrides key {raw_key!r}.",
                "Use numeric passive node IDs.",
            )
        node = index.nodes.get(nid)
        if node is None:
            raise InputError(
                "unknown_node_id",
                f"Node ID {nid} in node_overrides does not exist.",
                "Use poe2_tree_lookup to find valid node IDs.",
            )
        if not node.attribute_choice:
            raise InputError(
                "invalid_node_override",
                f"Node {nid} ({node.name}) is not an attribute-choice node.",
                "Only attribute travel nodes (attribute_choice=true) accept overrides.",
            )
        if nid not in allocated_normal:
            raise InputError(
                "invalid_node_override",
                f"Node {nid} is not allocated in the resulting tree.",
                "Allocate the attribute node before overriding it.",
            )
        attr = VALID_ATTRS.get(str(raw_attr).strip().lower())
        if attr is None:
            raise InputError(
                "invalid_node_override",
                f"Invalid attribute {raw_attr!r} for node {nid}.",
                "Use 'str', 'dex', or 'int'.",
            )
        validated[nid] = attr
    return validated


def resolve_auto_overrides(
    *,
    allocated_normal: set[int],
    manual_overrides: dict[int, AttrName],
    class_info: ClassInfo,
    index: GameIndex,
    current_attrs: dict[AttrName, float] | None = None,
    required_attrs: dict[AttrName, float] | None = None,
    prev_auto_assignment: dict[int, AttrName] | None = None,
) -> dict[int, tuple[AttrName, bool]]:
    """Assign attribute choices for all allocated attribute travel nodes.

    Manual overrides stay fixed (auto=False). Unassigned nodes first cover any
    attribute deficits (equipment/gem ReqStr/ReqDex/ReqInt measured by PoB2),
    and any surplus goes to the class primary attribute (auto=True).
    """
    attr_nodes = sorted(
        nid for nid in allocated_normal if index.nodes[nid].attribute_choice
    )
    primary = class_info.primary_attribute
    resolved: dict[int, tuple[AttrName, bool]] = {}
    auto_ids: list[int] = []

    for nid in attr_nodes:
        if nid in manual_overrides:
            resolved[nid] = (manual_overrides[nid], False)
        else:
            auto_ids.append(nid)

    if not auto_ids:
        return resolved

    if current_attrs is None or required_attrs is None:
        for nid in auto_ids:
            resolved[nid] = (primary, True)
        return resolved

    # Strip the contribution of the pass-1 auto nodes to get baseline attributes.
    sim: dict[AttrName, float] = {
        "str": float(current_attrs.get("str") or 0.0),
        "dex": float(current_attrs.get("dex") or 0.0),
        "int": float(current_attrs.get("int") or 0.0),
    }
    if prev_auto_assignment:
        for nid in auto_ids:
            prev_attr = prev_auto_assignment.get(nid)
            if prev_attr in sim:
                sim[prev_attr] -= 5.0

    req: dict[AttrName, float] = {
        "str": float(required_attrs.get("str") or 0.0),
        "dex": float(required_attrs.get("dex") or 0.0),
        "int": float(required_attrs.get("int") or 0.0),
    }

    tie_order: list[AttrName] = [primary] + [a for a in ("str", "dex", "int") if a != primary]
    tie_rank = {a: i for i, a in enumerate(tie_order)}

    for nid in auto_ids:
        deficits = [(req[a] - sim[a], -tie_rank[a], a) for a in ("str", "dex", "int") if req[a] > sim[a]]
        if deficits:
            deficits.sort(reverse=True)
            chosen = deficits[0][2]
        else:
            chosen = primary
        sim[chosen] += 5.0
        resolved[nid] = (chosen, True)

    return resolved
