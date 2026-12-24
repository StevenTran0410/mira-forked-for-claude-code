"""The code checks against planted true and false statements and arrows."""

from __future__ import annotations

import pytest

from mira.kb.check import UNIVERSAL_REASON, Checker, check_edge, check_statement
from mira.kb.diagrams import module_map, validate
from mira.kb.types import Diagram, DiagramEdge, DiagramNode, Evidence, Statement
from tests.kb_fakes import FakeSnapshot, real_snapshot

API, STORE, CACHE = "app/api.py", "app/store.py", "app/cache.py"


@pytest.fixture(params=["fake", "real"])
def snapshot(request, tmp_path):
    return FakeSnapshot() if request.param == "fake" else real_snapshot(tmp_path)


def said(text: str, path: str = "", quote: str = "", start: int = 0) -> Statement:
    evidence = [Evidence(path=path, quote=quote, start=start)] if path else []
    return Statement(text=text, evidence=evidence)


TRUE_STATEMENTS = [
    said("`handle` loads the user first.", API, "user = load_user(request)"),
    said("An empty request returns `None`.", API, "if not request:\n    return None"),
    said("`Store.save` validates the item.", STORE, "self.validate(item)", 99),
    said("The result is serialised with `json.dumps`.", API, "return json.dumps(user)"),
    said("`app/store.py` defines `Store`.", STORE, "class Store:"),
    said("`write_row(item)` prints each key.", STORE, "for key in item:\n print(key)"),
    said("`store.save` receives the user.", API, "store.save(user)"),
    said("The store lives in `app`.", API, "from app.store import Store, load_user"),
    said("`app.store.load_user` wraps the request.", STORE, 'return {"id": request}'),
    said("Saving goes through `Cache.save` too.", CACHE, "def save(self, item):"),
    said("`load_user` returns a dictionary.", STORE, 'return {\u200b"id": request}'),
    said("The service stores what users send."),
    said("`app/cache.py` holds a second class."),
    said("`handle` creates a `Store`.", API, "store = Store()"),
    said("`handle` takes a `request`.", API, "def handle(request):"),
    said("It imports `json`.", API, "import json"),
    said(
        "The import names `Store` and `load_user`.", API, "from app.store import Store, load_user"
    ),
    said("`Store.validate` returns a boolean.", STORE, "return bool(item)"),
    said("`validate` takes an `item`.", STORE, "def validate(self, item):"),
    said("`load_user` receives the `request`.", STORE, "def load_user(request):"),
    said("`write_row` loops over the item.", STORE, "for key in item:"),
    said("`Cache.save` hands the item back.", CACHE, "return item"),
    said("`dumps` converts its value with `str`.", CACHE, "return str(value)"),
    said("`app.cache` defines `Cache`.", CACHE, "class Cache:"),
    said("`store.py` holds the storage code.", STORE, "class Store:"),
    said("Saving calls `self.validate(item)` first.", STORE, "self.validate(item)"),
]

# (kind of lie, statement)
FALSE_STATEMENTS = [
    ("wrong path", said("`handle` loads the user.", "app/web.py", "user = load_user(request)")),
    ("wrong file", said("`handle` loads the user.", STORE, "user = load_user(request)")),
    ("path traversal", said("It reads a file.", "../../etc/passwd", "root:x:0:0")),
    ("invented quote", said("`handle` retries.", API, "retry(load_user, times=3)")),
    ("altered quote", said("The row is written.", STORE, "write_rows(item)")),
    ("half identifier", said("The user is loaded.", API, "ser = load_us")),
    ("quote of one bracket", said("Errors are swallowed.", API, ")")),
    ("unknown identifier", said("`delete_everything` runs here.", API, "store.save(user)")),
    ("unknown method", said("`Store.commit` is called.", API, "store.save(user)")),
    ("unknown path", said("`app/queue.py` receives it.", API, "store.save(user)")),
    ("unknown, no evidence", said("Jobs go to `RetryQueue`.")),
    ("unknown in expression", said("It runs `store.save(secret_key)`.", API, "store.save(user)")),
    (
        "second quote invented",
        Statement(
            text="Both steps run.",
            evidence=[
                Evidence(path=API, quote="store.save(user)"),
                Evidence(path=API, quote="store.flush()"),
            ],
        ),
    ),  # fmt: skip
    ("universal only", said("Only `handle` saves users.", API, "store.save(user)")),
    ("universal never", said("It never fails.", API, "store.save(user)")),
    ("universal always", said("The item is always valid.", STORE, "self.validate(item)")),
    ("universal all", said("All rows are written.", STORE, "write_row(item)")),
    ("empty", said("  ", API, "store.save(user)")),
]

