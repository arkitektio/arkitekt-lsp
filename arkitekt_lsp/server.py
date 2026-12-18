"""The language server: ``arkitekt check`` on save, the BSX of each blok checked as it is typed.

It runs in the app's own environment (the editor starts that environment's ``arkitekt-lsp``):

- **On save** of a Python file it runs ``arkitekt check --json-out`` for the app the file belongs
  to, in a child process: a check imports the app, and an import that hangs, crashes or leaves
  modules behind must not take the server with it. A newer save stops the older check.
- **What the check found** is published at the BSX it is about (:mod:`.placement`), in every file
  it names, and follows its blok as the code around it is edited.
- **A blok edited since** is checked as it is typed (:mod:`.live`), in process and without the app,
  against the scope the check said it has (:mod:`.scopes`): its literal stays anchored to its blok.
- ``bsx/regions`` hands a client the blok literals of a document, each with its blok's scope when a
  check has seen it, for what it does in them itself (an editor's completion).
- A ``.bsx`` file is one blok: read by the app (``app.blok(name, Path(...))``), it is checked
  against it like a literal; saving it checks the app the last check found reading it.

All of that is local. Only with ``--connect`` (``arkitekt.server.connect``) does it also ask rekuest,
read-only, who would satisfy each dependency the app declares (:mod:`.connected`): a count above the
protocol, a warning when nobody does, the agents on hover.

Which app a file belongs to: the file itself when it declares one (``App(``), by the ``target``
setting if that names the file (``many.py:api``), else the ``target`` setting, else the project's
default (``ARKITEKT_APP``, or ``app.py``). A project is the nearest directory with a
``pyproject.toml``. ``arkitekt/apps`` lists what there is to choose from.
"""

import argparse
import asyncio
import json
import logging
import os
import sys
import tempfile
import uuid
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from arkitekt_spec.blok.catalogs.fetch import CatalogUnavailable
from lsprotocol import types
from pygls.lsp.server import LanguageServer
from pygls.uris import from_fs_path, to_fs_path
from pygls.workspace import TextDocument

from arkitekt_lsp.apps import DECLARES_APP, find_apps, names_file, project_root
from arkitekt_lsp.connected import (
    DEFAULT_URL,
    MESH_MODES,
    ActionsUnavailable,
    Availability,
    Connection,
    action_lens_title,
    class_span,
    declared_protocols,
    dependency_key_at,
    forget_login,
    forget_sessions,
    hover_markdown,
    lens_title,
    live_target,
    problem,
)
from arkitekt_lsp.declare import (
    CannotDeclare,
    action_missing,
    class_name_for,
    class_names,
    import_line,
    known_structures,
    signature,
    state_missing,
    write_dependency,
)
from arkitekt_lsp.gate import CODE as GATE_CODE
from arkitekt_lsp.gate import Finding, fingerprint, gate
from arkitekt_lsp.live import (
    forget_unavailable,
    is_address,
    live_findings,
    published_catalogs,
)
from arkitekt_lsp.placement import Span, place, place_in_literal
from arkitekt_lsp.regions import (
    BlokLiteral,
    blok_literals,
    generated_bloks,
    is_bsx,
    literals_of,
)
from arkitekt_lsp.scopes import Anchors, anchor_bloks, blok_of
from arkitekt_lsp.selfrefs import find, self_path_at, target_of

logger = logging.getLogger(__name__)

CHECK_SOURCE = "arkitekt check"
"""The source of what the check found: as the app sees it."""
LIVE_SOURCE = "bsx"
"""The source of what an edited blok says about itself: as typed."""
REKUEST_SOURCE = "rekuest"
"""The source of what the server said about a dependency: connected only."""
REKUEST_STATUS = "arkitekt/rekuest"
"""Told to the client whenever the connection changes."""
REKUEST_REFRESH = "arkitekt/rekuest/refresh"
REKUEST_LOGIN = "arkitekt/rekuest/login"
"""Taken from the client: log in now, at ``url`` if it names one."""
REKUEST_LOGOUT = "arkitekt/rekuest/logout"
"""Asked by the client: leave, revoke the login and forget it."""
REKUEST_REAUTH = "arkitekt/rekuest/reauth"
"""Taken from the client: drop the saved login and connect with a fresh one, at ``url`` if it names one."""
REKUEST_FORGET = "arkitekt/rekuest/forget"
"""Asked by the client: leave, revoke the login and delete every saved session of the server's apps."""
REKUEST_OFFERS = "arkitekt/rekuest/offers"
"""Asked by the client: the agents, and what each offers."""
REKUEST_DECLARE = "arkitekt/rekuest/declare"
"""Asked by the client: write a dependency on what it picked of one agent into a file."""
REKUEST_CHALLENGE = "arkitekt/rekuest/challenge"
"""Told to a client that shows the login itself: what to approve, and where."""
STATUS = "arkitekt/status"
"""Told to the client whenever a check starts or ends."""
APPS = "arkitekt/apps"
"""Asked by the client: the apps of the workspace, to choose from."""
CATALOG = "arkitekt/catalog"
"""Asked by the client: a published catalog (and those it extends), as published, to complete against."""
QUERY = "arkitekt/query"
"""Asked by the client's panel: a read on one service. Needs ``server.actions``."""
ACTION = "arkitekt/action"
"""Asked by the client's panel: an action of the server, by hash, with its ports."""
CALL = "arkitekt/call"
"""Asked by the client's panel: start an action. Its events follow as ``TASK`` notifications."""
CANCEL = "arkitekt/cancel"
"""Asked by the client's panel: cancel a task."""
TASK = "arkitekt/task"
"""Told to the client: a task's new events, and whether it has ended."""
LIVE = "arkitekt/live"
"""Request: where the Orkestrator shows the blok at a line, on the app's running agents."""
REGIONS = "bsx/regions"
CHECK = "arkitekt/check"

_GENERATED = "This blok is an f-string: Python fills it in once, when the app starts, and it is static after that."
_GENERATED_HINT = (
    "What should follow the app as it runs belongs in the blok: <foreach>, <if> and expressions. "
    "Turn this warning off with the setting check.warnOnFStrings."
)
_SEVERITY = {
    "error": types.DiagnosticSeverity.Error,
    "warning": types.DiagnosticSeverity.Warning,
    "info": types.DiagnosticSeverity.Information,
}
_LIVE_DELAY = 0.3

try:
    __version__ = version("arkitekt-lsp")
except PackageNotFoundError:  # pragma: no cover - a source checkout
    __version__ = "0.0.0"


