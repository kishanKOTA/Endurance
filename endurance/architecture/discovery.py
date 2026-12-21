"""Atlas: static, read-only architecture discovery.

Nothing from the repository is imported or executed. Python is parsed with
``ast``, manifests with ``tomllib``/``json``/line parsers, Dockerfiles and
Terraform with small text parsers. Anything Atlas cannot interpret becomes an
entry in ``unknowns`` rather than a guess or a crash.

Provenance rules:

* OBSERVED: seen directly (a declared dependency, an import, a function
  definition, a route decorator, an unambiguous provider call such as
  ``client.chat.completions.create`` in a module that imports exactly one
  matching provider).
* INFERRED: deduced (calls between local functions resolved by name, calls
  attributed to a service by a generic method name like ``execute`` or
  ``search``, ambiguous providers, the "unknown provider" node).
"""

from __future__ import annotations

import ast
import json
import re
import sys
import tomllib
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

from endurance.architecture import catalog
from endurance.architecture.catalog import KnownPackage
from endurance.architecture.graph import ArchitectureGraph
from endurance.architecture.repo import RepoFile, RepoInventory, SkippedPath, git_revision, read_bytes, walk_repo
from endurance.core.contracts import (
    ArchitectureEdge,
    ArchitectureNode,
    EdgeKind,
    Location,
    NodeKind,
    Provenance,
)

__all__ = ["PROJECT_NODE_ID", "UNKNOWN_LLM_NODE_ID", "DiscoveryResult", "Unknown", "discover"]

PROJECT_NODE_ID = "project"
UNKNOWN_LLM_NODE_ID = "llm:unknown"

OBS = Provenance.OBSERVED
INF = Provenance.INFERRED

# Call shapes that are distinctive enough to flag an LLM call even when no
# provider package is imported in the module.
STRONG_LLM_SHAPES: tuple[str, ...] = (
    "chat.completions.create",
    "completions.create",
    "responses.create",
    "messages.create",
    "generate_content",
)

# Every LLM call shape, longest first so `chat.completions.create` wins over `completions.create`.
_ALL_LLM_SHAPES: tuple[str, ...] = tuple(sorted(
    {s for p in catalog.KNOWN_PACKAGES if p.category == catalog.LLM_PROVIDER for s in p.shapes}
    | set(STRONG_LLM_SHAPES),
    key=lambda s: (-len(s), s),
))

# Languages that contain program logic Atlas does not parse yet.
SOURCE_LANGUAGES = frozenset(
    {
        "typescript", "javascript", "go", "rust", "java", "kotlin", "scala", "ruby", "php",
        "csharp", "c", "cpp", "swift", "objective-c", "dart", "solidity", "vyper", "vue", "svelte",
    }
)

ROUTE_ATTRS = frozenset({"get", "post", "put", "patch", "delete", "head", "options", "route", "api_route", "websocket"})
ROUTER_FACTORIES = frozenset({"APIRouter", "FastAPI", "Flask", "Blueprint"})

# Applied to dependency and decorator names (get_current_user, login_required, verify_api_key...).
AUTH_HINT = re.compile(
    r"auth|login|logged_in|current_user|get_user|require_user|verify|jwt|oauth|token|api_?key|"
    r"permission|credential|bearer|principal|signed_in|requires_role|has_role|admin_required",
    re.IGNORECASE,
)
# Applied to parameter type annotations: only FastAPI/Starlette security types count,
# so ordinary types such as `Session` or `TokenRequest` do not.
AUTH_ANNOTATION = re.compile(
    r"HTTPAuthorizationCredentials|HTTPBasicCredentials|HTTPBearer|HTTPBasic|OAuth2|APIKey(Header|Query|Cookie)"
)
RATE_LIMIT_HINT = re.compile(r"limit|throttl", re.IGNORECASE)

_STDLIB = frozenset(sys.stdlib_module_names)


