"""Sources over the platform's toolkits.

Five types. ``uploaded_files``: one project bucket (``questionnaire-<project_id>-src-<source_id>``)
plus one ``artifact`` toolkit the app creates and owns, indexed into ``qsrc<source_id>``. Sync =
``index_data`` (async) → poll ``index_meta`` → fill ``catalog_item`` from the bucket
listing → write ``source_sync``. ``sharepoint``, ``confluence`` and ``jira``: the app creates one
toolkit of that type with a credential reference, lists the files (``get_files_list``), pages
(``execute_generic_confluence``) or issues (``search_using_jql``) into ``catalog_item`` and
then runs ``index_data``. A ``confluence`` or ``jira`` rebuild removes the source's index
(``remove_index``) before that, so each index holds the current list only; searches find
nothing from the source until the new index is ready; the rebuild is refused while a run that has
not ended uses the source. ``other_toolkit``: reads the index of a
toolkit the user already has; it never creates a toolkit, never indexes and stores no
credential.

The platform expands the pgvector reference itself before dispatching the task
(``elitea_core/rpc/application.py`` test_toolkit_tool_sio), so the toolkit config sent here
carries only the stored settings, never a connection string.

Every sync after the first looks for changes before it indexes. A SharePoint, Confluence or Jira
source asks the toolkit tool ``check_for_changes`` (it compares the source listing with the stored
index); an uploaded files source compares the bucket listing with ``catalog_item`` by name and
version. The answer is the decision: ``up_to_date`` (nothing is indexed, the catalog and the item
list are still written), ``add_only``, or ``clean_reindex``. A first sync, a clean request, an index
that is not found and a source without a usable index skip the check and rebuild. A check that cannot
run raises ``ChangeCheckFailed`` for a run, which keeps its index, and takes the old path for "Sync now".
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import logging
import re
import unicodedata
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any
from urllib.parse import parse_qs, urlparse

from sqlalchemy import distinct, func, insert, literal, or_, select, update
from sqlalchemy.orm import Session, object_session

from ..db.base import as_utc, utcnow
from ..db.models import (
    MAP_DONE,
    MAP_DUE,
    MAP_UNCHANGED,
    CatalogItem,
    CatalogRelation,
    Run,
    Source,
    SourceSync,
    SourceSyncItem,
    Topic,
)
from ..db.scoped import new_scoped, scoped_query, scoped_select
from ..export.xlsx import safe_link
from ..platform.client import IndexMeta, ToolInvocation, normalize_bucket_name
from ..platform.errors import (
    BudgetExceeded,
    CredentialExpired,
    NotFound,
    PlatformError,
    PlatformTimeout,
)
from ..runs import lifecycle
from ..runs.settings_store import effective_settings
from .map_topics import TopicCost, clean_text, prompt_version

log = logging.getLogger(__name__)

SOURCE_TYPE_UPLOADED_FILES = "uploaded_files"
SOURCE_TYPE_SHAREPOINT = "sharepoint"
SOURCE_TYPE_CONFLUENCE = "confluence"
SOURCE_TYPE_JIRA = "jira"
SOURCE_TYPE_OTHER_TOOLKIT = "other_toolkit"
TOOLKIT_TYPE = "artifact"
# The toolkit the app creates for a source; an other_toolkit source has none of its own.
TOOLKIT_TYPE_BY_SOURCE = {SOURCE_TYPE_UPLOADED_FILES: TOOLKIT_TYPE, SOURCE_TYPE_SHAREPOINT: "sharepoint",
                          SOURCE_TYPE_CONFLUENCE: "confluence", SOURCE_TYPE_JIRA: "jira"}
# The listed types: the app lists their items into the catalog, and each reads one stored credential of this type.
CREDENTIAL_TYPE_BY_SOURCE = {SOURCE_TYPE_SHAREPOINT: "sharepoint", SOURCE_TYPE_CONFLUENCE: "confluence",
                             SOURCE_TYPE_JIRA: "jira"}
LISTED_TYPES = frozenset(CREDENTIAL_TYPE_BY_SOURCE)
TYPE_NAMES = {SOURCE_TYPE_SHAREPOINT: "SharePoint", SOURCE_TYPE_CONFLUENCE: "Confluence", SOURCE_TYPE_JIRA: "Jira"}
# What one catalog row of a source is; every other type lists files.
ITEM_KINDS = {SOURCE_TYPE_CONFLUENCE: "page", SOURCE_TYPE_JIRA: "issue"}
APP_TOOLKIT_PREFIX = "questionnaire-src-"
MAX_SETTING = 1024            # site URL, site path, path, library
MAX_CREDENTIAL_TITLE = 255
MAX_ID = 2**31 - 1
MAX_INDEX_COLUMN = 64         # source.index_name
MAX_CATALOG_QUERY = 200
MAX_CATEGORIES = 200
TOOLKIT_PAGE_SIZE = 100
MAX_TOOLKIT_PAGES = 20        # 2000 toolkits; a project with more shows the first ones
SHAREPOINT_LIMIT_FILES = 5000   # the SDK default is 1000; a source can hold more items
LISTING_LOCK = dt.timedelta(minutes=15)
SHAREPOINT_SETTINGS = ("site_url", "site_path", "path", "library", "category_field")
MAX_CATEGORY_FIELD = 64
MAX_CATEGORY_VALUE = 255      # the catalog category filter limit (validate_catalog_query)
# The plugin builds "<column>=category" from this name, so "=", "*" and "," must never pass.
_CATEGORY_FIELD = re.compile(r"^[A-Za-z0-9 _.-]{1,64}$")
# Types the indexers read (the loader maps of the SDK): the first group is what people
# usually mean by documents, the second is offered under "More file types".
SHAREPOINT_DOCUMENT_TYPES = (".pdf", ".docx", ".pptx", ".xlsx", ".xls", ".txt", ".md", ".mdx", ".csv", ".json", ".jsonl",
                             ".htm", ".html", ".xml", ".yml", ".yaml", ".eml", ".msg")
SHAREPOINT_MORE_TYPES = (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".svg",
                         ".py", ".js", ".ts", ".java", ".cpp", ".c", ".h", ".hpp", ".cs", ".rb", ".go", ".php", ".swift",
                         ".kt", ".rs", ".m", ".scala", ".pl", ".sh", ".bat", ".lua", ".r", ".pas", ".asm", ".dart",
                         ".groovy", ".sql", ".jsx", ".tsx", ".mjs", ".cjs", ".hs", ".bash", ".zsh", ".pm", ".toml",
                         ".ini", ".cfg", ".conf", ".env")
SHAREPOINT_FILE_TYPES = frozenset((*SHAREPOINT_DOCUMENT_TYPES, *SHAREPOINT_MORE_TYPES))
# Marker in ``source.scope``: the next sync must clear the index, because the scope changed.
CLEAN_NEXT_SYNC = "clean_next_sync"
STOPPED_SYNC_MESSAGE = "the sync stopped before it finished"
CAPPED_MESSAGE = "the listing stopped at 5000 files; narrow the folder or library"
# lean: one fixed cap, sent explicitly; make it a source setting when a project needs more than this.
ATLASSIAN_LIMIT_ITEMS = 1000
CAPPED_MESSAGES = {
    SOURCE_TYPE_SHAREPOINT: CAPPED_MESSAGE,
    SOURCE_TYPE_CONFLUENCE: f"the listing stopped at {ATLASSIAN_LIMIT_ITEMS} pages; narrow the space or pages",
    SOURCE_TYPE_JIRA: f"the listing stopped at {ATLASSIAN_LIMIT_ITEMS} issues; narrow the JQL filter",
}
EMPTY_MESSAGES = {
    SOURCE_TYPE_SHAREPOINT: "the SharePoint location has no files to index",
    SOURCE_TYPE_CONFLUENCE: "the Confluence selection has no pages to index",
    SOURCE_TYPE_JIRA: "the Jira project and filter have no issues to index",
}
CONFLUENCE_SEARCH_URL = "rest/api/content/search"
CONFLUENCE_PAGE_SIZE = 100
_HTTP_STATUS = re.compile(r"-> (\d{3})")
MAX_SPACE_KEY = 128
# A personal space is "~" and the user name; neither form may hold a quote, a space or a backslash.
_SPACE_KEY = re.compile(r"[A-Za-z0-9_-]+|~[A-Za-z0-9_.@-]+")
MAX_PAGE_IDS = 50
_PAGE_ID = re.compile(r"[0-9]{1,20}")
_PROJECT_KEY = re.compile(r"[A-Z][A-Z0-9_]{1,49}")
MAX_JQL = 1000
_ORDER_BY = re.compile(r"\border\s+by\b", re.IGNORECASE)
# Sovereign clouds and custom domains come from the setting ``sharepoint_extra_hosts``.
SHAREPOINT_DOMAINS = ("sharepoint.com",)
# Fields a client may send in ``settings`` per source type.
SETTING_FIELDS = {
    SOURCE_TYPE_UPLOADED_FILES: frozenset(),
    SOURCE_TYPE_SHAREPOINT: frozenset((*SHAREPOINT_SETTINGS, "credential", "file_types")),
    SOURCE_TYPE_CONFLUENCE: frozenset(("space_key", "page_ids", "include_children", "credential")),
    SOURCE_TYPE_JIRA: frozenset(("project_key", "jql", "credential")),
    SOURCE_TYPE_OTHER_TOOLKIT: frozenset(("toolkit_id", "index_name")),
}
# A change of one of these means old chunks may belong to items that are no longer in scope.
SCOPE_KEYS = {
    SOURCE_TYPE_SHAREPOINT: frozenset(("site_url", "site_path", "path", "library", "file_types", "credential")),
    SOURCE_TYPE_CONFLUENCE: SETTING_FIELDS[SOURCE_TYPE_CONFLUENCE],
    SOURCE_TYPE_JIRA: SETTING_FIELDS[SOURCE_TYPE_JIRA],
}
JIRA_MAP_FIELDS = "parent,components"
MAX_LISTING_LINKS = 50         # links and components of one listing row that the catalog keeps
_JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]*-\d+$")
UNSUPPORTED_TYPE = "this source type is not supported"
STATUS_SETTINGS_CHANGED = "settings_changed"
SIGN_IN_HINT = "sign in to this credential in ELITEA, then sync again"
NOT_OFFERED_CREDENTIAL = "this credential is not available; pick a project or shared {} credential"
MAX_INDEX_NAME = 32           # SDK index_params: index_name ≤ 32 characters
MAX_SOURCE_NAME = 255
MAX_FILE_NAME = 255
ALLOWED_EXTENSIONS = frozenset({".pdf", ".docx", ".txt", ".md", ".xlsx", ".csv", ".pptx", ".json"})
SYNC_STATE_IDLE, SYNC_STATE_INDEXING, SYNC_STATE_ERROR = "idle", "indexing", "error"
INDEX_OK_STATUSES = ("ok", "partial")   # the stored index still answers; a sync that never started leaves it alone
# The index may be gone, half built or hold items that left the source: such a source is rebuilt with no check.
# ``settings_changed`` keeps its index, so the check compares it with the listing.
INDEX_UNUSABLE_STATUSES = ("new", "error")
DECISION_CLEAN, DECISION_ADD_ONLY, DECISION_UP_TO_DATE = "clean_reindex", "add_only", "up_to_date"
# ``in_use`` and ``check_failed`` are decisions of a run snapshot only: no sync row holds them.
DECISION_IN_USE, DECISION_CHECK_FAILED, DECISION_TOOLKIT_INDEX = "in_use", "check_failed", "toolkit_index"
# Run snapshot decisions of a source that failed to sync: ``sync_failed`` waits for the user's choice, then becomes
# ``last_index`` (the run answers from the old index) or ``left_out`` (the run never searches the source).
DECISION_SYNC_FAILED, DECISION_LAST_INDEX, DECISION_LEFT_OUT = "sync_failed", "last_index", "left_out"
TRIGGER_RUN, TRIGGER_MANUAL = "run", "manual"
CHECK_TOOL = "check_for_changes"
CHECK_SCHEMA_VERSION = 1
MAX_CHECK_WARNINGS = 5
MAX_CHECK_TEXT = 300
# The status of the toolkit report, and the decision each one gives; ``incomplete`` is a failed check.
CHECK_DECISIONS = {"up_to_date": DECISION_UP_TO_DATE, "add_only": DECISION_ADD_ONLY, "needs_clean_reindex": DECISION_CLEAN}
_SAFE_FILE = re.compile(r"^[^/\\\x00-\x1f]{1,255}$")


class SourceError(ValueError):
    """A user-facing problem with a source (bad input, wrong state)."""


class SyncRunning(SourceError):
    """The source is busy with a sync, or a run uses it; the API answers 409 instead of 400."""


class SourceInUse(SyncRunning):
    """A run start found another open run that searches this source's index; the run reuses the index."""


