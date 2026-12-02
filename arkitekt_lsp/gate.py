"""What an app's import would run, read before the check imports it.

Importing the app runs the top level of its file and of every project module it imports. Those
files are parsed here, never imported, and each top-level statement that does more than declare
is found. Declaring is: imports, definitions, `App(...)`, `app.<anything>(...)`, making a value
(a class, the SDK's and its services' helpers, pure builtins and methods), and calling a
function of the project whose own body only declares. Code under `if __name__ == "__main__":`
or in a function nobody calls at import is never run, so never found.
"""

import ast
import builtins
import hashlib
import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

#: Packages whose functions declare: the SDK and its services' clients (a server call fails
#: offline), and what types are written with.
DECLARING = frozenset(
    {
        "arkitekt", "arkitekt_spec", "arkitekt_runtime", "rekuest", "rekuest_next",
        "mikro", "mikro_next", "elektro", "kraph", "fluss", "kabinet", "lovekit", "kanne",
        "alpaka", "unlok", "kuvert", "dokuments", "lokate", "reaktion", "omero_ark",
        "pydantic", "typing", "typing_extensions", "annotated_types", "dataclasses", "enum",
        "abc", "functools", "math",
    }
)  # fmt: skip

#: Other functions that only make a value.
PURE_CALLS = frozenset(
    {
        "logging.getLogger", "os.getenv", "os.environ.get", "collections.namedtuple",
        "re.compile", "json.loads", "yaml.safe_load", "numpy.array", "numpy.asarray",
        "numpy.arange", "numpy.linspace", "numpy.zeros", "numpy.ones", "numpy.full",
        "numpy.eye", "numpy.deg2rad", "numpy.radians", "numpy.empty", "numpy.random.default_rng",
    }
)  # fmt: skip

PURE_BUILTINS = frozenset(
    {
        "dict", "list", "tuple", "set", "frozenset", "str", "int", "float", "bool", "bytes",
        "len", "range", "sorted", "reversed", "min", "max", "sum", "abs", "round", "zip",
        "enumerate", "map", "filter", "isinstance", "issubclass", "getattr", "hasattr",
        "setattr", "object", "property", "staticmethod", "classmethod", "type", "super",
        "repr", "format", "any", "all", "slice", "iter", "next", "callable", "id", "hash",
        "vars", "print",
    }
)  # fmt: skip

#: Methods that only read a value or make another one, or fill a container being built.
PURE_METHODS = frozenset(
    {
        "with_name", "with_suffix", "with_stem", "joinpath", "resolve", "absolute",
        "as_posix", "read_text", "exists", "is_file", "is_dir", "format", "join", "strip",
        "lstrip", "rstrip", "lower", "upper", "title", "replace", "split", "rsplit",
        "splitlines", "startswith", "endswith", "removeprefix", "removesuffix", "encode",
        "decode", "get", "keys", "values", "items", "copy", "count", "index", "append",
        "extend", "update", "add", "setdefault", "insert", "pop", "model_copy",
        "model_dump", "model_validate", "tolist", "astype", "reshape",
    }
)  # fmt: skip

#: What runs when a class of the project is called.
CONSTRUCTORS = ("__new__", "__init__", "__post_init__", "model_post_init")

CODE = "check.top_level_code"

Definition = ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef


@dataclass(frozen=True)
class Finding:
    """One top-level statement the import would run, in ``file`` (real path)."""

    file: str
    line: int
    """1-based; columns are UTF-8 byte offsets, as ``ast`` counts them."""
    column: int
    end_line: int
    end_column: int
    what: str
    statement: str
    """The whole top-level statement: what trusting it vouches for."""

    @property
    def message(self) -> str:
        return f"{self.what} runs every time the app is checked, so it is not checked."


def fingerprint(findings: list[Finding]) -> str:
    """One file's findings as one hash: trusting it holds while they read the same."""
    text = "\0".join(sorted(f.statement for f in findings))
    return hashlib.sha256(text.encode()).hexdigest()


def _never_imported(test: ast.expr) -> bool:
    """``if __name__ == "__main__"`` and ``if TYPE_CHECKING``: bodies an import never runs."""
    if isinstance(test, ast.Name | ast.Attribute):
        return (test.id if isinstance(test, ast.Name) else test.attr) == "TYPE_CHECKING"
    return (
        isinstance(test, ast.Compare)
        and isinstance(test.left, ast.Name)
        and test.left.id == "__name__"
        and len(test.comparators) == 1
        and isinstance(test.comparators[0], ast.Constant)
        and test.comparators[0].value == "__main__"
    )