# What code cannot decide: these pass and are left to the model check.
UNDETECTABLE_STATEMENTS = [
    ("meaning reversed", said("`handle` deletes the user.", API, "store.save(user)")),
    ("existing but wrong name", said("`write_row` loads it.", API, "user = load_user(request)")),
    ("comment as proof", said("The cache loads users.", CACHE, "handle() calls load_user")),
    ("unsourced lie", said("Data is encrypted at rest.")),
]


def test_the_planted_set_is_balanced():
    false = len(FALSE_STATEMENTS) + len(FALSE_ARROWS)
    true = len(TRUE_STATEMENTS) + len(TRUE_ARROWS)
    assert false >= 20 and true >= false


def test_true_statements_pass(snapshot):
    for statement in TRUE_STATEMENTS:
        result = check_statement(snapshot, statement)
        assert result.status in ("quoted", "unchecked"), (statement.text, result.reason)
        assert result.reason == "", statement.text


def test_false_statements_are_caught(snapshot):
    missed = []
    for kind, statement in FALSE_STATEMENTS:
        result = check_statement(snapshot, statement)
        caught = result.status == "rejected" or result.reason == UNIVERSAL_REASON
        if not caught:
            missed.append(kind)
    assert not missed


def test_limits_of_the_code_checks(snapshot):
    for kind, statement in UNDETECTABLE_STATEMENTS:
        assert check_statement(snapshot, statement).status != "rejected", kind


def test_line_numbers_follow_the_quote(snapshot):
    result = check_statement(snapshot, said("It saves.", API, "store.save(user)", 400))
    assert (result.evidence[0].start, result.evidence[0].end) == (11, 11)
    assert result.status == "quoted"


def test_nearest_occurrence_wins(snapshot):
    near_top = check_statement(snapshot, said("x", STORE, "def save(self, item)", 1))
    assert near_top.evidence[0].start == 2


def node(id: str, path: str = "", symbol: str = "", **kw) -> DiagramNode:
    return DiagramNode(id=id, label=symbol or id, path=path, symbol=symbol, **kw)


NODES = [
    node("handle", API, "handle"),
    node("load", STORE, "load_user"),
    node("cls", STORE, "Store"),
    node("save", STORE, "Store.save"),
    node("validate", STORE, "Store.validate"),
    node("write", STORE, "write_row"),
    node("cache", CACHE, "Cache.save"),
    node("cdumps", CACHE, "dumps"),
    node("ghost", STORE, "Store.purge"),
    node("lib", shape="external"),
]


def sequence(*edges: DiagramEdge) -> Diagram:
    return Diagram(kind="sequence", title="Saving", nodes=NODES, edges=list(edges))


def arrow(source: str, target: str, quote: str = "", path: str = API, **kw) -> DiagramEdge:
    evidence = [Evidence(path=path, quote=quote)] if quote else []
    return DiagramEdge(source=source, target=target, label="call", evidence=evidence, **kw)


TRUE_ARROWS = [
    arrow("handle", "load", "user = load_user(request)"),
    arrow("handle", "cls", "store = Store()"),
    arrow("save", "validate", "self.validate(item)", STORE),
    arrow("save", "write", "write_row(item)", STORE),
]

FALSE_ARROWS = [
    ("swapped ends", arrow("load", "handle", "user = load_user(request)")),
    ("wrong sender", arrow("validate", "write", "write_row(item)", STORE)),
    ("swapped callee", arrow("handle", "load", "store.save(user)")),
    ("wrong class same name", arrow("handle", "cache", "store.save(user)")),
    ("library call as own", arrow("handle", "cdumps", "return json.dumps(user)")),
    ("callee does not exist", arrow("save", "ghost", "self.validate(item)", STORE)),
    ("unknown node", arrow("handle", "nowhere", "store.save(user)")),
    ("invented call line", arrow("handle", "write", "write_row(user)")),
    ("line outside sender", arrow("save", "validate", "def validate(self, item):", STORE)),
    ("no quote", arrow("handle", "load")),
    ("comment as call", arrow("handle", "load", "handle() calls load_user(request)", CACHE)),
    ("import as call", arrow("handle", "load", "import Store, load_user")),
]