class ChangeCheckFailed(SourceError):
    """A run start could not tell whether the source changed; the claim is freed and the index is untouched."""


def bucket_name(project_id: int, source_id: int) -> str:
    return normalize_bucket_name(f"questionnaire-{project_id}-src-{source_id}")


def index_name(source_id: int) -> str:
    name = f"qsrc{source_id}"
    if len(name) > MAX_INDEX_NAME:
        raise SourceError("index name too long")
    return name


def validate_file_name(name: str) -> str:
    if not isinstance(name, str) or not _SAFE_FILE.match(name) or name in (".", ".."):
        raise SourceError("file name must be a plain name without path separators")
    dot = name.rfind(".")
    ext = name[dot:].lower() if dot != -1 else ""
    if ext not in ALLOWED_EXTENSIONS:
        raise SourceError(f"file type {ext or '(none)'} is not allowed")
    return name


MAX_FILES_PER_REGISTER = 100


def validate_file_register(payload: Any) -> list[str]:
    """Body of ``POST /sources/{id}/files``: ``{"files": [{"name": str, "size"?: int}]}``."""
    if not isinstance(payload, dict) or set(payload) != {"files"} or not isinstance(payload["files"], list):
        raise SourceError('body must be {"files": [{"name": ...}]}')
    if not payload["files"] or len(payload["files"]) > MAX_FILES_PER_REGISTER:
        raise SourceError(f"register between 1 and {MAX_FILES_PER_REGISTER} files")
    names = []
    for item in payload["files"]:
        if not isinstance(item, dict) or set(item) - {"name", "size"}:
            raise SourceError("each file is {name, size?}")
        names.append(validate_file_name(item.get("name")))
    return list(dict.fromkeys(names))


MAX_MCP_TOKENS = 8            # one entry per login of the credential; the browser sends the few it holds
MAX_TOKEN_KEY = 512
MAX_ACCESS_TOKEN = 8192


def validate_mcp_tokens(payload: Any) -> dict[str, dict[str, str]]:
    """The browser's OAuth tokens that come with a Sync: ``{"<key>": {"access_token": str}}``.

    Only the access token of each entry is kept. Refusal texts never repeat a token value.
    """
    if payload is None:
        return {}
    if not isinstance(payload, dict) or len(payload) > MAX_MCP_TOKENS:
        raise SourceError(f"mcp_tokens must be an object of at most {MAX_MCP_TOKENS} entries")
    tokens: dict[str, dict[str, str]] = {}
    for key, entry in payload.items():
        token = entry.get("access_token") if isinstance(entry, dict) else None
        if not isinstance(key, str) or not key or len(key) > MAX_TOKEN_KEY:
            raise SourceError("mcp_tokens keys must be non-empty text")
        if not isinstance(token, str) or not token or len(token) > MAX_ACCESS_TOKEN:
            raise SourceError("each mcp_tokens entry needs an access_token text")
        tokens[key] = {"access_token": token}
    return tokens


def _item_kind(source_type: str) -> str:
    return ITEM_KINDS.get(source_type, "file")


def upload_target(project_id: int, source_id: int) -> dict[str, str]:
    """Where the browser uploads source files: the platform artifacts API, same origin as the UI."""
    bucket = bucket_name(project_id, source_id)
    return {"bucket": bucket, "path": f"/api/v2/artifacts/artifacts/default/{project_id}/{bucket}", "field": "file"}


def credential_reference(title: str) -> dict[str, Any]:
    """How a toolkit names a stored credential: by title, never by value (the platform expands it)."""
    return {"elitea_title": title, "private": False}


def _toolkit_settings(source: Source) -> dict[str, Any]:
    """The connection settings a listed source writes into its toolkit; empty for the other types.

    For Confluence and Jira the host, and Server or Cloud, come from the ELITEA credential alone.
    """
    if source.type not in LISTED_TYPES:
        return {}
    credential_key = f"{CREDENTIAL_TYPE_BY_SOURCE[source.type]}_configuration"
    settings = {credential_key: credential_reference(source.credential_ref or "")}
    if source.type == SOURCE_TYPE_SHAREPOINT:
        scope = source.scope or {}
        settings.update(site_url=scope.get("site_url") or "", site_path=scope.get("site_path") or "")
    if source.type == SOURCE_TYPE_JIRA:
        # The knowledge map reads the parent and the components of each issue from the listing rows.
        settings["additional_fields"] = JIRA_MAP_FIELDS
    return settings


def toolkit_config_for(source: Source, toolkit: dict[str, Any]) -> dict[str, Any]:
    """The ``toolkit_config`` body for ``test_toolkit_tool`` (shape the platform expects).

    A listed source sends its own credential reference (SharePoint also its site), so a toolkit
    row that lags behind a settings change never decides which credential or site is used.
    """
    settings = dict(toolkit.get("settings") or {})
    settings.update(_toolkit_settings(source))
    return {
        "type": TOOLKIT_TYPE_BY_SOURCE.get(source.type, TOOLKIT_TYPE),
        "toolkit_name": toolkit.get("name") or toolkit.get("toolkit_name") or f"{APP_TOOLKIT_PREFIX}{source.id}",
        "toolkit_id": source.toolkit_id,
        "settings": settings,
    }


def is_syncing(source: Source) -> bool:
    """A sync runs only while its lock is alive; an expired lock (a dead worker) does not count."""
    return (source.sync_state == SYNC_STATE_INDEXING and source.sync_lock_until is not None
            and as_utc(source.sync_lock_until) > utcnow())


def _is_searched(entry: dict[str, Any]) -> bool:
    """False for a snapshot entry whose index the run never searches."""
    decision = entry.get("decision")
    if decision == DECISION_LEFT_OUT:
        return False
    return not (decision == DECISION_SYNC_FAILED and not entry.get("reusable"))


def status_line(source: Source) -> str:
    """One word for the Sources page: error, ok or needs_sync. A running sync is the separate flag ``syncing``."""
    if source.status == "error":
        return "error"
    return "ok" if source.status in ("ok", "partial") else "needs_sync"


@dataclass
class SyncOutcome:
    sync_id: int
    status: str            # running | finished | failed | timed_out
    decision: str
    item_count: int = 0
    message: str = ""


