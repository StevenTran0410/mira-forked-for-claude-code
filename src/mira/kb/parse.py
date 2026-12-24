"""One tree-sitter pass per file: symbols, imports, calls and the hints resolution needs."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field

import tree_sitter_javascript
import tree_sitter_python
import tree_sitter_typescript
from tree_sitter import Language, Node, Parser

from mira.kb.types import CallSite, ImportFact, Symbol

logger = logging.getLogger(__name__)

# Bump on any change to what a parse or a search document contains: the cache is rebuilt.
PARSER_VERSION = 1

LANGUAGES = {
    ".py": "python",
    ".pyi": "python",
    ".ts": "typescript",
    ".mts": "typescript",
    ".cts": "typescript",
    ".tsx": "tsx",
    ".js": "javascript",
    ".jsx": "javascript",
    ".mjs": "javascript",
    ".cjs": "javascript",
}

_GRAMMARS = {
    "python": Language(tree_sitter_python.language()),
    "typescript": Language(tree_sitter_typescript.language_typescript()),
    "tsx": Language(tree_sitter_typescript.language_tsx()),
    "javascript": Language(tree_sitter_javascript.language()),
}

_ROUTE_VERBS = {"get", "post", "put", "delete", "patch", "head", "options", "route", "websocket"}
_FUNCTION_VALUES = {"arrow_function", "function_expression", "function", "generator_function"}
_WRAPPERS = {"memo", "forwardRef", "useCallback", "observer", "debounce", "throttle", "lazy"}
_REACT_ROOTS = {"createRoot", "hydrateRoot"}


@dataclass(frozen=True)
class Binding:
    """A local name introduced by an import; imported == "" means the module itself."""

    local: str
    module: str
    imported: str
    scope: str
    line: int


@dataclass
class ParsedFile:
    language: str
    parsed: bool = True
    symbols: list[Symbol] = field(default_factory=list)
    imports: list[ImportFact] = field(default_factory=list)
    bindings: list[Binding] = field(default_factory=list)
    calls: list[CallSite] = field(default_factory=list)
    shadowed: list[int] = field(default_factory=list)  # calls whose root name is a local variable
    bases: dict[str, list[str]] = field(default_factory=dict)
    default_export: str = ""
    marks: list[tuple[str, str]] = field(default_factory=list)  # (qualname, entry point reason)


@dataclass(frozen=True)
class _Ctx:
    prefix: str = ""  # qualname prefix for new symbols
    scope: str = ""  # enclosing function, "" at module level
    in_class: bool = False
    owner: str = ""  # symbol that owns calls made here


def _text(node: Node | None) -> str:
    return node.text.decode("utf-8", "replace") if node is not None and node.text else ""


def _span(node: Node) -> tuple[int, int]:
    start = node.start_point[0] + 1
    end_row, end_col = node.end_point
    end = end_row if end_col == 0 and end_row >= start else end_row + 1
    return start, max(start, end)


def _string_value(node: Node | None) -> str:
    if node is None or node.type != "string":
        return ""
    return _text(node).lstrip("rbuRBU").strip("\"'`")


def _join(prefix: str, name: str) -> str:
    return f"{prefix}.{name}" if prefix else name


def _identifiers(node: Node | None) -> list[str]:
    """Names bound by a parameter list or assignment target."""
    found: list[str] = []
    stack = [node] if node is not None else []
    while stack:
        cur = stack.pop()
        if cur.type in ("identifier", "shorthand_property_identifier_pattern"):
            found.append(_text(cur))
            continue
        if cur.type in ("attribute", "subscript", "member_expression", "subscript_expression"):
            continue
        skip = {
            cur.child_by_field_name(f)
            for f in ("type", "value", "right")
            if cur.type != "as_pattern"
        }
        stack.extend(c for c in cur.named_children if c not in skip and c.type != "type_annotation")
    return found


class _Walker:
    def __init__(self, path: str, data: bytes, language: str) -> None:
        self.path = path
        self.lines = data.decode("utf-8", "replace").split("\n")
        self.out = ParsedFile(language=language)
        self.locals: dict[str, set[str]] = {}
        self.stack: list[tuple[Node, _Ctx]] = []

    # ── shared ──────────────────────────────────────────────────────────

    def push(self, nodes: list[Node], ctx: _Ctx) -> None:
        self.stack.extend((n, ctx) for n in reversed(nodes))

    def symbol(
        self, ctx: _Ctx, name: str, kind: str, outer: Node, inner: Node, body: Node | None
    ) -> _Ctx:
        """Record a symbol and return the context for its body."""
        qualname = _join(ctx.prefix, name)
        start, end = _span(outer)
        head = inner.text or b""
        if body is not None:
            head = head[: max(0, body.start_byte - inner.start_byte)]
        signature = " ".join(head.decode("utf-8", "replace").split()).rstrip("{:= ")[:200]
        if kind in ("type", "interface", "variable"):
            signature = signature.split("{")[0].strip()
        self.out.symbols.append(Symbol(self.path, qualname, name, kind, start, end, signature))
        is_function = kind in ("function", "method")
        return _Ctx(
            prefix=qualname,
            scope=qualname if is_function else ctx.scope,
            in_class=kind in ("class", "interface", "variable"),
            owner=qualname,
        )

    def call(self, ctx: _Ctx, node: Node, name: str, receiver: str) -> None:
        if not name:
            return
        line = node.start_point[0] + 1
        text = self.lines[line - 1].strip()[:200] if line <= len(self.lines) else ""
        self.out.calls.append(CallSite(self.path, line, ctx.owner, name, receiver, text))

    def receiver(self, node: Node | None) -> str:
        if node is None:
            return ""
        if node.type in ("call", "call_expression"):
            inner = _text(node.child_by_field_name("function"))
            return ("".join(inner.split()) + "()")[:80]
        if node.type in ("string", "concatenated_string", "template_string"):
            return '""'
        return "".join(_text(node).split()).replace("?.", ".").rstrip("!")[:80]

    def add_import(self, node: Node, module: str, names: tuple[str, ...]) -> None:
        self.out.imports.append(ImportFact(self.path, node.start_point[0] + 1, module, names))

    def bind(self, ctx: _Ctx, node: Node, local: str, module: str, imported: str) -> None:
        self.out.bindings.append(
            Binding(local, module, imported, ctx.scope, node.start_point[0] + 1)
        )

    def local(self, ctx: _Ctx, names: list[str]) -> None:
        if ctx.scope:
            self.locals.setdefault(ctx.scope, set()).update(names)

    def finish(self) -> ParsedFile:
        for i, site in enumerate(self.out.calls):
            root = (site.receiver or site.name).split(".")[0].split("(")[0]
            scope = site.caller
            while scope:
                if root in self.locals.get(scope, ()):
                    self.out.shadowed.append(i)
                    break
                scope = scope.rpartition(".")[0]
        return self.out

    # ── Python ──────────────────────────────────────────────────────────

    def python(self, node: Node, ctx: _Ctx) -> None:
        kind = node.type
        if kind == "decorated_definition":
            definition = node.child_by_field_name("definition")
            decorators = [c for c in node.named_children if c.type == "decorator"]
            if definition is not None:
                self.py_definition(definition, node, ctx, decorators)
            self.push(decorators, ctx)
            return
        if kind in ("function_definition", "class_definition"):
            self.py_definition(node, node, ctx, [])
            return
        if kind == "call":
            function = node.child_by_field_name("function")
            if function is not None and function.type == "identifier":
                self.call(ctx, node, _text(function), "")
            elif function is not None and function.type == "attribute":
                name = _text(function.child_by_field_name("attribute"))
                self.call(ctx, node, name, self.receiver(function.child_by_field_name("object")))
                if name == "parse_args" and ctx.owner:
                    self.out.marks.append((ctx.owner, "command"))
        elif kind == "import_statement":
            for child in node.children_by_field_name("name"):
                module = _text(child.child_by_field_name("name") or child)
                alias = _text(child.child_by_field_name("alias"))
                self.add_import(node, module, ())
                self.bind(ctx, node, alias or module, module, "")
            return
        elif kind == "import_from_statement":
            module = "".join(_text(node.child_by_field_name("module_name")).split())
            names = []
            for child in node.children_by_field_name("name"):
                name = _text(child.child_by_field_name("name") or child)
                names.append(name)
                alias = _text(child.child_by_field_name("alias"))
                self.bind(ctx, node, alias or name, module, name)
            if any(c.type == "wildcard_import" for c in node.named_children):
                names.append("*")
                self.bind(ctx, node, "*", module, "*")
            self.add_import(node, module, tuple(names))
            return
        elif kind in ("assignment", "augmented_assignment"):
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            if (
                right is not None
                and right.type == "lambda"
                and not ctx.scope
                and left is not None
                and left.type == "identifier"
            ):
                symbol_kind = "method" if ctx.in_class else "function"
                body = right.child_by_field_name("body")
                inner = self.symbol(ctx, _text(left), symbol_kind, node, node, body)
                self.push([right], inner)
                return
            self.local(ctx, _identifiers(left))
        elif kind in ("for_statement", "for_in_clause"):
            self.local(ctx, _identifiers(node.child_by_field_name("left")))
        elif kind == "as_pattern":
            self.local(ctx, _identifiers(node.child_by_field_name("alias")))
        elif kind == "if_statement" and not ctx.prefix:
            condition = _text(node.child_by_field_name("condition"))
            if "__name__" in condition and "__main__" in condition:
                self.out.marks.append(("", "main"))
        self.push(node.named_children, ctx)

    def py_definition(self, node: Node, outer: Node, ctx: _Ctx, decorators: list[Node]) -> None:
        name = _text(node.child_by_field_name("name"))
        body = node.child_by_field_name("body")
        if not name:
            self.push(node.named_children, ctx)
            return
        if node.type == "class_definition":
            inner = self.symbol(ctx, name, "class", outer, node, body)
            supers = node.child_by_field_name("superclasses")
            if supers is not None:
                self.out.bases[inner.prefix] = [
                    "".join(_text(c).split("[")[0].split())
                    for c in supers.named_children
                    if c.type in ("identifier", "attribute", "subscript")
                ]
                self.push([supers], ctx)
        else:
            inner = self.symbol(
                ctx, name, "method" if ctx.in_class else "function", outer, node, body
            )
            params = node.child_by_field_name("parameters")
            if params is not None:
                self.local(inner, _identifiers(params))
                self.push([params], ctx)
            for decorator in decorators:
                self.py_marks(decorator, inner.prefix)
        if body is not None:
            self.push([body], inner)

    def py_marks(self, decorator: Node, qualname: str) -> None:
        expr = decorator.named_children[0] if decorator.named_children else None
        args = None
        if expr is not None and expr.type == "call":
            args = expr.child_by_field_name("arguments")
            expr = expr.child_by_field_name("function")
        head, _, last = "".join(_text(expr).split()).rpartition(".")
        if last in ("command", "group") and (head or args is not None):
            self.out.marks.append((qualname, "command"))
        elif head and args is not None and last in _ROUTE_VERBS | {"api_route"}:
            first = args.named_children[0] if args.named_children else None
            route = _string_value(first)
            if first is not None and first.type == "string" and route[:1] in ("/", ""):
                self.out.marks.append((qualname, "route"))

    # ── TypeScript / JavaScript ─────────────────────────────────────────

    def script(self, node: Node, ctx: _Ctx) -> None:
        kind = node.type
        outer = node.parent if node.parent and node.parent.type == "export_statement" else node
        name_node = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        if kind == "export_statement":
            self.export(node, ctx)
        elif kind == "import_statement":
            self.es_import(node, ctx)
            return
        elif kind in ("function_declaration", "generator_function_declaration"):
            if name_node is not None:
                symbol_kind = "method" if ctx.in_class else "function"
                inner = self.symbol(ctx, _text(name_node), symbol_kind, outer, node, body)
                self.function_body(node, inner, ctx)
                return
        elif kind in ("class_declaration", "abstract_class_declaration", "class"):
            if name_node is not None and body is not None:
                inner = self.symbol(ctx, _text(name_node), "class", outer, node, body)
                self.heritage(node, inner.prefix)
                self.push([body], inner)
                return
        elif kind in ("method_definition", "method_signature", "abstract_method_signature"):
            if name_node is not None and ctx.in_class:
                inner = self.symbol(ctx, _text(name_node), "method", node, node, body)
                self.function_body(node, inner, ctx)
                return
        elif kind in ("public_field_definition", "field_definition"):
            field_name = name_node or node.child_by_field_name("property")
            value = node.child_by_field_name("value")
            function = self.function_value(value, _text(field_name))
            if field_name is not None and function is not None:
                self.assigned(ctx, _text(field_name), "method", node, node, value, function)
                return
        elif kind == "pair" and ctx.in_class:
            key = node.child_by_field_name("key")
            value = node.child_by_field_name("value")
            function = self.function_value(value, _text(key))
            if key is not None and function is not None:
                self.assigned(ctx, _text(key).strip("\"'"), "method", node, node, value, function)
                return
        elif kind == "variable_declarator":
            if self.declarator(node, ctx):
                return
        elif kind == "interface_declaration" and name_node is not None:
            self.symbol(ctx, _text(name_node), "interface", outer, node, body)
            return
        elif kind in ("type_alias_declaration", "enum_declaration") and name_node is not None:
            value = node.child_by_field_name("value") or body
            self.symbol(ctx, _text(name_node), "type", outer, node, value)
            return
        elif kind == "call_expression":
            self.es_call(node, ctx)
        elif kind == "new_expression":
            function = node.child_by_field_name("constructor")
            if function is not None and function.type == "identifier":
                self.call(ctx, node, _text(function), "")
            elif function is not None and function.type == "member_expression":
                self.member_call(ctx, node, function)
        elif kind in ("jsx_opening_element", "jsx_self_closing_element"):
            receiver, _, name = _text(name_node).rpartition(".")
            if name[:1].isupper():
                self.call(ctx, node, name, receiver)
        elif kind in ("formal_parameters", "catch_clause"):
            self.local(ctx, _identifiers(node.child_by_field_name("parameter") or node))
        elif kind == "arrow_function":
            self.local(ctx, _identifiers(node.child_by_field_name("parameter")))
        elif kind == "for_in_statement":
            self.local(ctx, _identifiers(node.child_by_field_name("left")))
        self.push(node.named_children, ctx)

    def function_body(self, function: Node, inner: _Ctx, outer: _Ctx) -> None:
        for name in ("parameters", "parameter"):
            params = function.child_by_field_name(name)
            if params is not None:
                self.local(inner, _identifiers(params))
                self.push([params], outer)
        body = function.child_by_field_name("body")
        if body is not None:
            self.push([body], inner)

    def function_value(self, value: Node | None, name: str) -> Node | None:
        """The function behind a value, looking through memo/forwardRef style wrappers."""
        for _ in range(4):
            if value is None:
                return None
            if value.type in _FUNCTION_VALUES:
                return value
            if value.type != "call_expression":
                return None
            callee = _text(value.child_by_field_name("function")).rpartition(".")[2]
            args = value.child_by_field_name("arguments")
            if args is None or not (callee in _WRAPPERS or name[:1].isupper()):
                return None
            value = next(
                (
                    a
                    for a in args.named_children
                    if a.type in _FUNCTION_VALUES or a.type == "call_expression"
                ),
                None,
            )
        return None

    def assigned(
        self,
        ctx: _Ctx,
        name: str,
        kind: str,
        outer: Node,
        inner_node: Node,
        value: Node | None,
        function: Node,
    ) -> None:
        inner = self.symbol(
            ctx, name, kind, outer, inner_node, function.child_by_field_name("body")
        )
        self.function_body(function, inner, ctx)
        if value is not None and value != function:
            # Wrapper calls belong to the enclosing scope; the function was walked above.
            self.call_name(ctx, value)

    def call_name(self, ctx: _Ctx, node: Node) -> None:
        function = node.child_by_field_name("function")
        if function is not None and function.type == "identifier":
            self.call(ctx, node, _text(function), "")
        elif function is not None and function.type == "member_expression":
            self.member_call(ctx, node, function)

    def member_call(self, ctx: _Ctx, node: Node, function: Node) -> None:
        name = _text(function.child_by_field_name("property"))
        self.call(ctx, node, name, self.receiver(function.child_by_field_name("object")))

    def declarator(self, node: Node, ctx: _Ctx) -> bool:
        target = node.child_by_field_name("name")
        value = node.child_by_field_name("value")
        if target is None:
            return False
        declaration = node.parent or node
        outer = declaration
        if outer.parent is not None and outer.parent.type == "export_statement":
            outer = outer.parent
        if value is not None and self.require(node, ctx, target, value):
            return True
        name = _text(target)
        if target.type == "identifier":
            function = self.function_value(value, name)
            if function is not None:
                kind = "method" if ctx.in_class else "function"
                self.assigned(ctx, name, kind, outer, declaration, value, function)
                return True
            if (
                value is not None
                and value.type == "object"
                and not ctx.scope
                and self.has_methods(value)
            ):
                inner = self.symbol(ctx, name, "variable", outer, declaration, value)
                self.push(value.named_children, inner)
                return True
        self.local(ctx, _identifiers(target))
        return False

    def has_methods(self, value: Node) -> bool:
        return any(
            c.type == "method_definition"
            or (c.type == "pair" and self.function_value(c.child_by_field_name("value"), ""))
            for c in value.named_children
        )

    def require(self, node: Node, ctx: _Ctx, target: Node, value: Node) -> bool:
        if (
            value.type != "call_expression"
            or _text(value.child_by_field_name("function")) != "require"
        ):
            return False
        args = value.child_by_field_name("arguments")
        module = _string_value(args.named_children[0] if args and args.named_children else None)
        if not module:
            return False
        if target.type == "identifier":
            self.bind(ctx, node, _text(target), module, "")
            self.add_import(node, module, ())
        else:
            names = _identifiers(target)
            for name in names:
                self.bind(ctx, node, name, module, name)
            self.add_import(node, module, tuple(names))
        return True

    def es_call(self, node: Node, ctx: _Ctx) -> None:
        function = node.child_by_field_name("function")
        if function is None:
            return
        args = node.child_by_field_name("arguments")
        first = args.named_children[0] if args is not None and args.named_children else None
        name = ""
        if function.type == "identifier":
            name = _text(function)
            if name == "require" and _string_value(first):
                self.add_import(node, _string_value(first), ())
                return
            self.call(ctx, node, name, "")
        elif function.type == "member_expression":
            name = _text(function.child_by_field_name("property"))
            self.member_call(ctx, node, function)
        elif function.type == "super":
            self.call(ctx, node, "constructor", "super")
        elif function.type == "import" and _string_value(first):
            self.add_import(node, _string_value(first), ())
        obj = _text(function.child_by_field_name("object"))
        if name in _REACT_ROOTS or (obj == "ReactDOM" and name == "render"):
            self.out.marks.append(("", "react"))

    def es_import(self, node: Node, ctx: _Ctx) -> None:
        module = _string_value(node.child_by_field_name("source"))
        if not module:
            return
        names: list[str] = []
        for clause in (c for c in node.named_children if c.type == "import_clause"):
            for part in clause.named_children:
                if part.type == "identifier":
                    names.append("default")
                    self.bind(ctx, node, _text(part), module, "default")
                elif part.type == "namespace_import":
                    names.append("*")
                    alias = part.named_children[-1] if part.named_children else None
                    self.bind(ctx, node, _text(alias), module, "")
                elif part.type == "named_imports":
                    for spec in part.named_children:
                        name = _text(spec.child_by_field_name("name"))
                        if not name:
                            continue
                        names.append(name)
                        alias_name = _text(spec.child_by_field_name("alias")) or name
                        self.bind(ctx, node, alias_name, module, name)
        self.add_import(node, module, tuple(names))

    def export(self, node: Node, ctx: _Ctx) -> None:
        source = _string_value(node.child_by_field_name("source"))
        clause = next((c for c in node.named_children if c.type == "export_clause"), None)
        names: list[str] = []
        for spec in clause.named_children if clause is not None else []:
            name = _text(spec.child_by_field_name("name"))
            alias = _text(spec.child_by_field_name("alias")) or name
            if source:
                names.append(name)
                self.bind(ctx, node, alias, source, name)
            elif alias == "default":
                self.out.default_export = name
        if source:
            if clause is None:
                names.append("*")
                namespace = next(
                    (c for c in node.named_children if c.type == "namespace_export"), None
                )
                if namespace is not None and namespace.named_children:
                    self.bind(ctx, node, _text(namespace.named_children[-1]), source, "")
                else:
                    self.bind(ctx, node, "*", source, "*")
            self.add_import(node, source, tuple(names))
        elif any(c.type == "default" for c in node.children):
            declared = node.child_by_field_name("declaration")
            value = node.child_by_field_name("value")
            if declared is not None:
                self.out.default_export = _text(declared.child_by_field_name("name"))
            elif value is not None and value.type == "identifier":
                self.out.default_export = _text(value)

    def heritage(self, node: Node, qualname: str) -> None:
        for child in node.named_children:
            if child.type != "class_heritage":
                continue
            clauses = [c for c in child.named_children if c.type == "extends_clause"]
            values = [c.child_by_field_name("value") for c in clauses] or [
                c for c in child.named_children if c.type in ("identifier", "member_expression")
            ]
            self.out.bases[qualname] = [_text(v) for v in values if v is not None]


def parse_file(path: str, data: bytes, language: str) -> ParsedFile:
    """Never raises: a file that cannot be parsed comes back with parsed=False."""
    try:
        walker = _Walker(path, data, language)
        tree = Parser(_GRAMMARS[language]).parse(data)
        visit = walker.python if language == "python" else walker.script
        walker.push([tree.root_node], _Ctx())
        # Explicit stack: minified or generated code nests deeper than Python recurses.
        while walker.stack:
            visit(*walker.stack.pop())
        result = walker.finish()
        result.parsed = not tree.root_node.has_error
        return result
    except Exception:  # odd code must never stop an index run
        logger.warning("could not parse %s", path, exc_info=True)
        return ParsedFile(language=language, parsed=False)