def _runs_at_import(statements: list[ast.stmt]) -> Iterator[ast.stmt]:
    """The statements an import runs, through `if`/`try` (not `__main__`, not `TYPE_CHECKING`)."""
    for statement in statements:
        yield statement
        if isinstance(statement, ast.If):
            if not _never_imported(statement.test):
                yield from _runs_at_import(statement.body)
            yield from _runs_at_import(statement.orelse)
        elif isinstance(statement, ast.Try):
            for part in (statement.body, statement.orelse, statement.finalbody):
                yield from _runs_at_import(part)
            for handler in statement.handlers:
                yield from _runs_at_import(handler.body)


def _calls(nodes: list[ast.AST]) -> Iterator[ast.Call]:
    """The calls ``nodes`` make when they run: not those of a lambda's or a nested def's body."""
    pending = list(nodes)
    while pending:
        node = pending.pop()
        if isinstance(node, ast.Lambda):
            pending.extend(
                [*node.args.defaults, *(d for d in node.args.kw_defaults if d)]
            )
            continue
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            pending.extend([*node.decorator_list, *node.args.defaults])
            pending.extend(d for d in node.args.kw_defaults if d)
            continue
        if isinstance(node, ast.Call):
            yield node
        pending.extend(ast.iter_child_nodes(node))


@dataclass
class _Module:
    """One parsed project file, and what its names are bound to."""

    file: str
    name: str
    """Dotted, from the project root."""
    source: str
    tree: ast.Module
    bound: dict[str, str] = field(default_factory=dict[str, str])
    """Name → ``import:<dotted>``, ``app``, ``local`` or ``value``."""
    defs: dict[str, Definition] = field(default_factory=dict[str, Definition])