@dataclass
class Settings:
    """What the client configures (``arkitekt.*``); initialization options, then configuration."""

    check_on_save: bool = True
    timeout: float = 120.0
    warn_on_fstrings: bool = True
    """Warn at a blok written as an f-string: generated once, when the app starts."""
    gate: bool = True
    """Import no app whose top level does more than declare (:mod:`.gate`), until trusted."""
    target: str | None = None
    catalogs: tuple[str, ...] = ()
    """The published catalogs the apps here are written for, by address: each check pulls them
    (``arkitekt check --catalog``), so a blok naming one is held to it."""
    connect: bool = False
    """Ask rekuest about dependencies. Off, the server talks to nothing."""
    actions: bool = False
    """Also log in as the app that may start tasks and read mikro, for the client's action panel."""
    server_url: str = DEFAULT_URL
    mesh: str = "auto"
    """How the connection reaches services that are only on the deployment's mesh (``MESH_MODES``)."""
    mesh_from_flags: bool = False
    """``--mesh`` was given: the editor's ``arkitekt.server.mesh`` does not move it."""
    server_from_flags: bool = False
    """``--connect`` or ``--server`` was given: what the editor configures does not move it."""
    client_picks_dependencies: bool = False
    """The client said so at initialization: a connected file offers it the way in, above its app."""
    client_shows_login: bool = False
    """The client said so at initialization: it gets the challenge, not a plain message."""

    def update(self, options: Any) -> None:  # noqa: ANN401 - LSPAny
        if not isinstance(options, dict):
            return
        check = options.get("check")
        if isinstance(check, dict):
            options = {
                **options,
                "checkOnSave": check.get("onSave"),
                "timeout": check.get("timeout"),
                "warnOnFStrings": check.get("warnOnFStrings"),
                "gate": check.get("gate"),
            }
        if isinstance(options.get("checkOnSave"), bool):
            self.check_on_save = options["checkOnSave"]
        if isinstance(options.get("timeout"), (int, float)) and options["timeout"] > 0:
            self.timeout = float(options["timeout"])
        if isinstance(options.get("warnOnFStrings"), bool):
            self.warn_on_fstrings = options["warnOnFStrings"]
        if isinstance(options.get("gate"), bool):
            self.gate = options["gate"]
        if "target" in options:
            self.target = options["target"] or None
        if isinstance(options.get("catalogs"), list):
            # Only addresses: nothing else is ever pulled, whatever a workspace's settings say.
            self.catalogs = tuple(
                dict.fromkeys(
                    catalog for catalog in options["catalogs"] if is_address(catalog)
                )
            )
        if options.get("clientPicksDependencies") is True:
            self.client_picks_dependencies = True
        if options.get("clientShowsLogin") is True:
            self.client_shows_login = True
        server = options.get("server")
        if isinstance(server, dict) and not self.server_from_flags:
            if isinstance(server.get("connect"), bool):
                self.connect = server["connect"]
            if isinstance(server.get("url"), str):
                self.server_url = server["url"].strip() or DEFAULT_URL
        if isinstance(server, dict) and isinstance(server.get("actions"), bool):
            self.actions = server["actions"]
        if (
            isinstance(server, dict)
            and server.get("mesh") in MESH_MODES
            and not self.mesh_from_flags
        ):
            self.mesh = server["mesh"]


@dataclass(frozen=True)
class CheckKey:
    """One app to check: its project and the target ``arkitekt check`` takes (None: the default)."""

    root: str
    target: str | None

    def __str__(self) -> str:
        return self.target or f"{Path(self.root).name} (default app)"


@dataclass
class CheckState:
    report: dict[str, Any] | None = None
    """The last report: what is wrong now."""
    last_good: dict[str, Any] | None = None
    """The last report of a check that got through: what the app declares. A check that fails
    knows no bloks, and a broken save is when a blok's scope is needed most."""
    located: dict[str, set[str]] | None = None
    """Per file (real path), the bloks whose source was one of its literals when the report came."""
    anchors: dict[str, Anchors] | None = None
    """Per file (real path), the blok each of its literals held when the report came."""
    availability: dict[str, Availability] = field(
        default_factory=dict[str, Availability]
    )
    """Per protocol the report lists, by name, who the server said would satisfy it."""
    offered: dict[str, dict[str, Any] | None] = field(
        default_factory=dict[str, dict[str, Any] | None]
    )
    """Per action hash the report lists, what the server knows by it (None: nothing): the panel's lens."""
    process: asyncio.subprocess.Process | None = None
    generation: int = 0
    gated: list[Finding] = field(default_factory=list[Finding])
    """What its import would run that nobody trusted: the app was not imported for it."""


def bsx_file_of(found: dict[str, Any], report: dict[str, Any]) -> str | None:
    """The ``.bsx`` file (real path) a report diagnostic is about: its own, else its blok's."""
    file = found.get("bsx_file")
    if not file:
        file = next(
            (
                blok.get("bsx_file")
                for blok in report.get("bloks", [])
                if blok.get("blok") == found.get("blok")
            ),
            None,
        )
    return os.path.realpath(file) if isinstance(file, str) and file else None


def bsx_files(report: dict[str, Any]) -> set[str]:
    """Every ``.bsx`` file (real path) a report names."""
    files = {bsx_file_of(found, report) for found in report.get("diagnostics", [])}
    files |= {
        os.path.realpath(blok["bsx_file"])
        for blok in report.get("bloks", [])
        if blok.get("bsx_file")
    }
    return {file for file in files if file}