class Unknown(BaseModel):
    """Something Atlas could not establish. Reported, never guessed."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Literal[
        "unparsed_language",
        "syntax_error",
        "unreadable_file",
        "manifest_error",
        "unidentified_provider",
        "unsupported_framework",
        "unexpanded_module",
        "revision",
    ]
    path: str | None = None
    line: int | None = None
    subject: str | None = None
    detail: str


@dataclass
class DiscoveryResult:
    root: Path
    revision: str | None
    languages: dict[str, int]
    parsed_languages: list[str]
    files_scanned: int
    skipped: list[SkippedPath]
    graph: ArchitectureGraph
    unknowns: list[Unknown] = field(default_factory=list)

    def unknowns_of(self, kind: str) -> list[Unknown]:
        return [u for u in self.unknowns if u.kind == kind]

    def to_dict(self) -> dict[str, Any]:
        return {
            "revision": self.revision,
            "languages": self.languages,
            "parsed_languages": self.parsed_languages,
            "files_scanned": self.files_scanned,
            "skipped": [{"path": s.path, "reason": s.reason} for s in self.skipped],
            "summary": self.graph.summary(),
            "graph": self.graph.to_dict(),
            "unknowns": [u.model_dump(mode="json") for u in self.unknowns],
        }


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #


def _chain(expr: ast.expr) -> list[str]:
    """``a.b.c`` -> ["a", "b", "c"]; ``OpenAI().chat`` -> ["OpenAI()", "chat"]; other bases -> "<expr>"."""
    attrs: list[str] = []
    while isinstance(expr, ast.Attribute):
        attrs.append(expr.attr)
        expr = expr.value
    if isinstance(expr, ast.Name):
        base = [expr.id]
    elif isinstance(expr, ast.Call):
        inner = _chain(expr.func)
        base = [*inner[:-1], inner[-1] + "()"]
    else:
        base = ["<expr>"]
    return [*base, *reversed(attrs)]


def _dotted(expr: ast.expr) -> str:
    return ".".join(_chain(expr) or ["<expr>"])


def _shape_matches(dotted: str, shape: str) -> bool:
    return "." in dotted and dotted.endswith("." + shape)


def _is_strong(shape: str) -> bool:
    """Multi-segment or compound names (chat.completions.create, find_one) are distinctive."""
    return "." in shape or "_" in shape


def _const_str(node: ast.expr | None) -> str | None:
    return node.value if isinstance(node, ast.Constant) and isinstance(node.value, str) else None


def _kw(call: ast.Call, name: str) -> ast.expr | None:
    return next((k.value for k in call.keywords if k.arg == name), None)


def _join_route(prefix: str, path: str) -> str:
    joined = "/".join(p.strip("/") for p in (prefix, path) if p.strip("/"))
    return "/" + joined


def _str_list(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _pkg_node_id(ecosystem: str, name: str) -> str:
    return f"pkg:{ecosystem}:{name}"


def _python_pkg_id(pkg: KnownPackage | None, top_import: str) -> str:
    if pkg is not None:
        return _pkg_node_id("python", catalog.normalize_dist(pkg.dists[0] if pkg.dists else pkg.key))
    return _pkg_node_id("python", catalog.normalize_dist(top_import))


class _Edges:
    """Accumulates edges so repeated call sites become one edge with all their locations."""

    def __init__(self) -> None:
        self._edges: dict[tuple[str, str, EdgeKind], dict[str, Any]] = {}

    def add(self, src: str, dst: str, kind: EdgeKind, prov: Provenance, site: str | None = None, **attrs: Any) -> None:
        rec = self._edges.setdefault((src, dst, kind), {"prov": prov, "sites": [], "attrs": {}})
        if prov is OBS:
            rec["prov"] = OBS
        if site and site not in rec["sites"]:
            rec["sites"].append(site)
        rec["attrs"].update(attrs)

    def flush(self, graph: ArchitectureGraph) -> None:
        for (src, dst, kind), rec in self._edges.items():
            attrs = dict(rec["attrs"])
            if rec["sites"]:
                attrs["call_sites"] = sorted(rec["sites"])[:50]
            graph.add_edge(ArchitectureEdge(source=src, target=dst, kind=kind, provenance=rec["prov"], attributes=attrs))


# --------------------------------------------------------------------------- #
# Manifests
# --------------------------------------------------------------------------- #

_REQ_NAME = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)\s*(\[[^\]]*\])?\s*(.*)$")


def _parse_requirement(line: str) -> tuple[str, str] | None:
    m = _REQ_NAME.match(line)
    if not m:
        return None
    spec = m.group(3).split(";")[0].strip()
    return m.group(1), spec


@dataclass
class _Declared:
    ecosystem: str
    name: str
    specs: dict[str, str] = field(default_factory=dict)  # manifest path -> version spec
    dev: bool = True


class _Manifests:
    def __init__(self, unknowns: list[Unknown]) -> None:
        self.unknowns = unknowns
        self.declared: dict[tuple[str, str], _Declared] = {}
        self.containers: list[ArchitectureNode] = []
        self.cloud: list[ArchitectureNode] = []

    def _declare(self, ecosystem: str, name: str, spec: str, manifest: str, dev: bool = False) -> None:
        key_name = catalog.normalize_dist(name) if ecosystem == "python" else name
        d = self.declared.setdefault((ecosystem, key_name), _Declared(ecosystem, key_name))
        d.specs[manifest] = spec
        d.dev = d.dev and dev

    def _error(self, path: str, detail: str) -> None:
        self.unknowns.append(Unknown(kind="manifest_error", path=path, detail=detail))

    # ---- python
    def pyproject(self, path: str, text: str) -> None:
        try:
            data = tomllib.loads(text)
        except tomllib.TOMLDecodeError as exc:
            self._error(path, f"invalid TOML: {exc}")
            return
        def table(value: Any) -> dict[str, Any]:
            return value if isinstance(value, dict) else {}

        project = table(data.get("project"))
        for req in _str_list(project.get("dependencies")):
            self._req(path, req)
        for group in table(project.get("optional-dependencies")).values():
            for req in _str_list(group):
                self._req(path, req, dev=True)
        for group in table(data.get("dependency-groups")).values():
            for req in _str_list(group):
                self._req(path, req, dev=True)
        poetry = table(table(data.get("tool")).get("poetry"))
        for name, spec in table(poetry.get("dependencies")).items():
            if name.lower() != "python":
                self._declare("python", name, spec if isinstance(spec, str) else "", path)
        for group in table(poetry.get("group")).values():
            for name, spec in table(table(group).get("dependencies")).items():
                self._declare("python", name, spec if isinstance(spec, str) else "", path, dev=True)

    def _req(self, path: str, req: Any, dev: bool = False) -> None:
        if isinstance(req, str) and (parsed := _parse_requirement(req)):
            self._declare("python", parsed[0], parsed[1], path, dev=dev)

    def requirements(self, path: str, text: str) -> None:
        dev = "dev" in Path(path).name.lower() or "test" in Path(path).name.lower()
        for raw in text.splitlines():
            line = raw.split(" #")[0].strip()
            if not line or line.startswith(("#", "-")) or "://" in line.split("@")[0]:
                continue
            if parsed := _parse_requirement(line):
                self._declare("python", parsed[0], parsed[1], path, dev=dev)

    # ---- npm
    def package_json(self, path: str, text: str) -> None:
        try:
            data = json.loads(text)
        except json.JSONDecodeError as exc:
            self._error(path, f"invalid JSON: {exc}")
            return
        if not isinstance(data, dict):
            self._error(path, "package.json is not an object")
            return
        for section, dev in (("dependencies", False), ("optionalDependencies", False),
                             ("peerDependencies", False), ("devDependencies", True)):
            deps = data.get(section)
            if isinstance(deps, dict):
                for name, spec in deps.items():
                    self._declare("npm", str(name), str(spec), path, dev=dev)

    # ---- containers
    def dockerfile(self, path: str, text: str) -> None:
        logical = re.sub(r"\\\r?\n", " ", text)
        stages: list[str] = []
        bases: list[str] = []
        ports: list[str] = []
        user: str | None = None
        for raw in logical.splitlines():
            line = raw.strip()
            if not line or line.startswith("#"):
                continue
            instr, _, rest = line.partition(" ")
            instr = instr.upper()
            args = rest.split()
            if instr == "FROM":
                words = [a for a in args if not a.startswith("--")]
                if words:
                    image = words[0]
                    if image.lower() not in {s.lower() for s in stages}:
                        bases.append(image)
                    if len(words) >= 3 and words[1].lower() == "as":
                        stages.append(words[2])
                user = None  # USER resets per stage
            elif instr == "EXPOSE":
                ports.extend(args)
            elif instr == "USER" and args:
                user = args[0]
        runs_as_root = user is None or user.split(":")[0] in {"root", "0"}
        self.containers.append(
            ArchitectureNode(
                id=f"container:{path}",
                kind=NodeKind.CONTAINER,
                name=path,
                provenance=OBS,
                location=Location(path=path),
                attributes={
                    "base_images": bases,
                    "stages": stages,
                    "exposed_ports": ports,
                    "user": user,
                    "runs_as_root": runs_as_root,
                },
            )
        )

    # ---- terraform
    _TF_BLOCK = re.compile(r'^\s*(resource|data|module)\s+"([^"]+)"(?:\s+"([^"]+)")?\s*\{', re.MULTILINE)
    _TF_KINDS: tuple[tuple[str, NodeKind], ...] = (
        ("aws_db_", NodeKind.DATABASE), ("aws_rds_", NodeKind.DATABASE), ("aws_dynamodb", NodeKind.DATABASE),
        ("aws_elasticache", NodeKind.DATABASE), ("google_sql_", NodeKind.DATABASE),
        ("azurerm_postgresql", NodeKind.DATABASE), ("azurerm_mysql", NodeKind.DATABASE),
        ("azurerm_cosmosdb", NodeKind.DATABASE),
        ("aws_s3_bucket", NodeKind.STORAGE), ("google_storage_bucket", NodeKind.STORAGE),
        ("azurerm_storage_account", NodeKind.STORAGE),
        ("aws_sqs_", NodeKind.QUEUE), ("aws_sns_", NodeKind.QUEUE), ("aws_msk", NodeKind.QUEUE),
        ("google_pubsub", NodeKind.QUEUE),
        ("aws_instance", NodeKind.VIRTUAL_MACHINE), ("google_compute_instance", NodeKind.VIRTUAL_MACHINE),
        ("azurerm_linux_virtual_machine", NodeKind.VIRTUAL_MACHINE),
        ("azurerm_windows_virtual_machine", NodeKind.VIRTUAL_MACHINE),
        ("aws_ecs_", NodeKind.CONTAINER), ("aws_eks_", NodeKind.CONTAINER), ("google_container_", NodeKind.CONTAINER),
        ("google_cloud_run", NodeKind.CONTAINER), ("azurerm_kubernetes", NodeKind.CONTAINER),
        ("azurerm_container", NodeKind.CONTAINER), ("kubernetes_", NodeKind.CONTAINER),
    )

    def terraform(self, path: str, text: str) -> None:
        cleaned = re.sub(r"/\*.*?\*/", "", text, flags=re.DOTALL)
        cleaned = re.sub(r"(?m)^\s*(#|//).*$", "", cleaned)
        for m in self._TF_BLOCK.finditer(cleaned):
            block, type_, name = m.group(1), m.group(2), m.group(3)
            line = cleaned.count("\n", 0, m.start()) + 1
            if block == "module":
                self.unknowns.append(Unknown(
                    kind="unexpanded_module", path=path, line=line, subject=type_,
                    detail=f"Terraform module {type_!r} is referenced but its resources are not expanded",
                ))
                continue
            if block == "data" or not name:
                continue
            kind = next((k for prefix, k in self._TF_KINDS if type_.startswith(prefix)), NodeKind.CLOUD_SERVICE)
            self.cloud.append(ArchitectureNode(
                id=f"cloud:{type_}.{name}",
                kind=kind,
                name=f"{type_}.{name}",
                provenance=OBS,
                location=Location(path=path, line=line),
                attributes={
                    "provider": type_.split("_", 1)[0],
                    "resource_type": type_,
                    "iam": "_iam" in type_,
                },
            ))


# --------------------------------------------------------------------------- #
# Python
# --------------------------------------------------------------------------- #


@dataclass
class _Module:
    file: RepoFile
    name: str
    tree: ast.Module | None = None
    providers: set[str] = field(default_factory=set)  # KnownPackage keys imported here
    imported_tops: set[str] = field(default_factory=set)  # top-level names of all imports
    module_aliases: dict[str, str] = field(default_factory=dict)  # alias -> local module name
    symbol_aliases: dict[str, tuple[str, str]] = field(default_factory=dict)  # alias -> (local module, symbol)
    external_aliases: set[str] = field(default_factory=set)
    functions: dict[str, tuple[str, ast.AST, str | None]] = field(default_factory=dict)  # qualname -> (id, def, class)

    @property
    def node_id(self) -> str:
        return f"mod:{self.name}"


def _module_name(path: str) -> str:
    parts = list(Path(path).with_suffix("").parts)
    if parts and parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) or Path(path).stem


class _PythonAnalyzer:
    def __init__(self, files: list[RepoFile], graph: ArchitectureGraph, unknowns: list[Unknown]) -> None:
        self.graph = graph
        self.unknowns = unknowns
        self.edges = _Edges()
        self.modules: dict[str, _Module] = {}
        for f in files:
            if f.path.endswith(".py"):
                m = _Module(file=f, name=_module_name(f.path))
                self.modules[m.name] = m
        self.local_tops = {name.split(".")[0] for name in self.modules}
        self.used_packages: dict[str, tuple[KnownPackage | None, str]] = {}  # pkg id -> (known, top import)
        self.fn_by_name: dict[str, list[str]] = defaultdict(list)
        self.fn_ids: set[str] = set()

    # ---- module resolution
    def resolve(self, dotted: str) -> _Module | None:
        if dotted in self.modules:
            return self.modules[dotted]
        matches = [m for name, m in self.modules.items() if name.endswith("." + dotted)]
        return matches[0] if len(matches) == 1 else None

    def _absolute(self, mod: _Module, node: ast.ImportFrom) -> str:
        if not node.level:
            return node.module or ""
        pkg = mod.name.split(".")
        if not mod.file.path.endswith("__init__.py"):
            pkg = pkg[:-1]
        base = pkg[: len(pkg) - (node.level - 1)] if node.level > 1 else pkg
        return ".".join([*base, *([node.module] if node.module else [])])

    # ---- pass 1: parse, imports, definitions
    def parse_all(self) -> None:
        for mod in self.modules.values():
            try:
                source = read_bytes(mod.file)
            except OSError as exc:
                self.unknowns.append(Unknown(kind="unreadable_file", path=mod.file.path, detail=str(exc)))
                continue
            try:
                mod.tree = ast.parse(source, filename=mod.file.path)
            except SyntaxError as exc:
                self.unknowns.append(Unknown(
                    kind="syntax_error", path=mod.file.path, line=exc.lineno,
                    detail=f"could not parse: {exc.msg}; contents of this file are unknown",
                ))
            except (ValueError, RecursionError, MemoryError) as exc:
                self.unknowns.append(Unknown(
                    kind="syntax_error", path=mod.file.path,
                    detail=f"could not parse: {type(exc).__name__}; contents of this file are unknown",
                ))
            self.graph.add_node(ArchitectureNode(
                id=mod.node_id, kind=NodeKind.MODULE, name=mod.name, provenance=OBS,
                location=Location(path=mod.file.path),
                attributes={"parsed": mod.tree is not None},
            ))
            self.edges.add(PROJECT_NODE_ID, mod.node_id, EdgeKind.CONTAINS, OBS)
        for mod in self.modules.values():
            if mod.tree is not None:
                self._imports(mod)
                self._definitions(mod)

    def _note_import(self, mod: _Module, dotted: str, line: int) -> None:
        if not dotted:
            return
        top = dotted.split(".")[0]
        mod.imported_tops.add(top)
        known = catalog.by_import(dotted)
        if known:
            mod.providers.add(known.key)
        if self.resolve(dotted) is not None or top in self.local_tops:
            return
        if top in _STDLIB and known is None:
            return
        pkg_id = _python_pkg_id(known, top)
        self.used_packages.setdefault(pkg_id, (known, top))
        self.edges.add(mod.node_id, pkg_id, EdgeKind.IMPORTS, OBS, f"{mod.file.path}:{line}")

    def _imports(self, mod: _Module) -> None:
        assert mod.tree is not None
        for node in ast.walk(mod.tree):
            if isinstance(node, ast.Import):
                for a in node.names:
                    self._note_import(mod, a.name, node.lineno)
                    local = self.resolve(a.name)
                    bound = a.asname or a.name.split(".")[0]
                    if local is not None:
                        # `import a.b as c` binds c to a.b; `import a.b` binds the top-level name a.
                        mod.module_aliases[bound] = local.name if a.asname else bound
                        self.edges.add(mod.node_id, local.node_id, EdgeKind.IMPORTS, OBS, f"{mod.file.path}:{node.lineno}")
                    else:
                        mod.external_aliases.add(bound)
            elif isinstance(node, ast.ImportFrom):
                base = self._absolute(mod, node)
                local_base = self.resolve(base) if base else None
                for a in node.names:
                    bound = a.asname or a.name
                    full = f"{base}.{a.name}" if base else a.name
                    sub = self.resolve(full) if a.name != "*" else None
                    if sub is not None:
                        mod.module_aliases[bound] = sub.name
                        self.edges.add(mod.node_id, sub.node_id, EdgeKind.IMPORTS, OBS, f"{mod.file.path}:{node.lineno}")
                    elif local_base is not None:
                        mod.symbol_aliases[bound] = (local_base.name, a.name)
                        self.edges.add(mod.node_id, local_base.node_id, EdgeKind.IMPORTS, OBS, f"{mod.file.path}:{node.lineno}")
                    else:
                        mod.external_aliases.add(bound)
                        if not node.level:  # an unresolved relative import is local, not a package
                            self._note_import(mod, full if catalog.by_import(full) else base, node.lineno)

    def _definitions(self, mod: _Module) -> None:
        assert mod.tree is not None

        def add(qual: str, node: ast.FunctionDef | ast.AsyncFunctionDef, cls: str | None) -> None:
            fid = f"fn:{mod.name}.{qual}"
            mod.functions[qual] = (fid, node, cls)
            self.fn_ids.add(fid)
            if cls is None:
                self.fn_by_name[node.name].append(fid)
            self.graph.add_node(ArchitectureNode(
                id=fid, kind=NodeKind.FUNCTION, name=qual, provenance=OBS,
                location=Location(path=mod.file.path, line=node.lineno, end_line=getattr(node, "end_lineno", None)),
                attributes={"module": mod.name, "async": isinstance(node, ast.AsyncFunctionDef)},
            ))
            self.edges.add(mod.node_id, fid, EdgeKind.CONTAINS, OBS)

        for stmt in mod.tree.body:
            if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
                add(stmt.name, stmt, None)
            elif isinstance(stmt, ast.ClassDef):
                for item in stmt.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        add(f"{stmt.name}.{item.name}", item, stmt.name)

    # ---- pass 2: calls and endpoints
    def analyze_all(self) -> None:
        for mod in self.modules.values():
            if mod.tree is None:
                continue
            if "django" in mod.providers:
                self.unknowns.append(Unknown(
                    kind="unsupported_framework", path=mod.file.path, subject="django",
                    detail="Django URL configuration is not parsed; its endpoints are unknown",
                ))
            routers = self._routers(mod)
            for qual, (fid, fn, cls) in mod.functions.items():
                self._endpoints(mod, fid, fn, routers)
                for stmt in fn.body:  # type: ignore[attr-defined]
                    for node in ast.walk(stmt):
                        if isinstance(node, ast.Call):
                            self._call(mod, fid, cls, node)
            for stmt in mod.tree.body:
                if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    continue
                for node in ast.walk(stmt):
                    if isinstance(node, ast.Call):
                        self._call(mod, mod.node_id, None, node)

    def _routers(self, mod: _Module) -> dict[str, dict[str, Any]]:
        """Module-level ``x = APIRouter(prefix=..., dependencies=[...])`` / Blueprint(url_prefix=...)."""
        assert mod.tree is not None
        routers: dict[str, dict[str, Any]] = {}
        for stmt in mod.tree.body:
            if not (isinstance(stmt, ast.Assign) and isinstance(stmt.value, ast.Call)):
                continue
            factory = (_chain(stmt.value.func) or [""])[-1]
            if factory not in ROUTER_FACTORIES:
                continue
            prefix = _const_str(_kw(stmt.value, "prefix")) or _const_str(_kw(stmt.value, "url_prefix")) or ""
            deps = self._dependency_names(_kw(stmt.value, "dependencies"))
            for target in stmt.targets:
                if isinstance(target, ast.Name):
                    routers[target.id] = {"prefix": prefix, "deps": deps}
        return routers

    @staticmethod
    def _dependency_names(expr: ast.AST | None) -> list[str]:
        """Names of things passed to Depends()/Security() anywhere inside ``expr``."""
        names: list[str] = []
        if expr is None:
            return names
        for node in ast.walk(expr):
            if not isinstance(node, ast.Call):
                continue
            callee = (_chain(node.func) or [""])[-1]
            if callee not in {"Depends", "Security"}:
                continue
            target = node.args[0] if node.args else _kw(node, "dependency")
            if target is None:
                names.append(callee)
                continue
            if isinstance(target, ast.Call):
                target = target.func
            names.append(f"Security:{_dotted(target)}" if callee == "Security" else _dotted(target))
        return names

    def _endpoints(self, mod: _Module, fid: str, fn: Any, routers: dict[str, dict[str, Any]]) -> None:
        web = mod.providers & {"fastapi", "starlette", "flask", "litestar"}
        if not web:
            return
        route_decorators: list[tuple[ast.Call, str]] = []
        other_decorators: list[str] = []
        for dec in fn.decorator_list:
            if isinstance(dec, ast.Call) and isinstance(dec.func, ast.Attribute) and dec.func.attr in ROUTE_ATTRS:
                path = _const_str(dec.args[0]) if dec.args else None
                path = path if path is not None else _const_str(_kw(dec, "path") or _kw(dec, "rule"))
                if path is not None and (path == "" or path.startswith("/")):
                    route_decorators.append((dec, path))
                    continue
            other_decorators.append(_dotted(dec.func if isinstance(dec, ast.Call) else dec))
        if not route_decorators:
            return

        param_deps = self._dependency_names(fn.args)
        annotations = [
            _dotted(a.annotation) for a in [*fn.args.args, *fn.args.kwonlyargs]
            if a.annotation is not None and isinstance(a.annotation, (ast.Name, ast.Attribute))
        ]
        for dec, path in route_decorators:
            recv = (_chain(dec.func.value) or [""])[0]  # type: ignore[attr-defined]
            router = routers.get(recv, {"prefix": "", "deps": []})
            attr = dec.func.attr  # type: ignore[attr-defined]
            framework = "flask" if attr == "route" or not (web & {"fastapi", "starlette", "litestar"}) else "fastapi"
            if attr in {"route", "api_route"}:
                methods_expr = _kw(dec, "methods")
                methods = [
                    s.upper() for s in (
                        _const_str(e) for e in getattr(methods_expr, "elts", [])
                    ) if s
                ] or ["GET"]
            elif attr == "websocket":
                methods = ["WEBSOCKET"]
            else:
                methods = [attr.upper()]

            named = [
                *[f"router:{d}" for d in router["deps"]],
                *[f"route:{d}" for d in self._dependency_names(_kw(dec, "dependencies"))],
                *[f"param:{d}" for d in param_deps],
                *[f"decorator:{d}" for d in other_decorators],
            ]
            rate = [e for e in named if RATE_LIMIT_HINT.search(e.split(":", 1)[1])]
            auth = [
                e for e in named
                if e not in rate and (e.split(":", 1)[1].startswith("Security:") or AUTH_HINT.search(e.split(":", 1)[1]))
            ]
            auth += [f"annotation:{a}" for a in annotations if AUTH_ANNOTATION.search(a)]
            full_path = _join_route(router["prefix"], path)
            for method in methods:
                eid = f"ep:{mod.name}:{method}:{full_path}"
                self.graph.add_node(ArchitectureNode(
                    id=eid, kind=NodeKind.API_ENDPOINT, name=f"{method} {full_path}", provenance=OBS,
                    location=Location(path=mod.file.path, line=dec.lineno),
                    attributes={
                        "framework": framework,
                        "method": method,
                        "path": full_path,
                        "handler": fid,
                        "auth_signal": "detected" if auth else "not_detected",
                        "auth_evidence": auth,
                        "rate_limit_signal": "detected" if rate else "not_detected",
                        "rate_limit_evidence": rate,
                        "signal_scope": "route, router and handler only; app middleware and gateways are not visible",
                    },
                ))
                self.edges.add(mod.node_id, eid, EdgeKind.CONTAINS, OBS)
                self.edges.add(eid, fid, EdgeKind.INVOKES, OBS, f"{mod.file.path}:{dec.lineno}")

    def _service_node(self, pkg: KnownPackage, embedding: bool) -> str:
        if embedding and pkg.service_kind is not NodeKind.EMBEDDING_MODEL:
            node_id, kind, name = f"embedding:{pkg.key}", NodeKind.EMBEDDING_MODEL, f"{pkg.display} embeddings"
        else:
            assert pkg.service_id and pkg.service_kind
            node_id, kind, name = pkg.service_id, pkg.service_kind, pkg.display
        self.graph.add_node(ArchitectureNode(
            id=node_id, kind=kind, name=name, provenance=OBS,
            attributes={"package": pkg.key, "category": pkg.category},
        ))
        return node_id

    def _call(self, mod: _Module, owner: str, cls: str | None, call: ast.Call) -> None:
        parts = _chain(call.func)
        if not parts:
            return
        dotted = ".".join(parts)
        site = f"{mod.file.path}:{call.lineno}"
        imported = [p for p in catalog.KNOWN_PACKAGES if p.key in mod.providers]

        # LLM calls
        llm_handled = False
        for pkg_shape in _ALL_LLM_SHAPES:
            if not _shape_matches(dotted, pkg_shape):
                continue
            candidates = [p for p in imported if p.category == catalog.LLM_PROVIDER and pkg_shape in p.shapes]
            if candidates:
                prov = OBS if len(candidates) == 1 and _is_strong(pkg_shape) else INF
                for p in candidates:
                    self.edges.add(owner, self._service_node(p, embedding=False), EdgeKind.INVOKES, prov, site, shape=pkg_shape)
                llm_handled = True
            elif pkg_shape in STRONG_LLM_SHAPES and not (
                catalog.LLM_SHAPE_COLLISIONS.get(pkg_shape, frozenset()) & mod.imported_tops
            ):
                self.graph.add_node(ArchitectureNode(
                    id=UNKNOWN_LLM_NODE_ID, kind=NodeKind.LANGUAGE_MODEL, name="Unidentified LLM provider",
                    provenance=INF,
                    attributes={"reason": "LLM-shaped call with no known provider package imported"},
                ))
                self.edges.add(owner, UNKNOWN_LLM_NODE_ID, EdgeKind.INVOKES, INF, site, shape=pkg_shape)
                self.unknowns.append(Unknown(
                    kind="unidentified_provider", path=mod.file.path, line=call.lineno, subject=dotted,
                    detail=f"`{dotted}(...)` matches the LLM call shape `{pkg_shape}` but no known provider "
                           "package is imported in this module; the provider is unknown",
                ))
                llm_handled = True
            break
        if llm_handled:
            return

        # Embeddings, databases, vector stores
        for kind_attr, edge_kind, embedding in (("embedding_shapes", EdgeKind.INVOKES, True), ("shapes", EdgeKind.QUERIES, False)):
            matches: list[tuple[KnownPackage, str]] = []
            for p in imported:
                if not embedding and p.category not in {catalog.DATABASE, catalog.VECTOR_STORE}:
                    continue
                shape = next((s for s in getattr(p, kind_attr) if _shape_matches(dotted, s)), None)
                if shape and (p.service_id or embedding):
                    matches.append((p, shape))
            for p, shape in matches:
                prov = OBS if len(matches) == 1 and _is_strong(shape) else INF
                self.edges.add(owner, self._service_node(p, embedding), edge_kind, prov, site, shape=shape)
            if matches:
                return

        # Local function calls, resolved by name (always INFERRED).
        target = self._resolve_local_call(mod, cls, parts)
        if target and target != owner:
            self.edges.add(owner, target, EdgeKind.INVOKES, INF, site, resolution="by_name")

    def _resolve_local_call(self, mod: _Module, cls: str | None, parts: list[str]) -> str | None:
        if len(parts) == 1:
            name = parts[0]
            if name in mod.symbol_aliases:
                target_mod, symbol = mod.symbol_aliases[name]
                fid = f"fn:{target_mod}.{symbol}"
                return fid if fid in self.fn_ids else None
            if name in mod.external_aliases:
                return None
            if name in mod.functions:
                return mod.functions[name][0]
            candidates = self.fn_by_name.get(name, [])
            return candidates[0] if len(candidates) == 1 else None
        if parts[0] == "self" and cls and len(parts) == 2:
            fid = f"fn:{mod.name}.{cls}.{parts[1]}"
            return fid if fid in self.fn_ids else None
        if parts[0] in mod.module_aliases and len(parts) >= 2:
            target_mod = mod.module_aliases[parts[0]]
            for split in range(len(parts) - 1, 0, -1):
                resolved = self.resolve(".".join([target_mod, *parts[1:split]]))
                if resolved is None:
                    continue
                fid = f"fn:{resolved.name}.{'.'.join(parts[split:])}"
                if fid in self.fn_ids:
                    return fid
        return None

    # ---- finish
    def finish(self) -> None:
        for pkg_id, (known, top) in self.used_packages.items():
            self.graph.add_node(ArchitectureNode(
                id=pkg_id, kind=NodeKind.PACKAGE, name=known.display if known else top, provenance=OBS,
                attributes={"ecosystem": "python", "category": known.category if known else None, "imported": True},
            ))
        self.edges.flush(self.graph)


# --------------------------------------------------------------------------- #
# Entry point
# --------------------------------------------------------------------------- #


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


def discover(root: str | Path) -> DiscoveryResult:
    """Run Atlas over ``root``. Read-only: no repository code is imported or executed."""
    root = Path(root).resolve()
    inventory: RepoInventory = walk_repo(root)
    unknowns: list[Unknown] = []
    graph = ArchitectureGraph()
    graph.add_node(ArchitectureNode(
        id=PROJECT_NODE_ID, kind=NodeKind.SERVICE, name=root.name, provenance=OBS,
        location=Location(path="."),
    ))

    # Manifests
    manifests = _Manifests(unknowns)
    parsed_languages: set[str] = set()
    for f in inventory.files:
        name = f.path.rsplit("/", 1)[-1].lower()
        handler = None
        if name == "pyproject.toml":
            handler = manifests.pyproject
        elif re.fullmatch(r"requirements.*\.txt", name) or (f.path.startswith("requirements/") and name.endswith(".txt")):
            handler = manifests.requirements
        elif name == "package.json":
            handler = manifests.package_json
        elif f.language == "dockerfile":
            handler = manifests.dockerfile
            parsed_languages.add("dockerfile")
        elif f.path.endswith(".tf"):
            handler = manifests.terraform
            parsed_languages.add("terraform")
        if handler is None:
            continue
        try:
            handler(f.path, _decode(read_bytes(f)))
        except OSError as exc:
            unknowns.append(Unknown(kind="unreadable_file", path=f.path, detail=str(exc)))

    for node in [*manifests.containers, *manifests.cloud]:
        graph.add_node(node)
    # Python (adds its own package nodes, merged with declared ones below)
    py = _PythonAnalyzer(inventory.files, graph, unknowns)
    py.parse_all()
    py.analyze_all()
    if py.modules:
        parsed_languages.add("python")

    for d in manifests.declared.values():
        known = catalog.by_dist(d.name) if d.ecosystem == "python" else catalog.by_npm(d.name)
        pkg_id = (
            _python_pkg_id(known, d.name) if d.ecosystem == "python" and known else _pkg_node_id(d.ecosystem, d.name)
        )
        graph.add_node(ArchitectureNode(
            id=pkg_id, kind=NodeKind.PACKAGE, name=known.display if known else d.name, provenance=OBS,
            attributes={
                "ecosystem": d.ecosystem,
                "category": known.category if known else None,
                "declared_in": dict(sorted(d.specs.items())),
                "dev_only": d.dev,
            },
        ))
        py.edges.add(PROJECT_NODE_ID, pkg_id, EdgeKind.DEPENDS_ON, OBS)
    for node in manifests.containers:
        py.edges.add(PROJECT_NODE_ID, node.id, EdgeKind.DEPLOYS_TO, OBS)
    for node in manifests.cloud:
        py.edges.add(PROJECT_NODE_ID, node.id, EdgeKind.DEPENDS_ON, OBS)
    py.finish()

    # Source languages Atlas inventories but does not parse.
    for language, count in inventory.languages.items():
        if language in SOURCE_LANGUAGES:
            sample = [f.path for f in inventory.by_language(language)][:5]
            unknowns.append(Unknown(
                kind="unparsed_language", subject=language, path=sample[0] if sample else None,
                detail=f"{count} {language} file(s) inventoried but not parsed; components, calls and "
                       f"endpoints inside them are unknown (e.g. {', '.join(sample)})",
            ))

    revision = git_revision(root)
    if revision is None:
        unknowns.append(Unknown(kind="revision", detail="not a git checkout (or git unavailable); revision is unknown"))

    return DiscoveryResult(
        root=root,
        revision=revision,
        languages=inventory.languages,
        parsed_languages=sorted(parsed_languages),
        files_scanned=len(inventory.files),
        skipped=inventory.skipped,
        graph=graph,
        unknowns=unknowns,
    )