def test_true_arrows_are_proven(snapshot):
    for edge in TRUE_ARROWS:
        result = check_edge(snapshot, sequence(edge), edge)
        assert result.status == "proven", (edge.target, result.reason)


def test_false_arrows_are_never_proven(snapshot):
    for kind, edge in FALSE_ARROWS:
        result = check_edge(snapshot, sequence(edge), edge)
        assert result.status != "proven", kind


def test_ambiguous_name_is_named(snapshot):
    # Either the facts resolve the receiver and reject, or they cannot and say so.
    edge = arrow("handle", "cache", "store.save(user)")
    result = check_edge(snapshot, sequence(edge), edge)
    if result.status == "rejected":
        assert "Store.save" in result.reason
    else:
        assert (result.status, result.reason) == ("quoted", "name matches 2 definitions")


def test_name_with_several_definitions_is_not_proven(tmp_path):
    files = {
        "a.py": "class A:\n    def run(self):\n        pass\n",
        "b.py": "class B:\n    def run(self):\n        pass\n",
        "c.py": "def go(thing):\n    thing.run()\n",
    }
    snap = real_snapshot(tmp_path, files)
    diagram = Diagram(
        kind="sequence",
        title="t",
        nodes=[node("go", "c.py", "go"), node("run", "a.py", "A.run")],
        edges=[arrow("go", "run", "thing.run()", "c.py")],
    )
    result = check_edge(snap, diagram, diagram.edges[0])
    assert (result.status, result.reason) == ("quoted", "name matches 2 definitions")


def test_order_outside_a_block_is_marked(snapshot):
    edges = [TRUE_ARROWS[1], TRUE_ARROWS[0]]
    checked = Checker(snapshot).diagram(sequence(*edges))
    assert [e.status for e in checked.edges] == ["proven", "quoted"]
    assert checked.edges[1].reason == "out of source order"
    looped = [e.model_copy(update={"block": "loop: again"}) for e in edges]
    assert all(e.status == "proven" for e in Checker(snapshot).diagram(sequence(*looped)).edges)


def test_flow_decision_needs_a_branch_line(snapshot):
    nodes = [node("d", API, "handle", shape="decision"), node("end", shape="external")]
    diagram = Diagram(kind="flow", title="t", nodes=nodes)
    good = arrow("d", "end", "if not request:")
    assert check_edge(snapshot, diagram, good).status == "quoted"
    for bad in (
        arrow("d", "end", "user = load_user(request)"),
        arrow("d", "end", "for key in item:", STORE),
        arrow("d", "end"),
    ):
        assert check_edge(snapshot, diagram, bad).status == "rejected"


def test_process_link_needs_both_ends(snapshot):
    nodes = [node("api", API), node("store", STORE)]
    diagram = Diagram(kind="architecture", title="t", nodes=nodes)
    both = arrow("api", "store", "store.save(user)")
    both.evidence.append(Evidence(path=STORE, quote="def save(self, item):"))
    assert check_edge(snapshot, diagram, both).status == "quoted"
    one = arrow("api", "store", "store.save(user)")
    assert check_edge(snapshot, diagram, one).status == "unchecked"


def test_module_map_is_exact():
    snapshot = FakeSnapshot()
    diagram = module_map(snapshot)
    assert diagram.edges and len(diagram.nodes) <= 15
    checker = Checker(snapshot)
    assert all(checker.edge(diagram, e).status == "proven" for e in diagram.edges)
    reversed_edge = diagram.edges[0].model_copy(
        update={"source": diagram.edges[0].target, "target": diagram.edges[0].source}
    )
    assert checker.edge(diagram, reversed_edge).status == "rejected"


def test_limits_are_listed_not_cut(snapshot):
    nodes = [node(f"x{i}", shape="external") for i in range(9)] + [node("ghost", STORE, "nope")]
    edges = [arrow(f"x{i}", f"x{i + 1}", "store.save(user)") for i in range(8)]
    result = validate(
        Checker(snapshot), Diagram(kind="sequence", title="t", nodes=nodes, edges=edges)
    )
    assert len(result.nodes) == 8
    assert any("over the limit" in o for o in result.omitted)
    assert any("not found" in o for o in result.omitted)
