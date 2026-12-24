"""Diagrams as data: the module map from facts, and limits on what a model proposes."""

from __future__ import annotations

from mira.kb.check import Checker
from mira.kb.types import Diagram, DiagramEdge, DiagramNode, Evidence, Snapshot

# (nodes, arrows) a reader can still take in.
LIMITS = {"module_map": (15, 25), "sequence": (8, 20), "flow": (12, 20), "architecture": (12, 20)}


def module_map(snapshot: Snapshot) -> Diagram:
    """Modules and their summed imports; exact by construction, no model."""
    edges = sorted(snapshot.module_edges(), key=lambda e: (-e.count, e.source, e.target))
    modules = snapshot.modules()
    weight = dict.fromkeys((m.name for m in modules), 0)
    for e in edges:
        for name in (e.source, e.target):
            if name in weight:
                weight[name] += e.count
    ranked = sorted(modules, key=lambda m: (-weight[m.name], -m.lines, m.name))
    max_nodes, max_edges = LIMITS["module_map"]
    ids = {m.name: f"m{i}" for i, m in enumerate(ranked[:max_nodes])}
    drawn = [e for e in edges if e.source in ids and e.target in ids and e.source != e.target]
    omitted = [f"module {m.name}" for m in ranked[max_nodes:]]
    hidden = len([e for e in edges if e.source != e.target]) - min(len(drawn), max_edges)
    if hidden:
        omitted.append(f"{hidden} smaller import links")

    def evidence(example: str) -> list[Evidence]:
        path, _, number = example.rpartition(":")
        text = snapshot.text(path) if path and number.isdigit() else None
        lines = (text or "").splitlines()
        line = int(number) if number.isdigit() else 0
        if not 0 < line <= len(lines):
            return []
        return [Evidence(path=path, start=line, end=line, quote=lines[line - 1].strip())]

    return Diagram(
        kind="module_map",
        title="Module map",
        nodes=[DiagramNode(id=ids[m.name], label=m.name) for m in ranked[:max_nodes]],
        edges=[
            DiagramEdge(
                source=ids[e.source],
                target=ids[e.target],
                label=str(e.count),
                evidence=evidence(e.example),
                status="proven",
            )
            for e in drawn[:max_edges]
        ],
        omitted=omitted,
        note="Arrows are imports; the number counts them.",
    )


def validate(checker: Checker, diagram: Diagram) -> Diagram:
    """Check every arrow, drop what names nothing, and list what did not fit."""
    max_nodes, max_edges = LIMITS[diagram.kind]
    omitted = list(diagram.omitted)
    nodes: dict[str, DiagramNode] = {}
    for node in diagram.nodes:
        if node.id in nodes:
            continue
        missing_path = (
            node.path and node.path not in checker.files and node.path not in checker.dirs
        )
        missing_symbol = node.symbol and not checker.symbol_of(node)
        if node.shape != "external" and (missing_path or missing_symbol):
            omitted.append(f"{node.label}: not found in the repository")
        elif len(nodes) >= max_nodes:
            omitted.append(f"{node.label}: over the limit of {max_nodes}")
        else:
            nodes[node.id] = node

    checked = checker.diagram(diagram.model_copy(update={"nodes": list(nodes.values())}))
    edges: list[DiagramEdge] = []
    for edge in checked.edges:
        source, target = nodes.get(edge.source), nodes.get(edge.target)
        name = f"{source.label if source else edge.source} to "
        name += target.label if target else edge.target
        if edge.status == "rejected":
            omitted.append(f"{name}: {edge.reason}")
        elif len(edges) >= max_edges:
            omitted.append(f"{name}: over the limit of {max_edges} arrows")
        else:
            edges.append(edge)
    used = {e.source for e in edges} | {e.target for e in edges}
    return checked.model_copy(
        update={
            "nodes": [n for n in nodes.values() if n.id in used],
            "edges": edges,
            "omitted": omitted,
        }
    )