class SourceService:
    """Pure over a session factory and a platform client; no Flask."""

    def __init__(self, platform, *, embedding_model: str | None = None) -> None:
        self.platform = platform
        self.embedding_model = embedding_model

    # ----------------------------------------------------------------- toolkit

    def _pgvector_reference(self, project_id: int) -> dict[str, Any]:
        # A shared configuration belongs to another project: its toolkit would index into that project's database.
        rows = self.platform.list_configurations(project_id, type="pgvector", include_shared=False)
        own = [r for r in rows if r.get("project_id") == project_id]
        if not own:
            raise SourceError("the project has no PgVector configuration; create one in Configurations first")
        row = own[0]
        return {"elitea_title": row.get("elitea_title") or row.get("label"), "private": False}

    def ensure_toolkit(self, project_id: int, source: Source) -> dict[str, Any]:
        """Reuse ``source.toolkit_id`` or create the app's toolkit; returns the toolkit row.

        An ``other_toolkit`` source points at a toolkit the user owns: it is only read, and a
        toolkit that is gone is an error, never a reason to create a new one.
        """
        if source.toolkit_id:
            try:
                return self.platform.get_toolkit(project_id, source.toolkit_id)
            except NotFound:
                if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
                    raise SourceError("the toolkit was removed in ELITEA") from None
                source.toolkit_id = None   # deleted on the platform: recreate below
        if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
            raise SourceError("pick a toolkit and an index for this source")
        if source.type not in TOOLKIT_TYPE_BY_SOURCE:
            raise SourceError(UNSUPPORTED_TYPE)
        embedding = self.embedding_model or self.platform.default_embedding_model(project_id)
        if not embedding:
            raise SourceError("no embedding model is configured for the project")
        settings: dict[str, Any] = {"pgvector_configuration": self._pgvector_reference(project_id),
                                    "embedding_model": embedding}
        if source.type in LISTED_TYPES:
            settings.update(_toolkit_settings(source), selected_tools=[])
        else:
            bucket = bucket_name(project_id, source.id)
            self.platform.ensure_bucket(project_id, bucket)
            settings["bucket"] = bucket
            source.scope = {**(source.scope or {}), "bucket": bucket}
        row = self.platform.create_toolkit(
            project_id, toolkit_type=TOOLKIT_TYPE_BY_SOURCE[source.type], name=f"{APP_TOOLKIT_PREFIX}{source.id}",
            settings=settings,
        )
        source.toolkit_id = int(row["id"])
        source.index_name = index_name(source.id)
        return row

    # ------------------------------------------------------------ create, patch

    def create_source(self, session: Session, project_id: int, data: dict[str, Any]) -> Source:
        """Add a source from validated input; the platform side is prepared at once. Caller commits."""
        self._check_settings(project_id, data["type"], data["settings"], None)
        source = new_scoped(Source, project_id, name=data["name"], type=data["type"], role=data["role"],
                            scope={}, sync_state=SYNC_STATE_IDLE, status="new")
        apply_settings(source, data["settings"])
        session.add(source)
        session.flush()
        if source.type != SOURCE_TYPE_OTHER_TOOLKIT:
            # bucket and toolkit exist from the start, so the browser can upload right away
            self.ensure_toolkit(project_id, source)
        return source

    def patch_source(self, project_id: int, source: Source, data: dict[str, Any]) -> None:
        """Apply a validated PATCH. Caller commits."""
        # A claim that another request committed after the route read the row must be seen here.
        session = object_session(source)
        if session is not None:
            # populate_existing only refreshes the row when the result is read.
            session.execute(select(Source).where(Source.id == source.id).with_for_update()
                            .execution_options(populate_existing=True)).scalar_one()
        if is_syncing(source):
            raise SyncRunning("a sync is already running for this source; wait for it to finish")
        settings = data.get("settings") or {}
        self._check_settings(project_id, source.type, settings, source)
        for field in ("name", "role", "enabled"):
            if field in data:
                setattr(source, field, data[field])
        changed = apply_settings(source, settings)
        if changed:
            source.status = STATUS_SETTINGS_CHANGED
            if source.type in LISTED_TYPES:
                if changed & SCOPE_KEYS[source.type]:
                    source.scope = {**(source.scope or {}), CLEAN_NEXT_SYNC: True}
                # The toolkit stores the credential reference and, for SharePoint, the site.
                if source.toolkit_id and changed & {"site_url", "site_path", "credential"}:
                    self._update_toolkit_settings(project_id, source)
        source.updated_at = utcnow()

    def _update_toolkit_settings(self, project_id: int, source: Source) -> None:
        try:
            row = self.platform.get_toolkit(project_id, source.toolkit_id)
        except NotFound:
            source.toolkit_id = None   # ensure_toolkit creates it again with the new settings
            return
        self.platform.update_toolkit(
            project_id, source.toolkit_id, current=row,
            settings={**(row.get("settings") or {}), **_toolkit_settings(source)},
        )

    def _check_settings(self, project_id: int, source_type: str, settings: dict[str, Any], source: Source | None) -> None:
        """Checks that need the platform: the credential and the toolkit must be ones the picker offers."""
        if source_type == SOURCE_TYPE_SHAREPOINT and ({"category_field", "library"} & set(settings)):
            kept = (source.scope or {}) if source else {}
            if settings.get("category_field", kept.get("category_field")) and not settings.get("library", kept.get("library")):
                raise SourceError("a category column needs the library name")
        if source_type == SOURCE_TYPE_CONFLUENCE and settings:
            _check_confluence_scope({**((source.scope or {}) if source else {}), **settings})
        title = settings.get("credential")
        changed = title is not None and (source is None or title != source.credential_ref)
        if changed:
            offered = self.offered_credentials(project_id, CREDENTIAL_TYPE_BY_SOURCE[source_type])
            if title not in {c["elitea_title"] for c in offered}:
                raise SourceError(NOT_OFFERED_CREDENTIAL.format(TYPE_NAMES[source_type]))
        if source_type == SOURCE_TYPE_OTHER_TOOLKIT and ({"toolkit_id", "index_name"} & set(settings)):
            toolkit_id = settings.get("toolkit_id", source.toolkit_id if source else None)
            index = settings.get("index_name", source.index_name if source else None)
            try:
                row = self.platform.get_toolkit(project_id, toolkit_id)
            except NotFound:
                raise SourceError("the toolkit was not found") from None
            if str(row.get("name") or "").startswith(APP_TOOLKIT_PREFIX):
                raise SourceError("pick a toolkit of your own; this one belongs to another source")
            if index not in {m.index_name for m in self.platform.list_index_metas(project_id, toolkit_id)}:
                raise SourceError("the toolkit has no index with this name")

    # ----------------------------------------------------------------- pickers

    def offered_credentials(self, project_id: int,
                            credential_type: str = SOURCE_TYPE_SHAREPOINT) -> list[dict[str, Any]]:
        """Credentials of one type, of this project or shared with it; a personal one is never offered
        (the sync runs for other users, who cannot read it)."""
        rows = self.platform.list_configurations(project_id, type=credential_type, include_shared=True)
        offered = []
        for row in rows:
            title = row.get("elitea_title") or row.get("label")
            if title and (row.get("project_id") == project_id or row.get("shared")):
                entry = {"elitea_title": title, "label": row.get("label") or title, "shared": bool(row.get("shared"))}
                # The browser keeps a Microsoft sign-in under "<uuid>:<authority>"; the uuid is an id, not a secret.
                if isinstance(row.get("uuid"), str) and row["uuid"]:
                    entry["configuration_uuid"] = row["uuid"]
                offered.append(entry)
        return offered

    def list_toolkit_choices(self, project_id: int) -> list[dict[str, Any]]:
        """The project's toolkits without the ones the app made for its own sources."""
        choices: list[dict[str, Any]] = []
        for page in range(1, MAX_TOOLKIT_PAGES + 1):
            result = self.platform.list_toolkits(project_id, application=False, page=page, page_size=TOOLKIT_PAGE_SIZE)
            choices.extend({"id": int(t["id"]), "name": t.get("name") or "", "type": t.get("type") or ""}
                           for t in result.items if not str(t.get("name") or "").startswith(APP_TOOLKIT_PREFIX))
            if not result.items or page * TOOLKIT_PAGE_SIZE >= result.total:
                break
        return choices

    def list_toolkit_indexes(self, project_id: int, toolkit_id: int) -> list[dict[str, Any]]:
        row = self.platform.get_toolkit(project_id, toolkit_id)   # NotFound for another project's toolkit
        if str(row.get("name") or "").startswith(APP_TOOLKIT_PREFIX):
            raise NotFound("not a toolkit of your own")
        newest: dict[str | None, IndexMeta] = {}
        for meta in self.platform.list_index_metas(project_id, toolkit_id):   # newest first
            newest.setdefault(meta.index_name, meta)
        return [{"index_name": m.index_name, "state": m.state, "indexed": m.indexed} for m in newest.values()]

    # ------------------------------------------------------------------- files

    def upload_file(self, project_id: int, source: Source, name: str, data: bytes, content_type: str) -> dict[str, Any]:
        validate_file_name(name)
        bucket = bucket_name(project_id, source.id)
        self.platform.ensure_bucket(project_id, bucket)
        return self.platform.upload_artifact(project_id, bucket, name, data, content_type, overwrite=True)

    def list_files(self, project_id: int, source: Source) -> list[dict[str, Any]]:
        try:
            return self.platform.list_artifacts(project_id, bucket_name(project_id, source.id))
        except NotFound:
            return []

    # -------------------------------------------------------------------- sync

    def start_sync(self, session: Session, project_id: int, source: Source, *, trigger: str,
                   run_id: int | None = None, clean: bool | None = None,
                   mcp_tokens: dict[str, dict[str, str]] | None = None,
                   map_credential: bytes | None = None) -> SyncOutcome:
        """Start ``index_data`` and record a running ``source_sync``. Caller commits.

        Refuses with ``SyncRunning`` when a sync is already running (PLAN.md §4: one sync per source). Every source
        type takes its slot with the same conditional UPDATE (``_claim_listing``); a failed start frees it, and the
        old index and its status stay when the index was fine.
        ``mcp_tokens`` are the signed-in user's Microsoft tokens for a SharePoint source; they go to the
        platform with each toolkit call of this sync and are never stored. Other source types ignore them.
        ``map_credential`` is the sealed session for the map refresh of this sync. It is stored on the sync row until
        the refresh ends; an Other toolkit source has no map, so its row never gets it.

        For uploaded files the catalog is written here, from the listing ``index_data`` is started for. With trigger
        ``run`` a platform error before the decision (the toolkit, the listing, the index state) raises
        ``ChangeCheckFailed``, so the run can keep a usable index. An expired credential or a used-up budget
        is raised unchanged, so the run pauses.
        """
        listers = {SOURCE_TYPE_SHAREPOINT: self._list_sharepoint, SOURCE_TYPE_CONFLUENCE: self._list_confluence,
                   SOURCE_TYPE_JIRA: self._list_jira}
        if source.type in listers:
            return self._sync_listed(session, project_id, source, trigger=trigger, run_id=run_id, clean=clean,
                                     lister=listers[source.type],
                                     mcp_tokens=mcp_tokens if source.type == SOURCE_TYPE_SHAREPOINT else None,
                                     map_credential=map_credential)
        if source.type not in (SOURCE_TYPE_OTHER_TOOLKIT, SOURCE_TYPE_UPLOADED_FILES):
            raise SourceError(UNSUPPORTED_TYPE)
        # One conditional UPDATE decides who starts, so a run start and "Sync now" cannot both pass a read of the state.
        owner = self._claim_listing(session, project_id, source)
        source_id = source.id
        try:
            if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
                return self._sync_other_toolkit(session, project_id, source, trigger=trigger, run_id=run_id, owner=owner)
            return self._sync_uploaded(session, project_id, source, trigger=trigger, run_id=run_id, clean=clean,
                                       map_credential=map_credential)
        except Exception as exc:
            # Every exit that sets no index lock frees the claim; the callers roll the session back.
            self._release_failed(session, project_id, source_id, _error_text(exc), keep_index_status=True, owner=owner)
            raise

    def _sync_uploaded(self, session: Session, project_id: int, source: Source, *, trigger: str, run_id: int | None,
                       clean: bool | None, map_credential: bytes | None) -> SyncOutcome:
        """The start of an uploaded files sync, after the claim of ``start_sync``. Caller commits."""
        try:
            toolkit = self.ensure_toolkit(project_id, source)
            session.commit()   # a toolkit made here must not be lost to the rollback that frees the claim
            files = self.list_files(project_id, source)
            if not files:
                raise SourceError("the source has no files to index")
            decision, check, meta = self._decide_uploaded(session, project_id, source, files, clean=bool(clean))
        except PlatformError as exc:
            if trigger == TRIGGER_RUN and is_check_trouble(exc):
                raise ChangeCheckFailed(_error_text(exc)) from exc
            raise
        if decision == DECISION_CLEAN and trigger == TRIGGER_RUN:
            # A run start never cleans an index that another open run searches.
            self._refuse_while_a_run_uses_the_source(session, project_id, source, trigger=trigger)
        if decision == DECISION_UP_TO_DATE:
            sync = new_scoped(SourceSync, project_id, source_id=source.id, trigger=trigger, run_id=run_id,
                              decision=decision, started_at=utcnow(), status="running",
                              map_credential=map_credential, report={"files": len(files), "check": check})
            session.add(sync)
            session.flush()
            self._write_catalog(session, project_id, source, sync, uploaded_entries(files))
            return self.finish_sync(session, project_id, source, sync, meta)
        invocation = self.platform.test_toolkit_tool(
            project_id,
            toolkit_config=toolkit_config_for(source, toolkit),
            tool_name="index_data",
            tool_params={"index_name": source.index_name or index_name(source.id),
                         "clean_index": decision == DECISION_CLEAN, "progress_step": 10},
            await_response=False,
        )
        if invocation.success is False:
            raise PlatformError(invocation.error or "index_data refused", kind="tool_failed")
        now = utcnow()
        sync = new_scoped(SourceSync, project_id, source_id=source.id, trigger=trigger, run_id=run_id,
                          decision=decision, started_at=now, status="running", map_credential=map_credential,
                          report={"task_id": invocation.task_id, "files": len(files),
                                  **({"check": check} if check else {})})
        session.add(sync)
        source.sync_state = SYNC_STATE_INDEXING
        source.sync_lock_owner = f"sync:{invocation.task_id}"
        source.sync_lock_until = now + dt.timedelta(hours=6)
        source.error = None
        session.flush()
        # The catalog holds the files this listing showed, which is what index_data is started for. A file that comes
        # in while the index runs is not in it, so the next run sees it as added.
        self._write_catalog(session, project_id, source, sync, uploaded_entries(files))
        return SyncOutcome(sync_id=sync.id, status="running", decision=decision, item_count=len(files),
                           message=f"indexing {len(files)} files")

    def _decide_uploaded(self, session: Session, project_id: int, source: Source, files: list[dict[str, Any]], *,
                         clean: bool) -> tuple[str, dict[str, Any] | None, IndexMeta | None]:
        """The decision of an uploaded files sync, the check it rests on and the index state it read.

        The toolkit of this type cannot list its own index, so the bucket listing is compared with the live
        ``catalog_item`` rows by name and version. A first sync, a clean request, a source with no usable
        index and an index that is not found skip the compare and rebuild: ``(clean_reindex, None, None)``.
        """
        if clean or source.last_sync_at is None or source.status in INDEX_UNUSABLE_STATUSES:
            return DECISION_CLEAN, None, None
        meta = self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name or index_name(source.id))
        if meta.state == "not_found":
            return DECISION_CLEAN, None, None
        live = scoped_query(session, CatalogItem, project_id, CatalogItem.source_id == source.id,
                            CatalogItem.removed_at.is_(None)).all()
        diff = diff_catalog({row.item_key: (row.version, True) for row in live}, uploaded_entries(files))
        if diff.changed or diff.removed:
            decision = DECISION_CLEAN
        else:
            decision = DECISION_ADD_ONLY if diff.added else DECISION_UP_TO_DATE
        status = {DECISION_UP_TO_DATE: "up_to_date", DECISION_ADD_ONLY: "add_only", DECISION_CLEAN: "needs_clean_reindex"}
        counts = {"added": len(diff.added), "changed": len(diff.changed), "removed": len(diff.removed),
                  "unchanged": diff.seen - len(diff.added) - len(diff.changed)}
        return decision, {"status": status[decision], "listing_complete": True, "counts": counts}, meta

    @staticmethod
    def _refuse_while_a_run_uses_the_source(session: Session, project_id: int, source: Source, *, trigger: str) -> None:
        """Raise while a run that is neither finished nor cancelled holds the source in its sources snapshot.

        A run searches the index until it ends, and a resume skips its sync. A run start gets ``SourceInUse``,
        so it can reuse the index; "Sync now" gets ``SyncRunning``, which the API answers with 409.

        An entry that the run never searches does not count: ``left_out``, and a ``sync_failed`` entry that is not
        reusable.
        """
        open_runs = scoped_select(Run, project_id, Run.status.not_in(lifecycle.TERMINAL)).order_by(Run.id)
        for run in session.execute(open_runs.with_only_columns(Run.id, Run.sources_snapshot)):
            entry = (run.sources_snapshot or {}).get(str(source.id))
            if entry is not None and _is_searched(entry):
                refusal = SourceInUse if trigger == TRIGGER_RUN else SyncRunning
                raise refusal(f"run #{run.id} is using this source; sync it again when that run has "
                              "finished or is cancelled")

    def _sync_listed(self, session: Session, project_id: int, source: Source, *, trigger: str,
                     run_id: int | None, clean: bool | None, lister: Callable,
                     mcp_tokens: dict[str, dict[str, str]] | None = None,
                     map_credential: bytes | None = None) -> SyncOutcome:
        """List the files, pages or issues into the catalog, ask the toolkit what changed, then act. Caller commits.

        After the listing and the read of the index state, the toolkit tool ``check_for_changes`` decides:
        ``up_to_date`` writes the catalog and finishes the sync with no ``index_data`` and no removal;
        ``add_only`` runs ``index_data`` without a clean; ``needs_clean_reindex`` rebuilds. For Confluence an
        ``up_to_date`` reply becomes ``add_only`` when the listing holds a page that the catalog lacks. A first sync, a
        clean request or marker, an index that is not found, a source with no usable index, restricted
        rows and an empty listing rebuild with no check. With trigger ``run`` a check that cannot run (a
        platform error, an ``incomplete`` listing, an unknown report) frees the claim and raises
        ``ChangeCheckFailed``; with ``manual`` the sync goes on as before the check existed.

        A Confluence or Jira sync is refused while a run that is neither finished nor cancelled holds the
        source in its sources snapshot (``SourceInUse`` for a run, ``SyncRunning`` for "Sync now"). A
        SharePoint run start looks only when the result is a clean rebuild. The look is before anything is
        written, and for a Confluence or Jira rebuild again before it commits ``status`` as ``new``. The
        second refusal frees the claim and keeps the index.

        A Confluence or Jira rebuild commits ``status`` as ``new`` and removes the index when there is one,
        so content that left the source stops being found. Then, with or without an index, the items the
        listing did not return are marked removed and committed. A listing or an index state read that
        raises keeps the index.

        ``lister(call, scope)`` returns the catalog entries, whether the listing stopped at its limit,
        the ``index_data`` parameters of the same scope and the keys of the items that readers are
        restricted on; ``call`` runs one toolkit tool with a reply. Catalog rows with those keys are
        marked removed and committed at once, with ``status`` ``new``, so a later failure ends in
        ``error``.

        The listing can take minutes, so the source is claimed (and committed) first: a second
        sync, a PATCH or a run sees ``indexing`` at once. Every failure after the claim stores the
        error and releases the claim here, because the callers roll the session back.

        The claim is not renewed, so another sync can take the source once it expired. A Confluence or Jira
        sync therefore reads the lock owner again before it commits, removes the index or starts
        ``index_data``, and raises ``SyncRunning`` when the claim is no longer its own. No failure after
        such a loss writes the source, so its lock and status stay with the other sync.

        lean: a ``remove_index`` call that is already out when the claim expires still ends, even after the
        other sync began; renew the lock when a removal can take about as long as ``LISTING_LOCK``.
        """

        def keep_the_claim(*, lock: bool = True) -> None:
            if owner is None:
                return
            held = scoped_select(Source, project_id, Source.id == source_id,
                                 Source.sync_lock_owner == owner).with_only_columns(Source.id)
            if lock:
                # No other claim gets in before the next commit.
                held = held.with_for_update(key_share=True)
            # A pending change must not reach a row that may belong to another sync by now.
            with session.no_autoflush:
                if session.execute(held).first() is None:
                    raise SyncRunning("a sync is already running for this source")

        if source.type != SOURCE_TYPE_SHAREPOINT:
            self._refuse_while_a_run_uses_the_source(session, project_id, source, trigger=trigger)
        owner: str | None = self._claim_listing(session, project_id, source)
        if source.type == SOURCE_TYPE_SHAREPOINT:
            owner = None   # a SharePoint sync removes no index and goes on after its claim expired
        source_id = source.id
        checking = True   # a platform error before the decision is a failed check; after it the sync fails as before
        try:
            toolkit = self.ensure_toolkit(project_id, source)
            keep_the_claim()
            session.commit()   # a toolkit made here must not be lost to a failed listing
            config = toolkit_config_for(source, toolkit)
            scope = source.scope or {}

            def call(tool_name: str, tool_params: dict[str, Any]) -> Any:
                listing = self.platform.test_toolkit_tool(
                    project_id, toolkit_config=config, tool_name=tool_name, tool_params=tool_params,
                    await_response=True, mcp_tokens=mcp_tokens)
                _check_invocation(listing, "listing refused")
                return listing.result

            entries, capped, scope_params, restricted = lister(call, scope)
            listed_rows = (CatalogItem.source_id == source_id, CatalogItem.removed_at.is_(None))
            hidden = scoped_query(session, CatalogItem, project_id, *listed_rows,
                                  CatalogItem.item_key.in_(restricted)).all()
            if hidden:
                keep_the_claim()
                for row in hidden:
                    row.removed_at = utcnow()
                source.item_count = scoped_query(session, CatalogItem, project_id, *listed_rows).count()
                # The index may still hold such an item, so ``new`` goes in the same commit: a run must not reuse it.
                # Both hold even when the rest of this sync fails, which rolls the session back.
                source.status = "new"
                session.commit()
            target = source.index_name or index_name(source.id)
            clean_marked = bool(scope.get(CLEAN_NEXT_SYNC))
            meta = self.platform.index_meta(project_id, source.toolkit_id, index_name=target)
            indexed = meta.state != "not_found"
            check: dict[str, Any] | None = None
            if (clean or clean_marked or source.last_sync_at is None or source.status in INDEX_UNUSABLE_STATUSES
                    or not indexed or not entries):
                # No usable index to compare with, or a rebuild was asked for, or nothing is left in the source.
                decision = DECISION_CLEAN
            else:
                decision, check = _check_listed(call, target, trigger=trigger, source_type=source.type)
                if source.type == SOURCE_TYPE_CONFLUENCE and decision == DECISION_UP_TO_DATE:
                    # The toolkit check lists only the page ids saved by the last index_data, so a page that came into
                    # the scope since is invisible to it. The app listing is the one that sees it.
                    live = scoped_query(session, CatalogItem, project_id, *listed_rows).all()
                    if diff_catalog({row.item_key: (row.version, True) for row in live}, entries).added:
                        decision, check = DECISION_ADD_ONLY, {**(check or {}), "status": "add_only"}
            checking = False
            if source.type != SOURCE_TYPE_SHAREPOINT and decision == DECISION_CLEAN:
                # A run can take the source between the first look and the claim. A run takes no source that is marked
                # as indexing, so this look, after the claim, finds every run that holds it.
                self._refuse_while_a_run_uses_the_source(session, project_id, source, trigger=trigger)
                keep_the_claim()
                # Committed before the removal: a run must not reuse an index that is gone or that this sync takes
                # away, even when the removal times out or the sync fails or stops later.
                source.status = "new"
                session.commit()
                if indexed:
                    removal = self.platform.test_toolkit_tool(
                        project_id, toolkit_config=config, tool_name="remove_index",
                        tool_params={"index_name": target}, await_response=True, mcp_tokens=mcp_tokens)
                    _check_invocation(removal, "remove_index refused")
                # No index holds an unlisted row now. A capped catalog write would keep such a row, and a later
                # failure would leave it listed, so these rows go here, committed.
                unlisted = CatalogItem.item_key.not_in([entry["key"] for entry in entries])
                keep_the_claim()
                gone = scoped_query(session, CatalogItem, project_id, *listed_rows, unlisted).all()
                for row in gone:
                    row.removed_at = utcnow()
                hidden += gone
                source.item_count = scoped_query(session, CatalogItem, project_id, *listed_rows).count()
                session.commit()
            if not entries:
                raise SourceError(EMPTY_MESSAGES[source.type])
            if source.type == SOURCE_TYPE_SHAREPOINT and decision == DECISION_CLEAN and trigger == TRIGGER_RUN:
                # A SharePoint rebuild at a run start never cleans an index that another open run searches.
                self._refuse_while_a_run_uses_the_source(session, project_id, source, trigger=trigger)
            now = utcnow()
            sync = new_scoped(SourceSync, project_id, source_id=source.id, trigger=trigger, run_id=run_id,
                              decision=decision, started_at=now, status="running", map_credential=map_credential,
                              report={"files": len(entries), **({"check": check} if check else {})})
            session.add(sync)
            session.flush()
            # A listing that hit the limit may be missing items, so the catalog write removes no row it did not
            # see (for Confluence and Jira those went above). The limit counts the rows the tool returned: rows
            # dropped as unusable still fill it. After a scope change the old rows belong to another scope, so
            # they go even when the listing is capped.
            count = self._write_catalog(session, project_id, source, sync, entries, capped=capped,
                                        scope_changed=clean_marked)
            sync.removed += len(hidden)
            if decision == DECISION_UP_TO_DATE:
                keep_the_claim()
                # finish_sync frees the claim, keeps the index and copies the item list.
                return self.finish_sync(session, project_id, source, sync, meta)
            if source.type != SOURCE_TYPE_SHAREPOINT:
                source.item_count = count   # the count set above lacks the new rows
            keep_the_claim(lock=False)   # a row lock here would last as long as the platform call
            invocation = self.platform.test_toolkit_tool(
                project_id, toolkit_config=config, tool_name="index_data",
                tool_params={"index_name": target, "clean_index": decision == DECISION_CLEAN,
                             "progress_step": 10, **scope_params},
                await_response=False, mcp_tokens=mcp_tokens)
            _check_invocation(invocation, "index_data refused")
            keep_the_claim()   # holds until the caller commits what follows
        except Exception as exc:
            message = _error_text(exc)
            self._release_failed(session, project_id, source_id, message, keep_index_status=True, owner=owner)
            if checking and trigger == TRIGGER_RUN and is_check_trouble(exc):
                # The run cannot tell whether the source changed; it reuses a usable index instead of failing.
                raise ChangeCheckFailed(message) from exc
            raise
        sync.report = {**(sync.report or {}), "task_id": invocation.task_id}
        source.sync_lock_owner = f"sync:{invocation.task_id}"
        source.sync_lock_until = now + dt.timedelta(hours=6)
        source.error = None   # the claim keeps the old error, so a failed start can leave it in place
        if clean_marked:
            # Only an accepted index start settles the marker; a failed start keeps it for the next try.
            source.scope = {k: v for k, v in (source.scope or {}).items() if k != CLEAN_NEXT_SYNC}
        session.flush()
        return SyncOutcome(sync_id=sync.id, status="running", decision=decision, item_count=len(entries),
                           message=f"indexing {len(entries)} {_item_kind(source.type)}s")

    # ----------------------------------------------------------------- listers

    @staticmethod
    def _list_sharepoint(call: Callable,
                         scope: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, dict[str, Any], set[str]]:
        location = {k: v for k, v in (("folder_name", scope.get("path")), ("form_name", scope.get("library"))) if v}
        file_types = list(scope.get("file_types") or [])
        category_field = scope.get("category_field")
        # Old SDKs do not know the library fields, so they go out only when a column is set.
        library_fields = ({"library_lists": [scope["library"]], "metadata_fields": [f"{category_field}=category"]}
                          if category_field and scope.get("library") else {})
        types_param = {"include_extensions": file_types} if file_types else {}
        rows = _listing_rows(call("get_files_list", {**location, "limit_files": SHAREPOINT_LIMIT_FILES,
                                                     **library_fields, **types_param}))
        index_location = {k: v for k, v in (("path", scope.get("path")), ("form_name", scope.get("library"))) if v}
        return (_sharepoint_entries(rows), len(rows) >= SHAREPOINT_LIMIT_FILES,
                {"limit_files": SHAREPOINT_LIMIT_FILES, **index_location, **types_param}, set())

    @staticmethod
    def _list_confluence(call: Callable,
                         scope: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, dict[str, Any], set[str]]:
        """Pages of the scope without a read restriction, through the generic REST tool, one search reply per call.

        ``index_data`` gets the ids of exactly these pages, for every scope: a restricted, deleted or
        unreadable page is never asked for.
        """
        search = {"cql": _confluence_cql(scope), "limit": CONFLUENCE_PAGE_SIZE,
                  "expand": ",".join(("version", *(f"{page}restrictions.read.restrictions.{kind}"
                                                   for page in ("", "ancestors.") for kind in ("user", "group"))))}
        paging: dict[str, str] = {}
        seen: list[dict[str, str]] = []
        entries: list[dict[str, Any]] = []
        restricted: set[str] = set()
        rows = 0
        # A reply either ends the loop or moves to a new position; the range bounds a server that keeps moving.
        for _ in range(ATLASSIAN_LIMIT_ITEMS):
            reply = _confluence_search_reply(call("execute_generic_confluence", {
                "method": "GET", "relative_url": CONFLUENCE_SEARCH_URL, "params": json.dumps({**search, **paging})}))
            links = _as_dict(reply.get("_links"))
            rows += len(reply["results"])
            readable, closed = _confluence_entries(reply["results"], links.get("base"))
            entries += readable
            restricted |= closed
            if not links.get("next") or rows >= ATLASSIAN_LIMIT_ITEMS:
                break
            paging = _next_paging(links["next"])
            if not paging or paging in seen:
                raise PlatformError("the Confluence listing did not advance", kind="bad_payload")
            seen.append(paging)
        else:
            raise PlatformError("the Confluence listing did not advance", kind="bad_payload")
        # A page that one reply shows as restricted stays out, whatever another reply says about it.
        entries = [entry for entry in entries if entry["key"] not in restricted][:ATLASSIAN_LIMIT_ITEMS]
        # Restricted pages are a real answer. Rows that name no page at all must fail, as an error reply does.
        if rows and not entries and not restricted:
            raise PlatformError("the listing reply holds no usable row", kind="bad_payload")
        return (entries, rows >= ATLASSIAN_LIMIT_ITEMS,
                {"page_ids": list(dict.fromkeys(entry["key"] for entry in entries)),
                 "max_pages": ATLASSIAN_LIMIT_ITEMS}, restricted)

    @staticmethod
    def _list_jira(call: Callable,
                   scope: dict[str, Any]) -> tuple[list[dict[str, Any]], bool, dict[str, Any], set[str]]:
        jql = _effective_jql(scope)
        # An error text in place of the rows, or in them, must fail here: an empty listing costs the source its index.
        rows = _listing_rows(call("search_using_jql", {"jql": jql, "limit": ATLASSIAN_LIMIT_ITEMS}), strict=True)
        entries = _jira_entries(rows)
        if rows and not entries:
            raise PlatformError("the listing reply holds no usable row", kind="bad_payload")
        return (entries[:ATLASSIAN_LIMIT_ITEMS], len(rows) >= ATLASSIAN_LIMIT_ITEMS,
                {"jql": jql, "max_total_issues": ATLASSIAN_LIMIT_ITEMS}, set())

    def _claim_listing(self, session: Session, project_id: int, source: Source) -> str:
        """Take the sync slot with one conditional UPDATE, so two requests cannot both list.

        Returns the lock owner written for this claim: the claim is the caller's while the row still holds it.
        """
        now = utcnow()
        owner = f"listing:{uuid.uuid4().hex}"
        result = session.execute(
            update(Source).where(Source.id == source.id, Source.project_id == project_id,
                                 or_(Source.sync_state != SYNC_STATE_INDEXING, Source.sync_lock_until.is_(None),
                                     Source.sync_lock_until <= now))
            .values(sync_state=SYNC_STATE_INDEXING, sync_lock_owner=owner,
                    sync_lock_until=now + LISTING_LOCK)
            .execution_options(synchronize_session=False))
        if result.rowcount != 1:
            session.rollback()
            raise SyncRunning("a sync is already running for this source")
        self._close_stopped_syncs(session, project_id, source.id)
        session.commit()
        session.refresh(source)   # the UPDATE bypassed the object, so it still holds the old state
        return owner

    @staticmethod
    def _close_stopped_syncs(session: Session, project_id: int, source_id: int) -> None:
        """Mark ``running`` sync rows of a source that has no live lock as failed.

        The caller holds the claim, so no live sync owns such a row: its worker died. Left alone,
        the row would keep the sync history showing a run that never ends. ``finalising`` rows stay:
        ``_take_over_stale_claim`` finishes those.
        """
        now = utcnow()
        for row in scoped_query(session, SourceSync, project_id, SourceSync.source_id == source_id,
                                SourceSync.status == "running").all():
            row.status, row.finished_at, row.map_credential = "failed", now, None
            row.report = {**(row.report or {}), "error": STOPPED_SYNC_MESSAGE}

    def _release_failed(self, session: Session, project_id: int, source_id: int, message: str, *,
                        keep_index_status: bool = False, owner: str | None = None) -> None:
        """Free the slot of a sync that never started (own commit, see above).

        The error is stored on the source, except with ``keep_index_status`` for a source whose old
        index is fine (``ok``, ``partial`` or ``settings_changed``): the sync did not touch that index,
        so the row keeps its status and error and the caller gets the message from the exception.
        With ``owner``, the source is written only while
        its lock still holds that owner; the claim of another sync stays as it is.
        """
        session.rollback()
        current = session.execute(select(Source.status).where(Source.id == source_id, Source.project_id == project_id)).scalar()
        if keep_index_status and (current in INDEX_OK_STATUSES or current == STATUS_SETTINGS_CHANGED):
            values: dict[str, Any] = {"sync_state": SYNC_STATE_IDLE}
        else:
            values = {"sync_state": SYNC_STATE_ERROR, "status": "error", "error": message[:500]}
        still_owned = () if owner is None else (Source.sync_lock_owner == owner,)
        session.execute(
            update(Source).where(Source.id == source_id, Source.project_id == project_id, *still_owned)
            .values(sync_lock_owner=None, sync_lock_until=None, **values)
            .execution_options(synchronize_session="fetch"))
        session.commit()

    def _sync_other_toolkit(self, session: Session, project_id: int, source: Source, *, trigger: str,
                            run_id: int | None, owner: str) -> SyncOutcome:
        """Read the index of the user's own toolkit; nothing is indexed here. Caller commits.

        ``owner`` is the claim of ``start_sync``; a refusal frees it and stores the error.
        """
        source_id = source.id
        try:
            self.ensure_toolkit(project_id, source)
            # index_meta returns the newest row of the name; a toolkit that was indexed again has several.
            meta = self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name)
            if meta.state == "not_found":
                raise SourceError("the index was not found in the toolkit")
            if meta.state in ("failed", "cancelled"):
                raise SourceError(f"the index of the toolkit is {meta.state}")
        except SourceError as exc:
            self._release_failed(session, project_id, source_id, str(exc), owner=owner)
            raise
        sync = new_scoped(SourceSync, project_id, source_id=source.id, trigger=trigger, run_id=run_id,
                          decision=DECISION_TOOLKIT_INDEX, started_at=utcnow(), status="running",
                          report={"index_name": source.index_name})
        session.add(sync)
        session.flush()
        if meta.is_terminal:
            return self.finish_sync(session, project_id, source, sync, meta)
        source.sync_state = SYNC_STATE_INDEXING
        source.sync_lock_owner = "sync:other_toolkit"
        source.sync_lock_until = utcnow() + dt.timedelta(hours=6)
        source.error = None
        session.flush()
        return SyncOutcome(sync_id=sync.id, status="running", decision=DECISION_TOOLKIT_INDEX,
                           message="the toolkit is still indexing")

    def refresh_sync(self, session: Session, project_id: int, source: Source) -> SyncOutcome | None:
        """Poll ``index_meta`` once for the running sync; finish or fail it when terminal. Caller commits.

        Every transition out of ``running`` first claims the row with a conditional UPDATE
        (``running -> finalising``); only the process that won the claim writes the final
        state. A claim older than ``STALL_SECONDS`` (its owner died) is taken over with the
        same kind of conditional UPDATE. The in-memory row is never changed without a
        matching row update, so a losing poller cannot overwrite another one's result.
        """
        sync = scoped_query(session, SourceSync, project_id, SourceSync.source_id == source.id,
                            SourceSync.status.in_(("running", "finalising"))).order_by(SourceSync.id.desc()).first()
        if sync is None:
            return None
        waiting = SyncOutcome(sync.id, "running", sync.decision or "", 0, "being finalised by another process")
        if sync.status == "finalising":
            if not _take_over_stale_claim(session, sync):
                return waiting
            try:
                meta = self._meta_or_none(project_id, source)
            except PlatformError:
                # A transient platform error must not fail a completed index: hand the row
                # back to the normal poll (we hold the fresh claim, so no other process writes it).
                sync.status = "running"
                sync.claimed_at = None
                session.flush()
                return SyncOutcome(sync.id, "running", sync.decision or "", 0, "waiting for the index")
            if meta is not None and meta.is_terminal and meta.state not in ("failed", "cancelled"):
                return self.finish_sync(session, project_id, source, sync, meta)
            return self._fail(session, project_id, source, sync, "finalisation was interrupted; sync again")
        if not source.toolkit_id:
            return self._claim_and_fail(session, project_id, source, sync, "source has no toolkit", waiting)
        try:
            meta = self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name)
        except PlatformError as exc:
            if _is_transient(exc):
                return SyncOutcome(sync.id, "running", sync.decision or "", 0, "waiting for the index")
            # The source row and the sync report reach every project member: the platform text stays in the log.
            log.warning("index status check failed: %s: %s", exc.kind, exc.detail)
            return self._claim_and_fail(session, project_id, source, sync,
                                        f"the platform refused the index status check ({exc.kind})", waiting)
        never_started = (utcnow() - as_utc(sync.started_at)) > dt.timedelta(minutes=10)
        if meta.is_terminal and source.type != SOURCE_TYPE_OTHER_TOOLKIT and _from_earlier_run(meta, sync):
            # The newest row is the finished run before this sync: the worker has not written its own row yet.
            if never_started:
                return self._claim_and_fail(session, project_id, source, sync,
                                            "index was never created by the platform", waiting)
            return SyncOutcome(sync.id, "running", sync.decision or "", 0, "waiting for the index")
        if not meta.is_terminal:
            if meta.state == "not_found" and never_started:
                return self._claim_and_fail(session, project_id, source, sync,
                                            "index was never created by the platform", waiting)
            if _stalled(meta, STALL_SECONDS):
                return self._claim_and_fail(
                    session, project_id, source, sync,
                    f"index run stalled: no progress from the platform for {STALL_SECONDS // 60} minutes", waiting)
            return SyncOutcome(sync.id, "running", sync.decision or "", meta.indexed or 0,
                               f"{meta.indexed or 0} of {meta.total or '?'} {_item_kind(source.type)}s indexed")
        if not _claim_running(session, sync):
            return waiting
        if meta.state in ("failed", "cancelled"):
            log.warning("index %s for source %s: %r", meta.state, source.id, _report_text(meta))
            return self._fail(session, project_id, source, sync, f"index {meta.state}")
        return self.finish_sync(session, project_id, source, sync, meta)

    def _meta_or_none(self, project_id: int, source: Source) -> IndexMeta | None:
        if not source.toolkit_id:
            return None
        try:
            return self.platform.index_meta(project_id, source.toolkit_id, index_name=source.index_name)
        except PlatformError as exc:
            if _is_transient(exc):
                raise
            return None

    def _claim_and_fail(self, session: Session, project_id: int, source: Source, sync: SourceSync, message: str,
                        waiting: SyncOutcome) -> SyncOutcome:
        if not _claim_running(session, sync):
            return waiting
        return self._fail(session, project_id, source, sync, message)

    def _write_catalog(self, session: Session, project_id: int, source: Source, sync: SourceSync,
                       entries: list[dict[str, Any]], *, capped: bool = False, scope_changed: bool = False) -> int:
        """Bring ``catalog_item`` in line with the listing; counts go to ``sync``. Returns the item count.

        ``capped`` means the listing stopped at its limit: rows it did not return may still exist, so
        none is marked removed and the sync report says so. ``scope_changed`` overrides that for the
        removal only: the rows of the old location are not part of the new scope.
        """
        now = utcnow()
        existing = {row.item_key: row for row in scoped_query(session, CatalogItem, project_id,
                                                              CatalogItem.source_id == source.id).all()}
        diff = diff_catalog({key: (row.version, row.removed_at is None) for key, row in existing.items()}, entries)
        for entry in diff.entries:
            key = entry["key"]
            row = existing.get(key)
            if row is None:
                session.add(new_scoped(CatalogItem, project_id, source_id=source.id, item_key=key,
                                       kind=_item_kind(source.type),
                                       name=entry["name"], url=entry["url"], version=entry["version"],
                                       metadata_=entry["metadata"], first_seen_sync_id=sync.id,
                                       last_seen_sync_id=sync.id))
            else:
                # ``map`` belongs to the knowledge map, not to the listing: a rewrite of the row must not lose it.
                built = (row.metadata_ or {}).get("map")
                row.name, row.url, row.version = entry["name"], entry["url"], entry["version"]
                row.metadata_ = entry["metadata"] if built is None else {**entry["metadata"], "map": built}
                row.last_seen_sync_id = sync.id
                row.removed_at = None
        removed = 0
        if capped:
            sync.report = {**(sync.report or {}), "capped": True}
        if scope_changed or not capped:
            for key in diff.removed:
                existing[key].removed_at = now
                removed += 1
        sync.added, sync.changed, sync.removed = len(diff.added), len(diff.changed), removed
        sync.unchanged = max(0, diff.seen - len(diff.added) - len(diff.changed))
        return diff.seen

    @staticmethod
    def _copy_items(session: Session, project_id: int, source: Source, sync: SourceSync) -> None:
        """Copy the live catalog rows of the source into ``source_sync_item`` for this sync, in one statement.

        The copy is the list of items and versions the sync saw; it is never changed afterwards. The catalog
        rows are flushed first so the statement sees what the sync wrote.
        """
        session.flush()
        live = select(CatalogItem.project_id, literal(sync.id), CatalogItem.item_key, CatalogItem.name,
                      CatalogItem.version, CatalogItem.url).where(
            CatalogItem.project_id == project_id, CatalogItem.source_id == source.id, CatalogItem.removed_at.is_(None))
        session.execute(insert(SourceSyncItem).from_select(
            ["project_id", "sync_id", "item_key", "name", "version", "url"], live))

    def finish_sync(self, session: Session, project_id: int, source: Source, sync: SourceSync, meta: IndexMeta) -> SyncOutcome:
        """Write the final state of a sync that ended well: catalog, item list, source row. Caller commits.

        A sync that ends in ``up_to_date`` comes here with no ``index_data`` behind it; the index state read
        before the decision is ``meta``. An Other toolkit source has no catalog, so it gets no item list. The
        catalog was written when the sync started, from the listing the sync indexed: it is not read again here,
        or a file that came in since would count as indexed. The knowledge map is only marked for a refresh here
        (``_mark_map``), because this can run inside a web request. The map report it carries over is read under a
        lock on the source row, which stays until the commit.
        """
        now = utcnow()
        if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
            count = meta.indexed or 0   # the toolkit's own index has no catalog rows here
        else:
            count = sync.added + sync.changed + sync.unchanged   # the start of the sync wrote the catalog
        added, changed, removed = sync.added, sync.changed, sync.removed
        capped = bool((sync.report or {}).get("capped"))
        capped_message = CAPPED_MESSAGES.get(source.type, CAPPED_MESSAGE) if capped else None
        index_updated_at = _index_updated_at(meta)
        recorded = source.type != SOURCE_TYPE_OTHER_TOOLKIT
        if recorded:
            self._copy_items(session, project_id, source, sync)
        sync.status = "finished"
        sync.finished_at = now
        sync.report = {**(sync.report or {}), "state": meta.state, "indexed": meta.indexed, "total": meta.total,
                       "indexed_chunks": meta.indexed_chunks, "index_updated_at": index_updated_at,
                       **({"items_recorded": True} if recorded else {})}
        source.sync_state = SYNC_STATE_IDLE
        source.sync_lock_owner = None
        source.sync_lock_until = None
        source.last_sync_at = now
        # Read from the database, not the object: a refresh may have ended since the source was loaded. The row lock
        # is the one the end of a refresh takes, so no report lands between this read and the commit.
        stored = session.execute(select(Source.last_sync_report)
                                 .where(Source.project_id == project_id, Source.id == source.id)
                                 .with_for_update(key_share=True)).scalar_one()
        mapped = (stored or {}).get("map")
        source.last_sync_report = {"sync_id": sync.id, "state": meta.state, "added": added, "changed": changed,
                                   "removed": removed, "indexed_chunks": meta.indexed_chunks,
                                   "index_updated_at": index_updated_at,
                                   **({"map": mapped} if mapped is not None else {})}
        self._mark_map(session, project_id, source, sync, mapped)
        source.item_count = count
        source.error = capped_message
        source.status = "ok" if meta.state == "completed" and not capped else "partial"
        session.flush()
        done = f"{count} {_item_kind(source.type)}s, {meta.indexed_chunks or 0} chunks ({meta.state})"
        return SyncOutcome(sync.id, "finished", sync.decision or "", count, capped_message or done)

    @staticmethod
    def _mark_map(session: Session, project_id: int, source: Source, sync: SourceSync, mapped: Any) -> None:
        """Mark the map refresh of a finished sync as due, or report the counts of the last one as ``unchanged``.

        A refresh is due when the sync changed items, when the sync of the source before it did not finish, when
        the last refresh did not end well or left items out, and when the topic prompt is not the one the map was
        built with. It is also due while a removed item still has a topic or a link. It reads only the database.
        An Other toolkit source has no catalog and so no map.
        """
        if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
            sync.map_credential = None
            return
        settled = isinstance(mapped, dict) and mapped.get("state") in (MAP_DONE, MAP_UNCHANGED)
        # A sync writes the catalog when it starts, so the changes of one that did not finish are not counted here.
        earlier = session.execute(select(SourceSync.status)
                                  .where(SourceSync.project_id == project_id, SourceSync.source_id == source.id,
                                         SourceSync.id < sync.id)
                                  .order_by(SourceSync.id.desc()).limit(1)).scalar_one_or_none()
        # A start can commit removals and then fail with no sync row. Only the map data of those items shows it.
        has_topic = select(Topic.id).where(Topic.project_id == project_id, Topic.item_id == CatalogItem.id)
        has_link = select(CatalogRelation.id).where(
            CatalogRelation.project_id == project_id,
            or_(CatalogRelation.from_item_id == CatalogItem.id, CatalogRelation.to_item_id == CatalogItem.id))
        left_over = (scoped_select(CatalogItem, project_id, CatalogItem.source_id == source.id,
                                   CatalogItem.removed_at.is_not(None), or_(has_topic.exists(), has_link.exists()))
                     .with_only_columns(CatalogItem.id).limit(1))
        if (sync.added + sync.changed + sync.removed > 0 or earlier not in (None, "finished") or not settled
                or mapped.get("items_failed")
                or mapped.get("prompt_version") != _topic_prompt_version(session, project_id)
                or session.execute(left_over).first() is not None):
            sync.map_state = MAP_DUE
            return
        unchanged = {**mapped, "state": MAP_UNCHANGED, "items_refreshed": 0, "items_failed": 0,
                     "topic_cost": asdict(TopicCost())}
        sync.map_credential = None
        sync.report = {**(sync.report or {}), "map": unchanged}
        source.last_sync_report = {**source.last_sync_report, "map": unchanged}

    def _fail(self, session: Session, project_id: int, source: Source, sync: SourceSync, message: str) -> SyncOutcome:
        sync.status = "failed"
        sync.finished_at = utcnow()
        sync.map_credential = None
        sync.report = {**(sync.report or {}), "error": message[:500]}
        source.sync_state = SYNC_STATE_ERROR
        source.sync_lock_owner = None
        source.sync_lock_until = None
        source.status = "error"
        source.error = message[:500]
        session.flush()
        return SyncOutcome(sync.id, "failed", sync.decision or "", 0, message)

    def poll_sync(self, session_factory, project_id: int, source_id: int) -> SyncOutcome:
        """One ``refresh_sync`` in its own session.

        A source with no open sync was ended by another poll (the Sources list). It reads as already synced, with
        the decision of its newest sync row, which is the sync the caller waited for or a later one; a failed
        newest row reads as failed. A source with no sync row at all reads as ``up_to_date``.
        """
        with session_factory() as session:
            source = scoped_query(session, Source, project_id, Source.id == source_id).one()
            outcome = self.refresh_sync(session, project_id, source)
            session.commit()
            if outcome is not None:
                return outcome
            newest = scoped_query(session, SourceSync, project_id, SourceSync.source_id == source_id).order_by(
                SourceSync.id.desc()).first()
            if newest is None:
                return SyncOutcome(0, "finished", DECISION_UP_TO_DATE, source.item_count, "already synced")
            if newest.status == "failed":
                return SyncOutcome(newest.id, "failed", newest.decision or "", 0,
                                   str((newest.report or {}).get("error") or "sync failed"))
            return SyncOutcome(newest.id, "finished", newest.decision or DECISION_UP_TO_DATE, source.item_count,
                               "already synced")

    def time_out_sync(self, session_factory, project_id: int, source_id: int, outcome: SyncOutcome, *,
                      timeout_seconds: float) -> SyncOutcome:
        """Fail the sync of ``outcome`` after a wait that ran out. Another process that finalises it wins."""
        with session_factory() as session:
            source = scoped_query(session, Source, project_id, Source.id == source_id).one()
            sync = session.get(SourceSync, outcome.sync_id)
            message = f"sync timed out after {int(timeout_seconds // 60)} minutes"
            result = self._claim_and_fail(session, project_id, source, sync, message, outcome)
            session.commit()
        if result.status == "running":
            # Another process holds the finalising claim; this waiter still gives up.
            return SyncOutcome(result.sync_id, "timed_out", result.decision, 0,
                               f"{message}; another process is finalising it")
        return result