class _Gate:
    """Reads a project's modules and judges each call their import makes."""

    def __init__(self, modules: dict[str, _Module]) -> None:
        self.modules = modules
        """By dotted name relative to the project."""
        self.judged: dict[tuple[str, str], bool] = {}

    # -- names

    def resolve(self, module: _Module, func: ast.expr) -> tuple[str, str] | None:
        """The callee's binding kind and its dotted name (``pathlib.Path``); None for an expression."""
        parts: list[str] = []
        node = func
        while isinstance(node, ast.Attribute):
            parts.append(node.attr)
            node = node.value
        if not isinstance(node, ast.Name):
            return None
        rest = ".".join(reversed(parts))
        kind = module.bound.get(node.id)
        if kind is not None and kind.startswith("import:"):
            origin = kind.removeprefix("import:")
            return "import", f"{origin}.{rest}" if rest else origin
        name = f"{node.id}.{rest}" if rest else node.id
        return kind or "unbound", name

    def project_def(self, dotted: str) -> tuple[_Module, Definition] | None:
        """A function or class of the project, by its dotted name."""
        module, _, name = dotted.rpartition(".")
        found = self.modules.get(module)
        if found is not None and name in found.defs:
            return found, found.defs[name]
        return None

    # -- judging

    def declares(
        self,
        module: _Module,
        call: ast.Call,
        local: frozenset[str] = frozenset(),
        apps: frozenset[str] = frozenset(),
    ) -> bool:
        func = call.func
        method = func.attr if isinstance(func, ast.Attribute) else None
        resolved = self.resolve(module, func)
        if resolved is None:
            return method in PURE_METHODS  # `Path(...).with_name(...)`, `"x".join(...)`
        kind, name = resolved
        root = name.split(".", 1)[0]
        if root in apps and kind in ("unbound", "local", "value"):
            return True
        if kind == "app" or (method in PURE_METHODS and kind != "import"):
            return True
        if kind == "import":
            if (target := self.project_def(name)) is not None:
                return self.runs_only_declarations(*target)
            if root in self.modules or any(
                m.startswith(f"{root}.") for m in self.modules
            ):
                return False  # a project module's name we cannot find a def for
            last = name.rsplit(".", 1)[-1]
            return (
                root in DECLARING
                or name in PURE_CALLS
                or last[:1].isupper()
                or (method in PURE_METHODS)
            )
        if kind == "local" and root in module.defs and "." not in name:
            return self.runs_only_declarations(module, module.defs[root])
        if kind == "unbound" and root not in local:
            found = getattr(builtins, name, None)
            return name in PURE_BUILTINS or (
                isinstance(found, type) and issubclass(found, BaseException)
            )
        return False

    def runs_only_declarations(self, module: _Module, definition: Definition) -> bool:
        """Whether calling ``definition`` runs only declarations: its body, or a class's constructors."""
        key = (module.file, definition.name)
        if key in self.judged:
            return self.judged[key]
        self.judged[key] = True  # a recursive call is judged by the rest of the body
        if isinstance(definition, ast.ClassDef):
            bodies = [
                d
                for d in definition.body
                if isinstance(d, ast.FunctionDef | ast.AsyncFunctionDef)
                and d.name in CONSTRUCTORS
            ]
        else:
            bodies = [definition]
        ok = all(self.body_declares(module, d) for d in bodies)
        self.judged[key] = ok
        return ok

    def body_declares(
        self, module: _Module, function: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> bool:
        if isinstance(function, ast.AsyncFunctionDef):
            return False  # an import cannot await it: whoever calls it runs something
        args = function.args
        stored = {
            n.id
            for n in ast.walk(function)
            if isinstance(n, ast.Name) and isinstance(n.ctx, ast.Store)
        }
        params = [*args.args, *args.kwonlyargs, *args.posonlyargs]
        local = frozenset(stored | {a.arg for a in params})
        # The app it is handed (`app`, or annotated `App`), or makes.
        apps = frozenset(
            {a.arg for a in params if a.arg == "app" or _names_app(a.annotation)}
            | {
                t.id
                for n in ast.walk(function)
                if isinstance(n, ast.Assign) and _makes_app(module, n.value)
                for t in n.targets
                if isinstance(t, ast.Name)
            }
        )
        return all(
            self.declares(module, call, local, apps)
            for call in _calls(list(function.body))
        )

    # -- the top level

    def top_level(self, module: _Module) -> list[Finding]:
        found: list[Finding] = []
        for statement in module.tree.body:
            found.extend(self.statement(module, statement, statement))
        return found

    def finding(
        self, module: _Module, node: ast.AST, top: ast.stmt, what: str
    ) -> Finding:
        line = getattr(node, "lineno", top.lineno)
        return Finding(
            file=module.file,
            line=line,
            column=getattr(node, "col_offset", 0),
            end_line=getattr(node, "end_lineno", None) or line,
            end_column=getattr(node, "end_col_offset", None) or 0,
            what=what,
            statement=ast.get_source_segment(module.source, top) or ast.dump(top),
        )

    def calls_of(
        self, module: _Module, nodes: list[ast.AST], top: ast.stmt
    ) -> list[Finding]:
        found = []
        for call in _calls(nodes):
            if not self.declares(module, call):
                resolved = self.resolve(module, call.func)
                shown = f"`{resolved[1]}(...)`" if resolved else "This call"
                found.append(self.finding(module, call, top, shown))
        return found

    def statement(
        self, module: _Module, node: ast.stmt, top: ast.stmt
    ) -> list[Finding]:
        if isinstance(
            node,
            ast.Import
            | ast.ImportFrom
            | ast.Pass
            | ast.Global
            | ast.Delete
            | ast.Raise,
        ):
            return []
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            return self.calls_of(module, [node], top)  # decorators and defaults
        if isinstance(node, ast.ClassDef):
            heads: list[ast.AST] = [
                *node.decorator_list,
                *node.bases,
                *(k.value for k in node.keywords),
            ]
            found = self.calls_of(module, heads, top)
            for inner in node.body:
                found.extend(self.statement(module, inner, top))
            return found
        if isinstance(
            node, ast.Assign | ast.AnnAssign | ast.AugAssign | ast.Assert | ast.Expr
        ):
            return self.calls_of(module, [node], top)
        if isinstance(node, ast.If):
            found = (
                []
                if _never_imported(node.test)
                else self.calls_of(module, [node.test], top)
            )
            for inner in (
                [] if _never_imported(node.test) else node.body
            ) + node.orelse:
                found.extend(self.statement(module, inner, top))
            return found
        if isinstance(node, ast.Try):
            found = []
            for inner in [
                *node.body,
                *node.orelse,
                *node.finalbody,
                *(s for h in node.handlers for s in h.body),
            ]:
                found.extend(self.statement(module, inner, top))
            return found
        if isinstance(node, ast.For):
            # A loop that only builds values is a declaration too; one that calls anything else is not.
            return self.calls_of(module, [node], top)
        kind = type(node).__name__.lower().removeprefix("async")
        return [self.finding(module, node, top, f"A top-level `{kind}`")]


def _bind(module: _Module) -> None:
    """What each top-level name is, in the order the import binds it."""
    for statement in _runs_at_import(module.tree.body):
        if isinstance(statement, ast.Import):
            for alias in statement.names:
                name = alias.asname or alias.name.split(".", 1)[0]
                module.bound[name] = f"import:{alias.name if alias.asname else name}"
        elif isinstance(statement, ast.ImportFrom):
            base = _absolute(module, statement.module or "", statement.level)
            for alias in statement.names:
                if alias.name != "*":
                    module.bound[alias.asname or alias.name] = (
                        f"import:{base}.{alias.name}"
                        if base
                        else f"import:{alias.name}"
                    )
        elif isinstance(
            statement, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef
        ):
            module.bound[statement.name] = "local"
            module.defs[statement.name] = statement
        elif isinstance(statement, ast.Assign | ast.AnnAssign | ast.AugAssign):
            targets = (
                statement.targets
                if isinstance(statement, ast.Assign)
                else [statement.target]
            )
            kind = "app" if _makes_app(module, statement.value) else "value"
            for target in targets:
                for node in ast.walk(target):
                    if isinstance(node, ast.Name):
                        module.bound[node.id] = kind


def _names_app(annotation: ast.expr | None) -> bool:
    """An annotation that says ``App`` (``App``, ``arkitekt.App``, ``App[Any]``, ``"App"``)."""
    if isinstance(annotation, ast.Subscript):
        annotation = annotation.value
    if isinstance(annotation, ast.Constant) and isinstance(annotation.value, str):
        return annotation.value.split("[", 1)[0].rsplit(".", 1)[-1] == "App"
    if isinstance(annotation, ast.Attribute):
        return annotation.attr == "App"
    return isinstance(annotation, ast.Name) and annotation.id == "App"


def _makes_app(module: _Module, value: ast.expr | None) -> bool:
    if not isinstance(value, ast.Call):
        return False
    node = value.func
    name = (
        node.attr
        if isinstance(node, ast.Attribute)
        else node.id
        if isinstance(node, ast.Name)
        else ""
    )
    root = node
    while isinstance(root, ast.Attribute):
        root = root.value
    origin = module.bound.get(root.id, "") if isinstance(root, ast.Name) else ""
    return (
        name == "App" and origin.removeprefix("import:").split(".", 1)[0] in DECLARING
    )


def _absolute(module: _Module, name: str, level: int) -> str:
    """``from ..x import y``'s module as a dotted name from the project root."""
    if not level:
        return name
    package = module.name.split(".")
    package = (
        package[: len(package) - level]
        if not module.file.endswith("__init__.py")
        else package[: len(package) - level + 1]
    )
    return ".".join([*package, *([name] if name else [])])


def app_file(root: str, target: str | None) -> Path | None:
    """The file ``arkitekt check`` imports for ``target`` (None: ``ARKITEKT_APP``, else ``app.py``)."""
    target = target or os.environ.get("ARKITEKT_APP") or "app.py"
    path = target.split(":", 1)[0]
    base = Path(root)
    if path.endswith(".py"):
        file = base / path
    else:
        file = base.joinpath(*path.split(".")).with_suffix(".py")
        if not file.is_file():
            file = base.joinpath(*path.split("."), "__init__.py")
    return file if file.is_file() else None


def _dotted(project: Path, file: Path) -> str:
    parts = list(file.relative_to(project).with_suffix("").parts)
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _files_of(project: Path, dotted: str) -> Iterator[Path]:
    """The project files importing ``dotted`` runs: each package's ``__init__.py`` on the way, and the module."""
    here = project
    for part in [p for p in dotted.split(".") if p]:
        here = here / part
        if (here / "__init__.py").is_file():
            yield here / "__init__.py"
        elif here.with_suffix(".py").is_file():
            yield here.with_suffix(".py")
            return
        else:
            return


def gate(
    root: str, target: str | None, sources: dict[str, str] | None = None
) -> list[Finding]:
    """What importing the app would run: its file and every project module its top levels import.

    ``sources`` holds the text of the files the editor has open (by real path), newer than the disk.
    A file that does not parse is left to the check, which says why it does not import.
    """
    sources = sources or {}
    first = app_file(root, target)
    if first is None:
        return []
    project = Path(root).resolve()
    modules: dict[str, _Module] = {}
    order: list[_Module] = []
    pending = [first.resolve()]
    seen: set[Path] = set()
    while pending:
        file = pending.pop()
        if file in seen or not file.is_relative_to(project):
            continue
        seen.add(file)
        try:
            source = sources.get(str(file)) or file.read_text(encoding="utf-8")
            tree = ast.parse(source)
        except (OSError, SyntaxError, ValueError):
            continue
        module = _Module(str(file), _dotted(project, file), source, tree)
        _bind(module)
        modules[module.name] = module
        order.append(module)
        for statement in _runs_at_import(tree.body):
            if isinstance(statement, ast.Import):
                names = [alias.name for alias in statement.names]
            elif isinstance(statement, ast.ImportFrom):
                base = _absolute(module, statement.module or "", statement.level)
                names = [
                    base,
                    *(f"{base}.{a.name}" if base else a.name for a in statement.names),
                ]
            else:
                continue
            for name in names:
                pending.extend(f.resolve() for f in _files_of(project, name))
    judge = _Gate(modules)
    return [finding for module in order for finding in judge.top_level(module)]


__all__ = ["CODE", "Finding", "app_file", "fingerprint", "gate"]