class ArkitektLanguageServer(LanguageServer):
    """See the module: the check, its placement and the live layer, for one editor."""

    def __init__(self) -> None:
        super().__init__(
            "arkitekt-lsp",
            __version__,
            text_document_sync_kind=types.TextDocumentSyncKind.Incremental,
        )
        self.settings = Settings()
        self.checks: dict[CheckKey, CheckState] = {}
        self.trusted: dict[str, set[str]] = {}
        """Per file (real path), the gate findings trusted to run, by :func:`.gate.fingerprint`."""
        self.published: dict[str, str] = {}
        """The documents told something, by unquoted URI: told again (if only that it is clean) on
        every refresh."""
        self.pending: dict[str, asyncio.TimerHandle] = {}
        self.one_at_a_time = asyncio.Semaphore(1)
        """Checks import whole apps (torch, CUDA): opening many app files queues them, newest kept."""
        self.connection: Connection | None = None
        self.offers: dict[str, dict[str, Any]] = {}
        """What the agents offered, when last asked: what a pick of them is read against."""
        """The read-only login, when connecting was asked for."""

    # -- which app

    def folders(self) -> list[Path]:
        folders = [
            Path(to_fs_path(folder.uri) or "")
            for folder in self.workspace.folders.values()
        ]
        if not folders and self.workspace.root_path:
            folders = [Path(self.workspace.root_path)]
        return [folder.resolve() for folder in folders]

    def check_key(self, uri: str) -> CheckKey | None:
        """The app the file at ``uri`` belongs to, or None when it belongs to none this knows of."""
        fs_path = to_fs_path(uri)
        if fs_path is None or not (fs_path.endswith(".py") or is_bsx(fs_path)):
            return None
        path = Path(fs_path).resolve()
        if is_bsx(fs_path):
            # The app a check found reading it; else the project's.
            for key, state in self.checks.items():
                if str(path) in bsx_files(state.report or {}) | bsx_files(
                    state.last_good or {}
                ):
                    return key
        root = project_root(path, self.folders())
        try:
            text = self.workspace.get_text_document(uri).source
        except OSError:
            return None
        if (
            not is_bsx(fs_path)
            and DECLARES_APP.search(text)
            and path.is_relative_to(root)
        ):
            relative = path.relative_to(root).as_posix()
            if self.settings.target and names_file(self.settings.target, relative):
                return CheckKey(str(root), self.settings.target)
            return CheckKey(str(root), relative)
        if self.settings.target:
            return CheckKey(str(root), self.settings.target)
        if os.environ.get("ARKITEKT_APP") or (root / "app.py").exists():
            return CheckKey(str(root), None)
        return None

    # -- the check

    def status(self, state: str, key: CheckKey, **fields: object) -> None:
        self.protocol.notify(STATUS, {"state": state, "app": str(key), **fields})

    def is_open(self, uri: str) -> bool:
        """Whether the client has ``uri`` open (pygls keys documents by the unquoted URI)."""
        return unquote(uri) in self.workspace.text_documents

    async def run_check(self, key: CheckKey) -> None:
        """Check ``key``'s app in a child process and publish what it found; a newer run stops this one.

        One check runs at a time; a run still queued when a newer one for the same app is asked
        for never starts.
        """
        state = self.checks.setdefault(key, CheckState())
        state.generation += 1
        generation = state.generation
        if state.process is not None and state.process.returncode is None:
            state.process.kill()
        async with self.one_at_a_time:
            if state.generation == generation:
                await self._check(key, state, generation)

    def untrusted(self, key: CheckKey) -> list[Finding]:
        """What importing ``key``'s app would run, less each file whose findings were trusted as they read."""
        if not self.settings.gate:
            return []
        sources = {
            os.path.realpath(path): document.source
            for document in self.workspace.text_documents.values()
            if (path := to_fs_path(document.uri)) is not None
        }
        by_file: dict[str, list[Finding]] = {}
        for finding in gate(key.root, key.target, sources):
            by_file.setdefault(finding.file, []).append(finding)
        return [
            finding
            for file, findings in by_file.items()
            if fingerprint(findings) not in self.trusted.get(file, set())
            for finding in findings
        ]

    def trust(self, path: str) -> list[CheckKey]:
        """Trust what the gate found in ``path`` as it reads now; the apps it held back."""
        held = [
            key
            for key, state in self.checks.items()
            if any(f.file == path for f in state.gated)
        ]
        for key in held:
            findings = [f for f in self.checks[key].gated if f.file == path]
            self.trusted.setdefault(path, set()).add(fingerprint(findings))
        return held

    async def _check(self, key: CheckKey, state: CheckState, generation: int) -> None:
        gated = self.untrusted(key)
        if gated or state.gated:
            state.gated = gated
            if gated:
                state.report = None
            self.refresh_all()
        if gated:
            files = {os.path.basename(f.file) for f in gated}
            self.status(
                "failed",
                key,
                message=f"Not checked: importing the app would run top-level code in {', '.join(sorted(files))}. "
                "Move it into a function, or use the quick fix to check anyway.",
            )
            return
        self.status("checking", key)
        with tempfile.TemporaryDirectory(prefix="arkitekt-lsp-") as directory:
            out = Path(directory) / "report.json"
            args = ["--work-dir", key.root, "check", "--json-out", str(out)]
            for catalog in self.settings.catalogs:
                args += ["--catalog", catalog]
            if key.target is not None:
                args.append(key.target)
            process = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "arkitekt.cli.main",
                *args,
                cwd=key.root,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
                env={**os.environ, "NO_COLOR": "1"},
            )
            state.process = process
            try:
                _, stderr = await asyncio.wait_for(
                    process.communicate(), self.settings.timeout
                )
            except TimeoutError:
                process.kill()
                await process.wait()
                if state.generation == generation:
                    self.status(
                        "failed",
                        key,
                        message=f"The check took longer than {self.settings.timeout:g}s and was stopped.",
                    )
                return
            if state.generation != generation:
                return  # a newer save superseded it
            if not out.exists():
                said = stderr.decode(errors="replace").strip()
                logger.warning("arkitekt check wrote no report for %s: %s", key, said)
                self.status(
                    "failed", key, message=said or "The check ended without a report."
                )
                return
            report = json.loads(out.read_text())
        state.report = report
        state.located = self.locate(report)
        if report.get("ok"):
            state.last_good = report
            state.anchors = self.anchor(report)
        self.refresh_all()
        if self.connection is not None:
            asyncio.ensure_future(self.ask_about(state))
        diagnostics = report.get("diagnostics", [])
        unplaced = [
            d["message"]
            for d in diagnostics
            if not d.get("file") or not Path(d["file"]).exists()  # noqa: ASYNC240 -- a stat of a file the report names, on the local disk
        ]
        self.status(
            "ok" if report.get("ok") else "failed",
            key,
            errors=sum(1 for d in diagnostics if d.get("level") == "error"),
            warnings=sum(1 for d in diagnostics if d.get("level") == "warning"),
            message=unplaced[0] if unplaced else None,
        )

    def locate(self, report: dict[str, Any]) -> dict[str, set[str]]:
        """Per file the report names, the bloks whose source is one of its literals as it reads now."""
        bloks = {
            blok["blok"]: blok["source"]
            for blok in report.get("bloks", [])
            if "source" in blok
        }
        located: dict[str, set[str]] = {}
        for found in report.get("diagnostics", []):
            file, blok = found.get("file"), found.get("blok")
            if not file or blok not in bloks:
                continue
            path = os.path.realpath(file)
            if path not in located:
                uri = from_fs_path(file)
                try:
                    text = (
                        self.workspace.get_text_document(uri).source
                        if uri
                        else Path(file).read_text()
                    )
                except OSError:
                    continue
                values = {literal.value for literal in blok_literals(text)}
                located[path] = {
                    key for key, source in bloks.items() if source in values
                }
        return located

    def anchor(self, report: dict[str, Any]) -> dict[str, Anchors]:
        """Per file the report's bloks were declared in, the blok each of its literals holds now."""
        anchors: dict[str, Anchors] = {}
        for blok in report.get("bloks", []):
            file = blok.get("file")
            if not isinstance(file, str) or "scope" not in blok:
                continue
            path = os.path.realpath(file)
            if path in anchors:
                continue
            uri = from_fs_path(file)
            try:
                text = (
                    self.workspace.get_text_document(uri).source
                    if uri
                    else Path(file).read_text()
                )
            except OSError:
                continue
            anchors[path] = anchor_bloks(text, blok_literals(text), path, report)
        return anchors

    def scope_of(
        self, path: str, literals: list[BlokLiteral], index: int
    ) -> tuple[str, dict[str, Any]] | None:
        """The blok the ``index``-th literal of the file at real ``path`` is and its scope, if a check saw it."""
        known = self.known_blok(path, literals, index)
        return (known[0], known[1]["scope"]) if known is not None else None

    def known_blok(
        self, path: str, literals: list[BlokLiteral], index: int
    ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        """That blok, its record and the report it is in."""
        if is_bsx(path):
            for state in self.checks.values():
                for blok in (state.last_good or {}).get("bloks", []):
                    file = blok.get("bsx_file")
                    if "scope" in blok and file and os.path.realpath(file) == path:
                        return blok["blok"], blok, state.last_good or {}
            return None
        for state in self.checks.values():
            if state.last_good is None:
                continue
            records = {
                blok["blok"]: blok
                for blok in state.last_good.get("bloks", [])
                if "scope" in blok
            }
            sources = {
                key: blok["source"] for key, blok in records.items() if "source" in blok
            }
            key = blok_of(literals, index, (state.anchors or {}).get(path), sources)
            if key is not None and key in records:
                return key, records[key], state.last_good
        return None

    def self_reference(
        self, uri: str, position: types.Position
    ) -> tuple[types.Location, str, types.Range] | None:
        """What the ``self.…`` segment at ``position`` names: where, a hover of it, and the segment's range."""
        fs_path = to_fs_path(uri)
        if fs_path is None:
            return None
        document = self.workspace.get_text_document(uri)
        offset = document.offset_at_position(position)
        path = os.path.realpath(fs_path)
        literals = literals_of(path, document.source)
        for index, literal in enumerate(literals):
            inside = literal.to_value(offset)
            at = self_path_at(literal.value, inside) if inside is not None else None
            known = self.known_blok(path, literals, index) if at is not None else None
            target = (
                target_of(known[2], at)
                if known is not None and at is not None
                else None
            )
            if target is None or at is None:
                continue
            uri_of = from_fs_path(target.file)
            if uri_of is None:
                return None
            declared = self.workspace.get_text_document(uri_of)
            try:
                found = find(declared.source, target)
            except OSError:  # moved or deleted since the check
                return None
            if found is None:
                return None
            location = types.Location(
                uri=uri_of,
                range=types.Range(
                    start=declared.client_position_at_offset(found.start),
                    end=declared.client_position_at_offset(found.end),
                ),
            )
            segment = types.Range(
                start=document.client_position_at_offset(literal.to_source(at.span[0])),
                end=document.client_position_at_offset(literal.to_source(at.span[1])),
            )
            return location, found.hover, segment
        return None

    # -- the server (connected only)

    def connection_status(self, state: str, message: str | None = None) -> None:
        url = (
            self.connection.url
            if self.connection is not None
            else self.settings.server_url
        )
        self.protocol.notify(
            REKUEST_STATUS, {"state": state, "url": url, "message": message}
        )

    async def show_login(self, challenge: Any) -> None:  # noqa: ANN401 - fakts' DeviceCodeChallenge
        """Offer the login in the editor; opening it is the user's click, and waiting is not on them."""
        if self.settings.client_shows_login:
            url = (
                self.connection.url
                if self.connection is not None
                else self.settings.server_url
            )
            self.protocol.notify(
                REKUEST_CHALLENGE,
                {
                    "url": url,
                    "code": challenge.user_code,
                    "link": challenge.verification_uri_complete,
                    "expiresIn": challenge.expires_in,
                },
            )
            return

        async def offer() -> None:
            chosen = await self.window_show_message_request_async(
                types.ShowMessageRequestParams(
                    type=types.MessageType.Info,
                    message=f"Arkitekt: approve read-only access for this editor (code {challenge.user_code}).",
                    actions=[types.MessageActionItem(title="Open")],
                )
            )
            if chosen is not None:
                await self.window_show_document_async(
                    types.ShowDocumentParams(
                        uri=challenge.verification_uri_complete, external=True
                    )
                )

        asyncio.ensure_future(offer())

    async def connect_as_configured(self, reauth: bool = False) -> None:
        """Make the connection what the settings say: none, or one to their server. ``reauth``
        connects anew with a fresh login, whatever is saved."""
        wanted = self.settings.server_url if self.settings.connect else None
        current = self.connection
        if (
            not reauth
            and current is not None
            and current.url == wanted
            and current.actions == self.settings.actions
            and current.mesh == self.settings.mesh
        ):
            return
        if current is not None:
            self.connection = None
            await current.stop()
            for state in self.checks.values():
                state.availability = {}
                state.offered = {}
            self.refresh_all()
            self.connection_status("off")
        if wanted is None:
            return
        connection = Connection(
            wanted,
            self.connection_status,
            self.show_login,
            __version__,
            self.settings.actions,
            self.settings.mesh,
            reauth,
        )
        self.connection = connection
        await connection.start()
        if (
            self.connection is not connection
        ):  # turned off or moved while the login was pending
            await connection.stop()
            return
        for state in self.checks.values():
            await self.ask_about(state)

    def structures_known_to(self, uri: str) -> dict[str, Any]:
        """The classes the app of ``uri`` has for identifiers, as its last good check said."""
        key = self.check_key(uri)
        state = self.checks.get(key) if key is not None else None
        return known_structures(state.last_good if state is not None else None)

    async def log_in(self, url: str | None = None) -> None:
        """Connect because the user asked, also where the settings alone would change nothing: a
        connection that failed keeps its url, and only asking again gives it another go."""
        self.settings.connect = True
        if url:
            self.settings.server_url = url.strip() or DEFAULT_URL
        current = self.connection
        if current is not None and current.url == self.settings.server_url:
            if current.connected:
                self.connection_status("connected")
                return
            if current.pending is not None:
                return
            self.connection = None
            await current.stop()
        await self.connect_as_configured()

    async def reauthenticate(self, url: str | None = None) -> None:
        """Connect with a fresh login: what is saved (a session gone stale, from another
        organization) is replaced, not tried."""
        self.settings.connect = True
        if url:
            self.settings.server_url = url.strip() or DEFAULT_URL
        await self.connect_as_configured(reauth=True)

    async def forget_sessions(self) -> int:
        """Log out, then delete every session the server's apps saved, any version, any server:
        how many files went."""
        await self.log_out()
        return await asyncio.to_thread(forget_sessions)

    async def log_out(self) -> bool:
        """Leave, then revoke and forget the login; whether there was one. In that order: a run still
        going would write the session back when its token rotates."""
        url = (
            self.connection.url
            if self.connection is not None
            else self.settings.server_url
        )
        self.settings.connect = False
        await self.connect_as_configured()
        # Both logins: the one that may call must not outlive turning the setting off.
        forgotten = await asyncio.to_thread(forget_login, url, __version__, True)
        forgotten = (
            await asyncio.to_thread(forget_login, url, __version__, False) or forgotten
        )
        self.connection_status("off")
        return forgotten

    async def ask_about(self, state: CheckState) -> None:
        """Ask the server about every protocol ``state``'s report lists, and tell what it said."""
        connection = self.connection
        if connection is None or state.last_good is None:
            return
        answers: dict[str, Availability] = {}
        for protocol in declared_protocols(state.last_good):
            answer = await connection.availability(protocol["dependency"])
            if answer is not None:
                answers[protocol["name"]] = answer
        state.availability = answers
        if connection.actions and connection.connected:
            state.offered = await self.ask_about_actions(connection, state.last_good)
        self.refresh_all()
        capabilities = self.protocol.client_capabilities.workspace
        if (
            capabilities is not None
            and capabilities.code_lens is not None
            and capabilities.code_lens.refresh_support
        ):
            self.workspace_code_lens_refresh(None)

    async def ask_about_actions(
        self, connection: Connection, report: dict[str, Any]
    ) -> dict[str, dict[str, Any] | None]:
        """What the server knows by each action's hash; an action it could not be asked about is left out."""
        hashes = [str(action["hash"]) for action in report.get("actions") or ()]
        answers = await asyncio.gather(
            *(connection.action(hash_) for hash_ in hashes), return_exceptions=True
        )
        for answer in answers:
            if isinstance(answer, BaseException):
                logger.warning("Asking the server about an action failed: %s", answer)
        return {
            hash_: answer
            for hash_, answer in zip(hashes, answers, strict=True)
            if not isinstance(answer, BaseException)
        }

    def action_lenses(self, path: str, document: Any) -> list[types.CodeLens]:  # noqa: ANN401 - pygls' document
        """A lens above each action of the file at real ``path``: run it, or why it cannot run yet."""
        lenses: list[types.CodeLens] = []
        for state in self.checks.values():
            for action in (state.last_good or {}).get("actions") or ():
                file, line, hash_ = (
                    action.get("file"),
                    action.get("line"),
                    str(action.get("hash")),
                )
                if (
                    not isinstance(file, str)
                    or not isinstance(line, int)
                    or os.path.realpath(file) != path
                ):
                    continue
                if hash_ not in state.offered or line < 1 or line > len(document.lines):
                    continue
                at = types.Position(line=line - 1, character=0)
                lenses.append(
                    types.CodeLens(
                        range=types.Range(start=at, end=at),
                        command=types.Command(
                            title=action_lens_title(state.offered[hash_]),
                            command="arkitekt.runAction",
                            arguments=[
                                {
                                    "hash": hash_,
                                    "name": action.get("name")
                                    or action.get("interface"),
                                }
                            ],
                        ),
                    )
                )
        return lenses

    def orkestrator_lenses(self, path: str, document: Any) -> list[types.CodeLens]:  # noqa: ANN401 - pygls' document
        """ "Open in Orkestrator" above each action, and above each blok read from a ``.bsx`` file.

        A blok written in the file has its lens on its literal, from the client.
        """
        lenses: list[types.CodeLens] = []

        def lens(line: object, uri: str, at_line: int, interface: str | None) -> None:
            if not isinstance(line, int) or line < 1 or line > len(document.lines):
                return
            at = types.Position(line=line - 1, character=0)
            lenses.append(
                types.CodeLens(
                    range=types.Range(start=at, end=at),
                    command=types.Command(
                        title="$(link-external) Open in Orkestrator",
                        command="arkitekt.openInOrkestrator",
                        arguments=[uri, at_line, interface],
                    ),
                )
            )

        here = from_fs_path(path) or ""
        for state in self.checks.values():
            report = state.last_good or {}
            for blok in report.get("bloks") or ():
                file, bsx = blok.get("file"), blok.get("bsx_file")
                if (
                    isinstance(file, str)
                    and isinstance(bsx, str)
                    and os.path.realpath(file) == path
                ):
                    lens(blok.get("call_line"), from_fs_path(bsx) or "", 0, None)
            for action in report.get("actions") or ():
                file = action.get("file")
                if isinstance(file, str) and os.path.realpath(file) == path:
                    line = action.get("line")
                    lens(line, here, (line or 1) - 1, str(action.get("interface")))
        return lenses

    def follow_task(self, connection: Connection, task: str) -> None:
        """Tell the client what ``task`` reports, until it ends or the connection goes away."""

        def told(events: list[dict[str, Any]], done: bool) -> None:
            self.protocol.notify(TASK, {"task": task, "events": events, "done": done})

        async def follow() -> None:
            try:
                await connection.follow(task, told)
            except asyncio.CancelledError:
                raise
            except Exception as error:  # noqa: BLE001 - the page says it lost track, the task goes on
                self.protocol.notify(
                    TASK,
                    {
                        "task": task,
                        "events": [],
                        "done": True,
                        "error": str(error) or type(error).__name__,
                    },
                )

        asyncio.ensure_future(follow())

    def about_protocols(
        self, path: str, text: str
    ) -> list[tuple[tuple[int, int], dict[str, Any], Availability]]:
        """The protocols declared in the file at real ``path``, where each is now and what was said."""
        found: list[tuple[tuple[int, int], dict[str, Any], Availability]] = []
        for state in self.checks.values():
            for protocol in declared_protocols(state.last_good or {}):
                file, answer = (
                    protocol.get("file"),
                    state.availability.get(protocol["name"]),
                )
                if (
                    not isinstance(file, str)
                    or answer is None
                    or os.path.realpath(file) != path
                ):
                    continue
                span = class_span(text, protocol["name"])
                if span is not None:
                    found.append((span, dict(protocol), answer))
        return found

    def schedule_check(self, uri: str) -> None:
        key = self.check_key(uri)
        if key is not None:
            asyncio.ensure_future(self.run_check(key))

    def check_if_new(self, uri: str) -> None:
        key = self.check_key(uri)
        if key is not None and self.settings.check_on_save and key not in self.checks:
            self.checks[key] = (
                CheckState()
            )  # now, so a second open of the same app does not check it twice
            asyncio.ensure_future(self.run_check(key))

    def catalogs_changed(self) -> None:
        """The catalogs the checks pull changed: what was found against the old set goes."""
        for key in list(self.checks):
            state = self.checks.pop(key)
            state.generation += 1
            if state.process is not None and state.process.returncode is None:
                state.process.kill()
        for uri in list(self.workspace.text_documents):
            self.check_if_new(uri)
            self.refresh(uri)

    def target_changed(self, before: str | None) -> None:
        """Another app was chosen: what the old choice found goes, and the open files check the new one."""
        for key in [key for key in self.checks if key.target == before]:
            state = self.checks.pop(key)
            state.generation += 1
            if state.process is not None and state.process.returncode is None:
                state.process.kill()
        for uri in list(self.workspace.text_documents):
            self.check_if_new(uri)
            self.refresh(uri)

    # -- publishing

    def diagnostic(
        self,
        document: TextDocument,
        span: Span,
        level: str,
        code: str | None,
        message: str,
        hint: str | None,
        source: str,
    ) -> types.Diagnostic:
        return types.Diagnostic(
            range=types.Range(
                start=document.client_position_at_offset(span[0]),
                end=document.client_position_at_offset(span[1]),
            ),
            severity=_SEVERITY.get(level, types.DiagnosticSeverity.Information),
            code=code,
            source=source,
            message=f"{message}\n{hint}" if hint else message,
        )

    def bsx_summaries(
        self, document: TextDocument, path: str, text: str, report: dict[str, Any]
    ) -> list[types.Diagnostic]:
        """On each ``app.blok(..., Path(...))`` call of the file at ``path``: what the check found in
        that ``.bsx`` file, each finding linked where it is."""
        summaries: list[types.Diagnostic] = []
        lines = text.splitlines(keepends=True)
        for blok in report.get("bloks", []):
            bsx, file, line = (
                blok.get("bsx_file"),
                blok.get("file"),
                blok.get("call_line"),
            )
            if not (
                isinstance(bsx, str) and isinstance(file, str) and isinstance(line, int)
            ):
                continue
            if os.path.realpath(file) != path or not 1 <= line <= len(lines):
                continue
            bsx_path = os.path.realpath(bsx)
            found = [
                f
                for f in report.get("diagnostics", [])
                if bsx_file_of(f, report) == bsx_path
            ]
            if not found:
                continue
            levels = [f.get("level", "warning") for f in found]
            counts = ", ".join(
                f"{n} {level}{'' if n == 1 else 's'}"
                for level in ("error", "warning", "info")
                if (n := levels.count(level))
            )
            worst = next((lvl for lvl in ("error", "warning") if lvl in levels), "info")
            start = sum(len(text_line) for text_line in lines[: line - 1])
            span = (start, start + len(lines[line - 1].rstrip("\r\n")))
            diagnostic = self.diagnostic(
                document,
                span,
                worst,
                "blok.bsx_file",
                f"{os.path.basename(bsx_path)}: {counts or 'findings'}",
                "Each one is listed below, and shown in the file.",
                CHECK_SOURCE,
            )
            diagnostic.related_information = self.related_in(bsx_path, found)
            summaries.append(diagnostic)
        return summaries

    def related_in(
        self, bsx_path: str, found: list[dict[str, Any]]
    ) -> list[types.DiagnosticRelatedInformation]:
        """Each finding, where it is in the ``.bsx`` file (its start when it cannot be placed)."""
        uri = from_fs_path(bsx_path) or bsx_path
        document = self.workspace.get_text_document(uri)
        try:
            literals = literals_of(bsx_path, document.source)
        except OSError:
            literals = []
        related: list[types.DiagnosticRelatedInformation] = []
        for f in found:
            span = place_in_literal(literals[0], f) if literals else None
            start, end = span or (0, 0)
            related.append(
                types.DiagnosticRelatedInformation(
                    location=types.Location(
                        uri=uri,
                        range=types.Range(
                            start=document.client_position_at_offset(start),
                            end=document.client_position_at_offset(end),
                        ),
                    ),
                    message=str(f.get("message", "")),
                )
            )
        return related

    def gate_diagnostic(
        self, document: TextDocument, text: str, finding: Finding
    ) -> types.Diagnostic:
        lines = text.splitlines(keepends=True)

        def offset(line: int, column: int) -> int:
            if not 1 <= line <= len(lines):
                return len(text)
            # ast counts columns in UTF-8 bytes
            chars = len(lines[line - 1].encode()[:column].decode(errors="ignore"))
            return sum(len(text_line) for text_line in lines[: line - 1]) + chars

        start = offset(finding.line, finding.column)
        end = max(offset(finding.end_line, finding.end_column), start + 1)
        return self.diagnostic(
            document,
            (start, end),
            "warning",
            GATE_CODE,
            finding.message,
            'Move it into a function, @app.startup, or under `if __name__ == "__main__":`, '
            "or use the quick fix to check anyway.",
            CHECK_SOURCE,
        )

    def refresh(self, uri: str) -> None:
        """Publish what the checks found in ``uri``, and what its edited bloks say, as it reads now."""
        fs_path = to_fs_path(uri)
        if fs_path is None:
            return
        document = self.workspace.get_text_document(uri)
        try:
            text = document.source
        except OSError:
            text = None
        diagnostics: list[types.Diagnostic] = []
        if text is not None:
            path = os.path.realpath(fs_path)
            literals = literals_of(path, text)
            told: set[tuple[str | None, Span]] = set()
            checked: set[str] = set()
            for state in self.checks.values():
                for finding in state.gated:
                    if finding.file == path:
                        diagnostics.append(
                            self.gate_diagnostic(document, text, finding)
                        )
                if state.report is None:
                    continue
                bloks = {
                    blok["blok"]: blok["source"]
                    for blok in state.report.get("bloks", [])
                    if "source" in blok
                }
                checked.update(bloks.values())
                for found in state.report.get("diagnostics", []):
                    bsx_file = bsx_file_of(found, state.report)
                    if is_bsx(path):
                        if bsx_file != path:
                            continue
                        checked_as = bloks.get(found.get("blok", ""))
                        if checked_as is not None and checked_as != text:
                            continue  # edited since the check
                        span: Span | None = place_in_literal(literals[0], found)
                    else:
                        file = found.get("file")
                        if bsx_file or not file or os.path.realpath(file) != path:
                            continue
                        span = place(
                            found,
                            text,
                            literals,
                            bloks,
                            (state.located or {}).get(path, ()),
                        )
                    if span is None:
                        continue
                    told.add((found.get("code"), span))
                    diagnostics.append(
                        self.diagnostic(
                            document,
                            span,
                            found.get("level", "warning"),
                            found.get("code"),
                            found["message"],
                            found.get("hint"),
                            CHECK_SOURCE,
                        )
                    )
                if not is_bsx(path):
                    diagnostics.extend(
                        self.bsx_summaries(document, path, text, state.report)
                    )
            if self.is_open(uri):
                if self.settings.warn_on_fstrings and not is_bsx(path):
                    for span in generated_bloks(text):
                        diagnostics.append(
                            self.diagnostic(
                                document,
                                span,
                                "warning",
                                "blok.generated",
                                _GENERATED,
                                _GENERATED_HINT,
                                LIVE_SOURCE,
                            )
                        )
                for index, literal in enumerate(literals):
                    if literal.value in checked:
                        continue  # as the check saw it: the check has said it
                    known = self.scope_of(path, literals, index)
                    if known is None and is_bsx(path):
                        continue  # no app reads it: the editor checks it on its own
                    try:
                        live = live_findings(
                            literal, known[1] if known is not None else None
                        )
                    except Exception:
                        # What the check found is published whatever the live layer does.
                        logger.exception("The live check of a blok in %s failed", path)
                        continue
                    for finding in live:
                        if (finding.code, finding.span) in told:
                            continue
                        diagnostics.append(
                            self.diagnostic(
                                document,
                                finding.span,
                                finding.level,
                                finding.code,
                                finding.message,
                                finding.hint,
                                LIVE_SOURCE,
                            )
                        )
            for span, protocol, answer in (
                () if is_bsx(path) else self.about_protocols(path, text)
            ):
                said = problem(protocol["dependency"], answer)
                if said is not None:
                    diagnostics.append(
                        self.diagnostic(
                            document,
                            span,
                            said[0],
                            "rekuest.dependency",
                            said[1],
                            None,
                            REKUEST_SOURCE,
                        )
                    )
        if not diagnostics and unquote(uri) not in self.published:
            return
        self.text_document_publish_diagnostics(
            types.PublishDiagnosticsParams(uri=uri, diagnostics=diagnostics)
        )
        if diagnostics:
            self.published[unquote(uri)] = uri
        else:
            self.published.pop(unquote(uri), None)

    def refresh_all(self) -> None:
        """Republish every file a check named, every file told before, and every open one."""
        uris = dict(self.published)
        uris.update(
            {
                unquote(document.uri): document.uri
                for document in self.workspace.text_documents.values()
            }
        )
        for state in self.checks.values():
            for finding in state.gated:
                uri = from_fs_path(finding.file)
                if uri is not None:
                    uris.setdefault(unquote(uri), uri)
            report = state.report or {}
            for found in report.get("diagnostics", []):
                for file in (found.get("file"), bsx_file_of(found, report)):
                    uri = from_fs_path(file) if file else None
                    if uri is not None:
                        uris.setdefault(unquote(uri), uri)
        for uri in uris.values():
            self.refresh(uri)

    def refresh_soon(self, uri: str) -> None:
        """Refresh ``uri`` once typing pauses."""
        pending = self.pending.pop(uri, None)
        if pending is not None:
            pending.cancel()
        self.pending[uri] = asyncio.get_running_loop().call_later(
            _LIVE_DELAY, self.refresh, uri
        )

    # -- regions

    def blok_at(
        self, uri: str, line: int
    ) -> tuple[str, dict[str, Any], dict[str, Any]] | None:
        """The checked blok whose literal holds ``line`` (else the nearest), its record and report."""
        fs_path = to_fs_path(uri)
        if fs_path is None:
            return None
        path = os.path.realpath(fs_path)
        document = self.workspace.get_text_document(uri)
        literals = literals_of(path, document.source)
        if not literals:
            return None

        def distance(literal: BlokLiteral) -> int:
            start = document.client_position_at_offset(literal.start).line
            end = document.client_position_at_offset(literal.end).line
            return (
                0 if start <= line <= end else min(abs(start - line), abs(end - line))
            )

        index = min(range(len(literals)), key=lambda i: distance(literals[i]))
        return self.known_blok(path, literals, index)

    def regions(self, uri: str) -> list[dict[str, object]]:
        """The blok literals of ``uri``, in client positions: where a client may treat text as BSX.

        A literal a check has seen carries its ``blok`` and ``scope`` (``BlokCheckScope``), what
        its references complete against; one no check has seen carries neither.
        """
        document = self.workspace.get_text_document(uri)
        fs_path = to_fs_path(uri)
        path = os.path.realpath(fs_path) if fs_path is not None else None
        literals = (
            literals_of(path, document.source)
            if path is not None
            else blok_literals(document.source)
        )
        found: list[dict[str, object]] = []
        for index, literal in enumerate(literals):
            start = document.client_position_at_offset(literal.start)
            end = document.client_position_at_offset(literal.end)
            region: dict[str, object] = {
                "start": {"line": start.line, "character": start.character},
                "end": {"line": end.line, "character": end.character},
                "value": literal.value,
                "root": literal.root,
                "context": literal.context,
                "kind": literal.kind,
                "exact": literal.exact,
            }
            known = self.scope_of(path, literals, index) if path is not None else None
            if known is not None:
                region["blok"], region["scope"] = known
            found.append(region)
        return found


server = ArkitektLanguageServer()


@server.feature(types.INITIALIZE)
def initialize(ls: ArkitektLanguageServer, params: types.InitializeParams) -> None:
    ls.settings.update(params.initialization_options)


@server.feature(types.INITIALIZED)
async def initialized(
    ls: ArkitektLanguageServer, params: types.InitializedParams
) -> None:
    await ls.connect_as_configured()


@server.feature(types.WORKSPACE_DID_CHANGE_CONFIGURATION)
async def did_change_configuration(
    ls: ArkitektLanguageServer, params: types.DidChangeConfigurationParams
) -> None:
    settings = params.settings
    before = ls.settings.target
    warned = ls.settings.warn_on_fstrings
    catalogs = ls.settings.catalogs
    ls.settings.update(settings.get("arkitekt") if isinstance(settings, dict) else None)
    if ls.settings.target != before:
        ls.target_changed(before)
    if ls.settings.catalogs != catalogs:
        # Another set of catalogs: what could not be had is asked for again, and every app is checked anew.
        forget_unavailable()
        ls.catalogs_changed()
    if ls.settings.warn_on_fstrings != warned:
        ls.refresh_all()
    await ls.connect_as_configured()


@server.feature(types.TEXT_DOCUMENT_DID_OPEN)
async def did_open(
    ls: ArkitektLanguageServer, params: types.DidOpenTextDocumentParams
) -> None:
    uri = params.text_document.uri
    ls.refresh(uri)
    ls.check_if_new(uri)


@server.feature(types.TEXT_DOCUMENT_DID_CHANGE)
async def did_change(
    ls: ArkitektLanguageServer, params: types.DidChangeTextDocumentParams
) -> None:
    ls.refresh_soon(params.text_document.uri)


@server.feature(types.TEXT_DOCUMENT_DID_SAVE)
async def did_save(
    ls: ArkitektLanguageServer, params: types.DidSaveTextDocumentParams
) -> None:
    ls.refresh(params.text_document.uri)
    if ls.settings.check_on_save:
        ls.schedule_check(params.text_document.uri)


@server.feature(types.TEXT_DOCUMENT_DID_CLOSE)
def did_close(
    ls: ArkitektLanguageServer, params: types.DidCloseTextDocumentParams
) -> None:
    ls.refresh(params.text_document.uri)


@server.feature(types.TEXT_DOCUMENT_CODE_LENS)
def code_lens(
    ls: ArkitektLanguageServer, params: types.CodeLensParams
) -> list[types.CodeLens]:
    """Above each protocol, how many agents would satisfy it (connected only), and the Orkestrator links."""
    uri = params.text_document.uri
    fs_path = to_fs_path(uri)
    if fs_path is None or is_bsx(fs_path):
        return []
    document = ls.workspace.get_text_document(uri)
    # Found on click, so shown connected or not: the click offers to connect.
    lenses = ls.orkestrator_lenses(os.path.realpath(fs_path), document)
    if ls.connection is None:
        return lenses
    for span, _, answer in ls.about_protocols(
        os.path.realpath(fs_path), document.source
    ):
        at = document.client_position_at_offset(span[0])
        lenses.append(
            types.CodeLens(
                range=types.Range(start=at, end=at),
                command=types.Command(
                    title=lens_title(answer), command="arkitekt.rekuest.refresh"
                ),
            )
        )
    lenses.extend(ls.action_lenses(os.path.realpath(fs_path), document))
    if ls.settings.client_picks_dependencies and ls.connection.connected:
        for match in DECLARES_APP.finditer(document.source):
            at = document.client_position_at_offset(match.start())
            lenses.append(
                types.CodeLens(
                    range=types.Range(start=at, end=at),
                    command=types.Command(
                        title="$(add) Add a dependency",
                        command="arkitekt.addDependency",
                    ),
                )
            )
    return lenses


TRUST = "arkitekt.lsp.trustTopLevel"


@server.feature(
    types.TEXT_DOCUMENT_CODE_ACTION,
    types.CodeActionOptions(code_action_kinds=[types.CodeActionKind.QuickFix]),
)
def code_action(
    ls: ArkitektLanguageServer, params: types.CodeActionParams
) -> list[types.CodeAction]:
    """Check anyway, above what the gate held back."""
    held = [d for d in params.context.diagnostics if d.code == GATE_CODE]
    if not held:
        return []
    return [
        types.CodeAction(
            title="Check anyway: let the check run this file's top-level code",
            kind=types.CodeActionKind.QuickFix,
            diagnostics=held,
            command=types.Command(
                title="Check anyway",
                command=TRUST,
                arguments=[params.text_document.uri],
            ),
        )
    ]


@server.command(TRUST)
async def trust_top_level(ls: ArkitektLanguageServer, uri: str) -> None:
    """Trust what the gate found in ``uri`` as it reads now, and check the apps it held back."""
    fs_path = to_fs_path(uri)
    if fs_path is None:
        return
    for key in ls.trust(os.path.realpath(fs_path)):  # noqa: ASYNC240 - one local path
        await ls.run_check(key)


@server.feature(types.TEXT_DOCUMENT_HOVER)
async def hover(
    ls: ArkitektLanguageServer, params: types.HoverParams
) -> types.Hover | None:
    """On a blok's ``self.…``: what it names. On a protocol's name or a ``deps.<key>``: the agents that would satisfy it."""
    found = ls.self_reference(params.text_document.uri, params.position)
    if found is not None:
        return types.Hover(
            contents=types.MarkupContent(
                kind=types.MarkupKind.Markdown, value=found[1]
            ),
            range=found[2],
        )
    connection = ls.connection
    fs_path = to_fs_path(params.text_document.uri)
    if connection is None or fs_path is None:
        return None
    document = ls.workspace.get_text_document(params.text_document.uri)
    offset = document.offset_at_position(params.position)
    path = os.path.realpath(fs_path)  # noqa: ASYNC240 -- resolving the open document's local path
    for span, protocol, answer in (
        () if is_bsx(path) else ls.about_protocols(path, document.source)
    ):
        if span[0] <= offset <= span[1]:
            return types.Hover(
                contents=types.MarkupContent(
                    kind=types.MarkupKind.Markdown,
                    value=hover_markdown(protocol["name"], answer),
                )
            )
    literals = literals_of(path, document.source)
    for index, literal in enumerate(literals):
        inside = literal.to_value(offset)
        key = dependency_key_at(literal.value, inside) if inside is not None else None
        known = ls.scope_of(path, literals, index) if key is not None else None
        if known is None:
            continue
        dependency = next(
            (d for d in known[1].get("dependencies") or () if d.get("key") == key), None
        )
        answer = (
            await connection.availability(dependency)
            if dependency is not None
            else None
        )
        if answer is not None:
            return types.Hover(
                contents=types.MarkupContent(
                    kind=types.MarkupKind.Markdown,
                    value=hover_markdown(f"deps.{key}", answer),
                )
            )
    return None


@server.feature(types.TEXT_DOCUMENT_DEFINITION)
def definition(
    ls: ArkitektLanguageServer, params: types.DefinitionParams
) -> types.Location | None:
    """A blok's ``self.<state>``, ``self.<state>.<field>``, ``self.<action>``: the Python that declares it."""
    found = ls.self_reference(params.text_document.uri, params.position)
    return found[0] if found is not None else None


@server.feature(REKUEST_REFRESH)
async def rekuest_refresh(ls: ArkitektLanguageServer, params: Any) -> None:  # noqa: ANN401 - a custom notification
    """Ask the server again instead of waiting for the answers to age."""
    if ls.connection is None:
        return
    ls.connection.forget()
    for state in ls.checks.values():
        await ls.ask_about(state)


@server.feature(APPS)
async def apps(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    """The apps of the workspace and the current choice, read rather than imported."""
    return {
        "apps": await asyncio.to_thread(find_apps, ls.folders()),
        "target": ls.settings.target,
    }


@server.feature(CATALOG)
async def catalog(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    """A published catalog and those it extends, as published (JSON texts, the nearest the base first).

    Only an address is pulled, over https, capped in size and time, and read as data. ``refresh``
    pulls it again instead of using the kept copy.
    """
    identifier = getattr(params, "id", None)
    if not isinstance(identifier, str):
        return {"id": None, "catalogs": [], "error": "No catalog was named."}
    try:
        texts = await asyncio.to_thread(
            published_catalogs,
            identifier,
            refresh=getattr(params, "refresh", False) is True,
        )
    except CatalogUnavailable as error:
        return {"id": identifier, "catalogs": [], "error": str(error)}
    return {"id": identifier, "catalogs": texts, "error": None}


@server.feature(REKUEST_OFFERS)
async def rekuest_offers(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    """The agents and what each offers, each already worded for a picker."""
    connection = ls.connection
    offers = await connection.offers() if connection is not None else None
    if offers is None:
        return {"error": "Not logged in, or the server did not answer."}
    ls.offers = offers
    uri = getattr(params, "uri", None)
    taken = class_names(ls.workspace.get_text_document(uri).source) if uri else []
    known = ls.structures_known_to(uri) if uri else {}
    return {
        "agents": [
            {
                "id": offer["id"],
                "name": offer["name"],
                "connected": offer["connected"],
                "app": offer["app"],
                "version": offer["version"],
                "className": class_name_for(offer["app"], taken),
                "actions": [
                    {
                        "key": a["key"],
                        "name": a.get("name"),
                        "signature": signature(a, known),
                        "missing": action_missing(a, known),
                    }
                    for a in offer["actions"]
                ],
                "states": [
                    {"key": s["key"], "missing": state_missing(s, known)}
                    for s in offer["states"]
                ],
            }
            for offer in offers.values()
        ]
    }


@server.feature(REKUEST_DECLARE)
async def rekuest_declare(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    """Write the dependency into the file, as an edit the editor applies: undoable like any other."""
    offer = ls.offers.get(str(params.agent))
    if offer is None:
        return {"error": "That agent is gone: pick it again."}
    picked_actions, picked_states = set(params.actions or ()), set(params.states or ())
    source = ls.workspace.get_text_document(params.uri).source
    try:
        written = write_dependency(
            source,
            app=offer["app"],
            class_name=params.className,
            actions=[a for a in offer["actions"] if a["key"] in picked_actions],
            states=[s for s in offer["states"] if s["key"] in picked_states],
            known=ls.structures_known_to(params.uri),
        )
        line = import_line(source)
    except CannotDeclare as error:
        return {"error": str(error)}
    at_end = written.line >= len(source.splitlines()) and not source.endswith("\n")
    place = types.Position(line=written.line, character=0)
    edits = [
        types.TextEdit(
            range=types.Range(start=place, end=place),
            new_text=("\n" if at_end else "") + written.source,
        )
    ]
    if written.imports:
        at = types.Position(line=line, character=0)
        edits.insert(
            0,
            types.TextEdit(
                range=types.Range(start=at, end=at),
                new_text="\n".join(written.imports) + "\n",
            ),
        )
    answer = await ls.workspace_apply_edit_async(
        types.ApplyWorkspaceEditParams(
            edit=types.WorkspaceEdit(changes={params.uri: edits}),
            label="Add a dependency",
        )
    )
    if not answer.applied:
        return {"error": answer.failure_reason or "The editor did not apply the edit."}
    return {"line": written.class_line}


@server.feature(REKUEST_LOGIN)
async def rekuest_login(ls: ArkitektLanguageServer, params: Any) -> None:  # noqa: ANN401 - a custom notification
    await ls.log_in(getattr(params, "url", None))


@server.feature(REKUEST_LOGOUT)
async def rekuest_logout(ls: ArkitektLanguageServer, params: Any) -> dict[str, bool]:  # noqa: ANN401 - a custom request
    return {"forgotten": await ls.log_out()}


@server.feature(REKUEST_REAUTH)
async def rekuest_reauth(ls: ArkitektLanguageServer, params: Any) -> None:  # noqa: ANN401 - a custom notification
    await ls.reauthenticate(getattr(params, "url", None))


@server.feature(REKUEST_FORGET)
async def rekuest_forget(ls: ArkitektLanguageServer, params: Any) -> dict[str, int]:  # noqa: ANN401 - a custom request
    return {"deleted": await ls.forget_sessions()}


# Arguments and variables travel as JSON text: pygls turns a custom request's params into objects by
# their keys, and these keys are an app's own (`class`, `_x`), not names it can make attributes of.


def _answer_of(error: Exception) -> dict[str, Any]:
    """A failed panel request as the panel shows it: never a protocol error, the page has to say why."""
    if isinstance(error, ActionsUnavailable):
        return {"error": str(error)}
    return {
        "error": f"{type(error).__name__}: {error}"
        if str(error)
        else type(error).__name__
    }


def _connection_for_actions(ls: ArkitektLanguageServer) -> Connection:
    connection = ls.connection
    if connection is None or not connection.connected or not connection.actions:
        raise ActionsUnavailable(
            "Actions are off: set arkitekt.server.actions and connect to the server."
        )
    return connection


@server.feature(QUERY)
async def query(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    try:
        data = await _connection_for_actions(ls).query(
            params.service, params.document, json.loads(params.variablesJson)
        )
    except Exception as error:  # noqa: BLE001 - the page says what went wrong
        return _answer_of(error)
    return {"data": data}


@server.feature(ACTION)
async def action(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    try:
        return {"action": await _connection_for_actions(ls).action(params.hash)}
    except Exception as error:  # noqa: BLE001 - the page says what went wrong
        return _answer_of(error)


@server.feature(CALL)
async def call(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    try:
        connection = _connection_for_actions(ls)
        task = await connection.call(
            params.hash,
            json.loads(params.argsJson),
            str(uuid.uuid4()),
            getattr(params, "implementation", None),
            json.loads(getattr(params, "dependenciesJson", None) or "[]"),
        )
    except Exception as error:  # noqa: BLE001 - the page says what went wrong
        return _answer_of(error)
    ls.follow_task(connection, str(task["id"]))
    return {"task": str(task["id"])}


@server.feature(CANCEL)
async def cancel(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    try:
        await _connection_for_actions(ls).cancel(params.task)
    except Exception as error:  # noqa: BLE001 - the page says what went wrong
        return _answer_of(error)
    return {"cancelled": True}


@server.feature(LIVE)
async def live_blok(ls: ArkitektLanguageServer, params: Any) -> dict[str, Any]:  # noqa: ANN401 - a custom request
    interface = getattr(params, "interface", None)
    if interface:
        report = next(
            (
                state.last_good
                for state in ls.checks.values()
                if state.last_good
                and any(
                    a.get("interface") == interface
                    for a in state.last_good.get("actions") or ()
                )
            ),
            None,
        )
        if report is None:
            return {"error": "No check has named this action yet: save the file."}
        key = f"{interface}:"
    else:
        found = ls.blok_at(params.textDocument.uri, params.line)
        if found is None:
            return {"error": "No check has named this blok yet: save the file."}
        key, _, report = found
    identifier = (report.get("app") or {}).get("identifier")
    if not isinstance(identifier, str):
        return {"error": "The check did not name the app this blok belongs to."}
    connection = ls.connection
    if connection is None or not connection.connected:
        return {"error": "Not connected to a server.", "connect": True}
    target = live_target(key, report)
    try:
        targets = await connection.live(identifier, target)
    except Exception as error:  # noqa: BLE001 - the editor says what went wrong
        return _answer_of(error)
    return {"blok": key, "kind": target.kind, "app": identifier, "targets": targets}


@server.feature(REGIONS)
def regions(ls: ArkitektLanguageServer, params: Any) -> dict[str, object]:  # noqa: ANN401 - a custom request
    return {"regions": ls.regions(params.textDocument.uri)}


@server.feature(CHECK)
async def check(ls: ArkitektLanguageServer, params: Any) -> None:  # noqa: ANN401 - a custom notification
    uri = getattr(getattr(params, "textDocument", None), "uri", None)
    key = ls.check_key(uri) if uri else None
    if key is None:
        ls.window_show_message(
            types.ShowMessageParams(
                type=types.MessageType.Info,
                message="This file belongs to no app arkitekt check knows of.",
            )
        )
        return
    await ls.run_check(key)


def main() -> None:
    """``arkitekt-lsp``: serve over stdio, the way an editor starts a language server."""
    parser = argparse.ArgumentParser(
        prog="arkitekt-lsp",
        description="The Arkitekt language server: arkitekt check, in the BSX of every blok.",
    )
    parser.add_argument(
        "--stdio", action="store_true", help="Serve over stdin/stdout (the default)."
    )
    parser.add_argument(
        "--version", action="version", version=f"arkitekt-lsp {__version__}"
    )
    parser.add_argument(
        "--connect",
        action="store_true",
        help="Also ask rekuest, read-only, who would satisfy each dependency the app declares. Off by default: "
        "the server then talks to nothing.",
    )
    parser.add_argument(
        "--server",
        default=None,
        metavar="URL",
        help=f"The coordination server to connect to; implies --connect (default: {DEFAULT_URL}). "
        "Either flag overrides what the editor configures.",
    )
    parser.add_argument(
        "--mesh",
        choices=MESH_MODES,
        default=None,
        help="How the connection reaches services only on the deployment's mesh: auto (the default: "
        "the mesh when the deployment has one), on (always run a mesh node) or off. Overrides what "
        "the editor configures.",
    )
    args = parser.parse_args()
    if args.mesh:
        server.settings.mesh = args.mesh
        server.settings.mesh_from_flags = True
    server.settings.connect = args.connect or bool(args.server)
    server.settings.server_from_flags = server.settings.connect
    if args.server:
        server.settings.server_url = args.server
    logging.basicConfig(level=logging.INFO, stream=sys.stderr)
    server.start_io()


__all__ = [
    "ArkitektLanguageServer",
    "CheckKey",
    "Settings",
    "main",
    "project_root",
    "server",
]