STALL_SECONDS = 15 * 60
CLOCK_SKEW_SECONDS = 10   # the platform and the plugin clocks may differ by this much


def _is_transient(exc: PlatformError) -> bool:
    """A status check that timed out says nothing about the index: the platform can be slow while a
    busy index worker holds the queue. The poll tries again; the stall check and the deadline of
    the sync stage (``time_out_sync``) still end a sync that never gets an answer."""
    return exc.retryable or isinstance(exc, PlatformTimeout)


def _claim_running(session: Session, sync: SourceSync) -> bool:
    """Atomically move the sync from ``running`` to ``finalising``: the API's list refresh
    and the worker's poll may both see the terminal index state, only one may write."""
    now = utcnow()
    result = session.execute(
        update(SourceSync).where(SourceSync.id == sync.id, SourceSync.status == "running")
        .values(status="finalising", claimed_at=now).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.expire(sync)
        return False
    session.flush()
    session.refresh(sync)
    return True


def _take_over_stale_claim(session: Session, sync: SourceSync) -> bool:
    """Re-claim a ``finalising`` sync whose claimer stopped before finishing: only when the
    claim is older than ``STALL_SECONDS``, and only for one process (conditional UPDATE)."""
    now = utcnow()
    cutoff = now - dt.timedelta(seconds=STALL_SECONDS)
    result = session.execute(
        update(SourceSync).where(SourceSync.id == sync.id, SourceSync.status == "finalising",
                                 (SourceSync.claimed_at.is_(None)) | (SourceSync.claimed_at < cutoff))
        .values(claimed_at=now).execution_options(synchronize_session=False))
    if result.rowcount != 1:
        session.expire(sync)
        return False
    session.flush()
    session.refresh(sync)
    return True


def _updated_on(meta: IndexMeta) -> float | None:
    """The ``updated_on`` epoch the indexer writes into the meta row, or None when absent or not a number."""
    raw = (meta.raw or {}).get("metadata") if isinstance(meta.raw, dict) else None
    updated = raw.get("updated_on") if isinstance(raw, dict) else None
    if isinstance(updated, bool):
        return None
    try:
        return float(updated) if updated is not None else None
    except (TypeError, ValueError):
        return None


def _from_earlier_run(meta: IndexMeta, sync: SourceSync) -> bool:
    """True when the meta row was last written before this sync started.

    lean: the row has no task id, so the time of the indexer is compared with the time of the plugin
    and ``CLOCK_SKEW_SECONDS`` covers their difference; a row with no usable time counts as this run's.
    """
    updated = _updated_on(meta)
    return updated is not None and updated < as_utc(sync.started_at).timestamp() - CLOCK_SKEW_SECONDS


def _stalled(meta: IndexMeta, seconds: int) -> bool:
    """True when the platform's meta row stopped being updated (the indexer task died
    without reaching a terminal state)."""
    import time
    updated = _updated_on(meta)
    return updated is not None and (time.time() - updated) > seconds


def _index_updated_at(meta: IndexMeta) -> str | None:
    """The time of the last index run as ISO text; None when the platform gave none."""
    updated = _updated_on(meta)
    try:
        return dt.datetime.fromtimestamp(updated, dt.UTC).isoformat() if updated is not None else None
    except (OverflowError, OSError, ValueError):
        return None


def _report_text(meta: IndexMeta) -> str:
    report = meta.report
    if isinstance(report, dict):
        return str(report.get("error") or report.get("message") or report)[:300]
    return str(report or "")[:300]


def source_to_dict(source: Source) -> dict[str, Any]:
    return {
        "id": source.id, "type": source.type, "name": source.name, "role": source.role, "enabled": source.enabled,
        "toolkit_id": source.toolkit_id, "index_name": source.index_name, "sync_state": source.sync_state,
        "status": source.status, "error": source.error, "item_count": source.item_count,
        "last_sync_at": source.last_sync_at.isoformat() if source.last_sync_at else None,
        "last_sync_report": source.last_sync_report, "bucket": (source.scope or {}).get("bucket"),
        "created_at": source.created_at.isoformat() if source.created_at else None,
        "status_line": status_line(source), "syncing": is_syncing(source), "settings": _settings_view(source),
        "toolkit_indexed_at": (source.last_sync_report or {}).get("index_updated_at"),
        "credential": ({"elitea_title": source.credential_ref, "label": source.credential_ref}
                       if source.credential_ref else None),
    }


def _settings_view(source: Source) -> dict[str, Any]:
    """Only the fields a client may set, per type; never the toolkit's own settings."""
    scope = source.scope or {}
    # The clean-index marker is internal and never listed here.
    if source.type == SOURCE_TYPE_SHAREPOINT:
        return {**{key: scope.get(key) or "" for key in SHAREPOINT_SETTINGS}, "file_types": list(scope.get("file_types") or [])}
    if source.type == SOURCE_TYPE_CONFLUENCE:
        return {"space_key": scope.get("space_key") or "", "page_ids": list(scope.get("page_ids") or []),
                "include_children": bool(scope.get("include_children"))}
    if source.type == SOURCE_TYPE_JIRA:
        return {"project_key": scope.get("project_key") or "", "jql": scope.get("jql") or ""}
    if source.type == SOURCE_TYPE_OTHER_TOOLKIT:
        return {"toolkit_id": source.toolkit_id, "index_name": source.index_name}
    return {}


def _error_text(exc: Exception) -> str:
    """What a failed sync stores on the source: user text for our errors, a kind for the rest.

    The source row is shown to every project member, so platform text stays in the log.
    """
    if isinstance(exc, SourceError):
        return str(exc)
    if isinstance(exc, PlatformError):
        log.warning("sync could not start: %s: %s", exc.kind, exc.detail)
        return f"the platform refused the sync ({exc.kind})"
    log.warning("sync could not start: %s", type(exc).__name__)
    return "the sync failed unexpectedly"


def _check_invocation(invocation: ToolInvocation, refusal: str) -> None:
    if invocation.requires_authorization:
        raise SourceError(SIGN_IN_HINT)
    if invocation.success is False:
        raise PlatformError(invocation.error or refusal, kind="tool_failed")


def _listing_rows(result: Any, *, strict: bool = False) -> list[Any]:
    """The rows of a listing result (a list, or JSON text of one), before any row is dropped.

    ``strict`` raises for any other reply, so it is not read as an empty listing. Without it a dict may
    hold the list under ``files`` or ``items``, and the rest counts as no rows.
    """
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            result = None
    if strict and not isinstance(result, list):
        raise PlatformError("the listing reply is not a list of rows", kind="bad_payload")
    if isinstance(result, dict):
        result = result.get("files") or result.get("items") or []
    return result if isinstance(result, list) else []


def _sharepoint_entries(rows: list[Any]) -> list[dict[str, Any]]:
    """Catalog entries from the rows of a listing; a row without a name or a key is dropped."""
    entries = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        name = str(row.get("Name") or row.get("name") or "").strip()
        key = str(row.get("Path") or row.get("path") or name).strip()
        if not name or not key:
            continue
        category = _category_value(row.get("category"))
        link = row.get("Link") or row.get("link")
        url = None
        with contextlib.suppress(ValueError):     # a host that does not parse leaves the item without a link
            url = link.strip() if safe_link(link) else None
        # The id of the document is how the "related documents" of another document name it.
        doc_id = clean_text(str(row.get("id") or ""), 255)
        entries.append({"key": key[:1024], "name": name[:1024], "url": url,
                        "version": str(row.get("Modified") or row.get("modified") or "")[:255],
                        "metadata": {**({"category": category} if category else {}),
                                     **({"doc_id": doc_id} if doc_id else {})}})
    return entries


def _jira_entries(rows: list[Any]) -> list[dict[str, Any]]:
    """Catalog entries from the issues of a search; a row without a key is dropped."""
    entries = []
    for row in map(_as_dict, rows):
        key = str(row.get("key") or "").strip()
        if not key:
            continue
        summary = str(row.get("summary") or "").strip()
        link = row.get("url")
        url = None
        with contextlib.suppress(ValueError):     # a host that does not parse leaves the item without a link
            url = link.strip() if safe_link(link) else None
        entries.append({"key": key[:1024], "name": (f"{key}: {summary}" if summary else key)[:1024], "url": url,
                        "version": str(row.get("updated") or "")[:255], "metadata": _jira_facts(row)})
    return entries


def _jira_key(value: Any) -> str:
    """An issue key read from free text; empty when it has another shape."""
    key = value.strip() if isinstance(value, str) else ""
    return key if len(key) <= 255 and _JIRA_KEY.match(key) else ""


def _jira_facts(row: dict[str, Any]) -> dict[str, Any]:
    """Parent, components and linked issue keys of a search row; a fact the row does not show is left out."""
    links = row.get("related_issues")
    links = links if isinstance(links, list) else [links]
    components = row.get("components")
    components = components if isinstance(components, list) else []
    facts = {
        "parent": _jira_key(_as_dict(row.get("parent")).get("key")),
        "components": list(dict.fromkeys(filter(None, (
            clean_text(_as_dict(item).get("name"), 255) for item in components))))[:MAX_LISTING_LINKS],
        "links": list(dict.fromkeys(filter(None, (
            _jira_key(_as_dict(item).get("key")) for item in links))))[:MAX_LISTING_LINKS],
    }
    return {name: value for name, value in facts.items() if value}


def _confluence_entries(rows: list[Any], base: Any) -> tuple[list[dict[str, Any]], set[str]]:
    """Catalog entries and restricted page keys from the pages of one search reply.

    A row without an id is dropped. A page is restricted unless the row shows its parents, and shows for the
    page and for every parent that no user or group restriction limits who reads it: a parent's restriction
    holds for its child pages, and restricted content must be neither indexed nor named. An open row
    without a title is dropped.
    """
    entries, restricted = [], set()
    for row in map(_as_dict, rows):
        key = str(row.get("id") or "").strip()
        if not key:
            continue
        parents = row.get("ancestors")
        if not isinstance(parents, list) or any(
                _as_dict(_as_dict(_as_dict(_as_dict(_as_dict(page).get("restrictions")).get("read"))
                                  .get("restrictions")).get(kind)).get("results") != []
                for page in (row, *parents) for kind in ("user", "group")):
            restricted.add(key[:1024])
            continue
        name = str(row.get("title") or "").strip()
        if not name:
            continue
        webui = _as_dict(row.get("_links")).get("webui")
        # Only a path is added to the base, so a row cannot name another host.
        link = base + webui if isinstance(base, str) and isinstance(webui, str) and webui.startswith("/") else None
        number = _as_dict(row.get("version")).get("number")
        url = None
        with contextlib.suppress(ValueError):     # a host that does not parse leaves the item without a link
            url = link.strip() if safe_link(link) else None
        # The ancestors run from the root down, so the last one is the parent page.
        parent_id = clean_text(str(_as_dict(parents[-1]).get("id") or "") if parents else "", 1024)
        entries.append({"key": key[:1024], "name": name[:1024], "url": url,
                        "version": "" if number is None else str(number)[:255],
                        "metadata": {"parent_id": parent_id} if parent_id else {}})
    return entries, restricted


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _topic_prompt_version(session: Session, project_id: int) -> int:
    """The version of the topic prompt in use, the shipped one or the override of the project."""
    return prompt_version(next(row["value"] for row in effective_settings(session, project_id)
                               if row["key"] == "prompt.topics"))


@dataclass(frozen=True)
class CatalogDiff:
    """What a listing changes in the catalog: the listed entries once each, and the keys that moved."""

    entries: list[dict[str, Any]]
    added: list[str]
    changed: list[str]
    removed: list[str]

    @property
    def seen(self) -> int:
        return len(self.entries)


def diff_catalog(existing: Mapping[str, tuple[str | None, bool]], entries: Sequence[dict[str, Any]]) -> CatalogDiff:
    """Compare a listing with catalog rows; pure, so the catalog write and the uploaded files check agree.

    ``existing`` maps each item key to its stored version and whether the row is live. A key that is not
    stored is added; a stored key with another version is changed (also a removed row that comes back with
    another version); a live row whose key is not listed is removed. The first entry of a repeated key wins.
    """
    listed: dict[str, dict[str, Any]] = {}
    for entry in entries:
        listed.setdefault(entry["key"], entry)
    added = [key for key in listed if key not in existing]
    changed = [key for key, entry in listed.items() if key in existing and existing[key][0] != entry["version"]]
    removed = [key for key, (_, live) in existing.items() if live and key not in listed]
    return CatalogDiff(list(listed.values()), added, changed, removed)


def uploaded_entries(files: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Catalog entries of a bucket listing; a file without a name is dropped. The version is its change mark."""
    entries = []
    for file in files:
        name = str(file.get("name") or file.get("key") or "")
        if name:
            entries.append({"key": name, "name": name, "url": None, "metadata": {"size": file.get("size")},
                            "version": str(file.get("modified") or file.get("updated_on") or file.get("size") or "")})
    return entries


def parse_change_report(result: Any) -> tuple[str, dict[str, Any]]:
    """The decision and the stored summary of a ``check_for_changes`` reply (a dict, or JSON text of one).

    Raises ``SourceError`` for a reply that cannot be trusted: not a report, another schema version, a status
    that is ``incomplete`` or unknown, or a listing the tool marks as not complete.
    """
    if isinstance(result, str):
        with contextlib.suppress(ValueError):
            result = json.loads(result)
    if not isinstance(result, dict):
        raise SourceError("the change check gave no report")
    if result.get("schema_version") != CHECK_SCHEMA_VERSION:
        raise SourceError("the change check report has an unknown version")
    status = result.get("status")
    decision = CHECK_DECISIONS.get(status) if isinstance(status, str) else None
    if decision is None or result.get("listing_complete") is False:
        reason = str(result.get("reason") or "")[:MAX_CHECK_TEXT]
        raise SourceError(f"the change check could not finish: {reason or status}")
    counts = {key: value for key, value in _as_dict(result.get("counts")).items()
              if isinstance(value, int) and not isinstance(value, bool)}
    warnings = result.get("warnings")
    check: dict[str, Any] = {"status": status, "listing_complete": True, "counts": counts}
    if isinstance(warnings, list) and warnings:
        check["warnings"] = [str(item)[:MAX_CHECK_TEXT] for item in warnings[:MAX_CHECK_WARNINGS]]
    return decision, check


def _check_listed(call: Callable, target: str, *, trigger: str, source_type: str) -> tuple[str, dict[str, Any]]:
    """Ask the toolkit what changed in the index ``target``: ``(decision, check)``.

    A check that cannot run raises for a run, so the run keeps its index. For "Sync now" it gives the decision
    of a sync with no check: SharePoint adds only, Confluence and Jira rebuild.
    """
    try:
        return parse_change_report(call(CHECK_TOOL, {"index_name": target}))
    except (PlatformError, SourceError) as exc:
        if trigger == TRIGGER_RUN:
            raise
        decision = DECISION_ADD_ONLY if source_type == SOURCE_TYPE_SHAREPOINT else DECISION_CLEAN
        return decision, {"status": "check_failed", "reason": _error_text(exc)[:MAX_CHECK_TEXT]}


def is_check_trouble(exc: Exception) -> bool:
    """A platform or source problem while the run could not yet tell whether the source changed.

    An expired credential or a used-up budget is not one: it reaches the stage unchanged, so the run pauses.
    """
    return (isinstance(exc, (PlatformError, SourceError)) and not isinstance(exc, SyncRunning)
            and not isinstance(exc, (CredentialExpired, BudgetExceeded)))


def _confluence_cql(scope: dict[str, Any]) -> str:
    """The search of a Confluence scope, built only from values that passed their shape check."""
    if scope.get("space_key"):
        return f'space = "{scope["space_key"]}" AND type = page'
    ids = ",".join(scope.get("page_ids") or [])
    if scope.get("include_children"):
        return f"type = page AND (id in ({ids}) OR ancestor in ({ids}))"
    return f"type = page AND id in ({ids})"


def _effective_jql(scope: dict[str, Any]) -> str:
    """The project, narrowed by the user's filter when there is one."""
    project = f'project = "{scope.get("project_key")}"'
    return f"{project} AND ({scope['jql']})" if scope.get("jql") else project


def _confluence_search_reply(text: Any) -> dict[str, Any]:
    """The JSON body of the generic Confluence tool's text reply, ``HTTP: GET<url> -> <status><reason><body>``.

    A refusal names the status only, never the body.
    """
    found = _HTTP_STATUS.search(text) if isinstance(text, str) else None
    if not found:
        raise PlatformError("the Confluence search reply has no HTTP status", kind="bad_payload")
    status, body = found.group(1), None
    start = text.find("{", found.end())
    if status == "200" and start >= 0:
        try:
            body = json.loads(text[start:])
        except ValueError:
            body = None
    if not isinstance(body, dict) or not isinstance(body.get("results"), list):
        raise PlatformError(f"the Confluence search failed with HTTP {status}", kind="tool_failed")
    return body


def _next_paging(link: Any) -> dict[str, str]:
    """The paging position of a ``_links.next`` address; its path and search text are never followed.

    An address that is not text or does not parse gives no position."""
    query: dict[str, list[str]] = {}
    if isinstance(link, str):
        with contextlib.suppress(ValueError):
            query = parse_qs(urlparse(link).query)
    return {key: query[key][0] for key in ("start", "cursor") if key in query}


def _category_value(value: Any) -> str | None:
    """One category text from a library column: text is trimmed, a number becomes text, a
    multi-choice list gives its first non-empty value. The result is cut to the filter limit."""
    if isinstance(value, list):
        value = next((v for v in value if _category_value(v)), None)
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        value = str(value)
    if not isinstance(value, str):
        return None
    return value.strip()[:MAX_CATEGORY_VALUE].strip() or None


def like_pattern(q: str) -> str:
    """``%q%`` for a LIKE with ``\\`` as the escape: the user's ``%``, ``_`` and ``\\`` match themselves."""
    return "%" + q.lower().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"


def validate_catalog_query(args: Any) -> tuple[str, str]:
    q, category = (args.get("q") or "").strip(), (args.get("category") or "").strip()
    if len(q) > MAX_CATALOG_QUERY:
        raise SourceError(f"q is at most {MAX_CATALOG_QUERY} characters")
    if len(category) > MAX_SOURCE_NAME:
        raise SourceError(f"category is at most {MAX_SOURCE_NAME} characters")
    return q, category


def search_catalog(session: Session, project_id: int, source: Source, *, q: str, category: str,
                   limit: int, offset: int) -> dict[str, Any]:
    """Live catalog rows of one source, filtered by a name fragment and an exact category."""
    category_of = CatalogItem.metadata_["category"].as_string()
    live = scoped_select(CatalogItem, project_id, CatalogItem.source_id == source.id, CatalogItem.removed_at.is_(None))
    found = live
    if q:
        found = found.where(func.lower(CatalogItem.name).like(like_pattern(q), escape="\\"))
    if category:
        found = found.where(category_of == category)
    total = session.execute(select(func.count()).select_from(found.subquery())).scalar_one()
    rows = session.execute(found.order_by(func.lower(CatalogItem.name), CatalogItem.id).limit(limit).offset(offset)).scalars().all()
    # Order before the limit, so a source with more categories shows the same first ones every time.
    categories = session.execute(live.with_only_columns(distinct(category_of)).where(category_of.is_not(None))
                                 .order_by(category_of).limit(MAX_CATEGORIES)).scalars().all()
    return {
        "items": [{"id": r.id, "key": r.item_key, "name": r.name, "url": r.url, "version": r.version,
                   "category": (r.metadata_ or {}).get("category")} for r in rows],
        "total": int(total), "categories": sorted(c for c in categories if c),
    }


def apply_settings(source: Source, settings: dict[str, Any]) -> set[str]:
    """Store validated settings on the source; returns the names that really changed.

    The same page ids in another order are no change: the order selects nothing.
    """
    scope = dict(source.scope or {})
    changed: set[str] = set()
    for key, value in settings.items():
        if key == "credential":
            old = source.credential_ref
            source.credential_ref = value
        elif key in ("toolkit_id", "index_name"):
            old = getattr(source, key)
            setattr(source, key, value)
        else:
            old = scope.get(key)
            scope[key] = value
        if key == "page_ids":
            old, value = sorted(old or []), sorted(value)
        if (old or "") != (value or ""):   # an unset path and an empty one are the same setting
            changed.add(key)
    source.scope = scope
    return changed


def validate_new_source(payload: Any, extra_hosts: Sequence[str] = ()) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise SourceError("body must be a JSON object")
    unknown = set(payload) - {"name", "type", "role", "settings"}
    if unknown:
        raise SourceError(f"unknown fields: {sorted(unknown)}")
    source_type = payload.get("type", SOURCE_TYPE_UPLOADED_FILES)
    if source_type not in SETTING_FIELDS:
        raise SourceError(f"type must be one of {sorted(SETTING_FIELDS)}")
    return {"name": _valid_name(payload.get("name")), "type": source_type,
            "role": _valid_role(payload.get("role", "primary")),
            "settings": _valid_settings(source_type, payload.get("settings"), partial=False,
                                        extra_hosts=extra_hosts)}


def validate_source_patch(payload: Any, source_type: str, extra_hosts: Sequence[str] = ()) -> dict[str, Any]:
    """Body of ``PATCH /sources/{id}``: name, role, enabled and the settings of the source's type."""
    if not isinstance(payload, dict):
        raise SourceError("body must be a JSON object")
    if "type" in payload:
        raise SourceError("the type of a source cannot change; add a new source")
    unknown = set(payload) - {"name", "role", "enabled", "settings"}
    if unknown:
        raise SourceError(f"unknown fields: {sorted(unknown)}")
    data: dict[str, Any] = {}
    if "name" in payload:
        data["name"] = _valid_name(payload["name"])
    if "role" in payload:
        data["role"] = _valid_role(payload["role"])
    if "enabled" in payload:
        if not isinstance(payload["enabled"], bool):
            raise SourceError("enabled must be true or false")
        data["enabled"] = payload["enabled"]
    if "settings" in payload:
        data["settings"] = _valid_settings(source_type, payload["settings"], partial=True, extra_hosts=extra_hosts)
    if not data:
        raise SourceError("nothing to change")
    return data


def _valid_name(name: Any) -> str:
    if not isinstance(name, str) or not name.strip() or len(name) > MAX_SOURCE_NAME:
        raise SourceError("name is required (at most 255 characters)")
    return name.strip()


def _valid_role(role: Any) -> str:
    if role not in ("primary", "additional"):
        raise SourceError("role must be primary or additional")
    return role


def _valid_text(field: str, value: Any, limit: int, *, required: bool) -> str:
    if value is None or value == "":
        if required:
            raise SourceError(f"{field} is required")
        return ""
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise SourceError(f"{field} must be text of at most {limit} characters")
    return value.strip()


def _valid_file_types(value: Any) -> list[str]:
    """A list of extensions the indexers read, each once. An empty list means every type."""
    if not isinstance(value, list):
        raise SourceError("file_types must be a list of file extensions")
    for item in value:
        if not isinstance(item, str) or item not in SHAREPOINT_FILE_TYPES:
            raise SourceError("file_types holds a type that cannot be indexed")
    if len(set(value)) != len(value):
        raise SourceError("file_types lists a type twice")
    return list(value)


def _valid_space_key(value: Any) -> str:
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > MAX_SPACE_KEY or not _SPACE_KEY.fullmatch(value):
        raise SourceError("space_key must be a space key (letters, digits, _ or -), or ~ and a user name")
    return value


def _valid_page_ids(value: Any) -> list[str]:
    """Page numbers as text, each once. An empty list means the source is not a set of pages."""
    if (not isinstance(value, list) or len(value) > MAX_PAGE_IDS
            or not all(isinstance(item, str) and _PAGE_ID.fullmatch(item) for item in value)):
        raise SourceError(f"page_ids must be a list of at most {MAX_PAGE_IDS} page numbers")
    if len(set(value)) != len(value):
        raise SourceError("page_ids lists a page twice")
    return list(value)


def _check_confluence_scope(scope: dict[str, Any]) -> None:
    """One of the two scopes, and child pages only with a page list."""
    if bool(scope.get("space_key")) == bool(scope.get("page_ids")):
        raise SourceError("give either space_key or page_ids")
    if scope.get("include_children") and not scope.get("page_ids"):
        raise SourceError("include_children needs page_ids")


def _valid_jql(value: Any) -> str:
    """An optional filter. It must stay inside the brackets that _effective_jql puts around it."""
    if value is None or value == "":
        return ""
    if not isinstance(value, str) or len(value) > MAX_JQL or any(unicodedata.category(c) == "Cc" for c in value):
        raise SourceError(f"jql must be one line of at most {MAX_JQL} characters")
    value = value.strip()   # checked after the trim: a trimmed text must not end in a lone backslash
    depth, quote, escaped = 0, "", False
    for char in value:
        if escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif quote:
            if char == quote:
                quote = ""
        elif char in "\"'":
            quote = char
        elif char in "()":
            depth += 1 if char == "(" else -1
            if depth < 0:
                break
    if depth or quote or escaped:
        raise SourceError("jql has a bracket, a quote or a backslash that is not closed")
    if _ORDER_BY.search(value):
        raise SourceError("jql must not hold ORDER BY")
    return value


def _is_sharepoint_host(host: str | None, extra_hosts: Sequence[str]) -> bool:
    """A host is allowed when it is a listed domain or a subdomain of one. The platform calls this
    address with a stored credential, so an arbitrary host would be a way to send it elsewhere."""
    if not host:
        return False
    host = host.lower().rstrip(".")
    return any(host == domain or host.endswith("." + domain) for domain in (*SHAREPOINT_DOMAINS, *extra_hosts))


def _valid_settings(source_type: str, settings: Any, *, partial: bool,
                    extra_hosts: Sequence[str] = ()) -> dict[str, Any]:
    """Settings of one source type. A new source needs its required fields; a PATCH only checks those it sends."""
    if settings is None:
        settings = {}
    if not isinstance(settings, dict):
        raise SourceError("settings must be an object")
    unknown = set(settings) - SETTING_FIELDS[source_type]
    if unknown:
        raise SourceError(f"unknown settings for {source_type}: {sorted(unknown)}")
    out: dict[str, Any] = {}
    if source_type == SOURCE_TYPE_CONFLUENCE:
        if "space_key" in settings:
            out["space_key"] = _valid_space_key(settings["space_key"])
        if "page_ids" in settings:
            out["page_ids"] = _valid_page_ids(settings["page_ids"])
        if "include_children" in settings:
            if not isinstance(settings["include_children"], bool):
                raise SourceError("include_children must be true or false")
            out["include_children"] = settings["include_children"]
        if not partial:   # a PATCH is checked against the stored scope, in _check_settings
            _check_confluence_scope(out)
    elif source_type == SOURCE_TYPE_JIRA:
        if "project_key" in settings or not partial:
            project_key = settings.get("project_key")
            if not isinstance(project_key, str) or not _PROJECT_KEY.fullmatch(project_key):
                raise SourceError("project_key must be a Jira project key: an uppercase letter, then 1 to 49 "
                                  "uppercase letters, digits or _")
            out["project_key"] = project_key
        if "jql" in settings:
            out["jql"] = _valid_jql(settings["jql"])
    elif source_type == SOURCE_TYPE_SHAREPOINT:
        for field in SHAREPOINT_SETTINGS:
            required = field == "site_url" and not partial
            if field in settings or required:
                out[field] = _valid_text(field, settings.get(field), MAX_SETTING, required=required or field == "site_url")
        if "site_url" in out:
            parsed = urlparse(out["site_url"])
            if parsed.scheme != "https" or not parsed.netloc:
                raise SourceError("site_url must be an https:// address")
            # urlparse and the HTTP client read a backslash differently, so a backslash or a user name
            # in the address could name one host here and send the credential to another.
            if "\\" in out["site_url"] or parsed.username is not None or parsed.password is not None \
                    or not _is_sharepoint_host(parsed.hostname, extra_hosts):
                raise SourceError("site_url must be a SharePoint address (for example https://company.sharepoint.com/sites/team)")
        if "category_field" in out and out["category_field"] and not _CATEGORY_FIELD.match(out["category_field"]):
            raise SourceError("category_field must be a column name of up to 64 letters, digits, spaces, _, - or .")
        if "file_types" in settings:
            out["file_types"] = _valid_file_types(settings["file_types"])
    elif source_type == SOURCE_TYPE_OTHER_TOOLKIT:
        if "toolkit_id" in settings or not partial:
            toolkit_id = settings.get("toolkit_id")
            if not isinstance(toolkit_id, int) or isinstance(toolkit_id, bool) or not 0 < toolkit_id <= MAX_ID:
                raise SourceError("toolkit_id must be a toolkit number")
            out["toolkit_id"] = toolkit_id
        if "index_name" in settings or not partial:
            out["index_name"] = _valid_text("index_name", settings.get("index_name"), MAX_INDEX_COLUMN, required=True)
    if source_type in LISTED_TYPES and ("credential" in settings or not partial):
        out["credential"] = _valid_text("credential", settings.get("credential"), MAX_CREDENTIAL_TITLE, required=True)
    return out
