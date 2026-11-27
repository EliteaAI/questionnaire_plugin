"""In-memory stand-in for ``PlatformClient`` used by tests of the provider.

Same public methods and signatures as the real client. Every call is recorded in
``calls`` as ``(method, kwargs)`` (``project_id`` included). Set ``fail_with`` to make
calls raise, optionally only for the method names in ``fail_on``.
"""

from __future__ import annotations

import time
from collections import defaultdict
from typing import IO, Any, Callable

from .client import (
    DEFAULT_MAX_DOWNLOAD_BYTES,
    DEFAULT_MAX_UPLOAD_BYTES,
    IndexMeta,
    ProjectBudget,
    SearchHit,
    ToolInvocation,
    ToolkitsPage,
    _data_size,
    _file_name,
    _int_id,
    normalize_bucket_name,
    wait_for_terminal,
)
from .errors import NotFound, PlatformError


class FakePlatformClient:
    """Configurable in-memory platform."""

    def __init__(
        self,
        *,
        search_results: list[SearchHit | dict] | None = None,
        index_states: dict[int, list[str | IndexMeta]] | None = None,
        tool_results: dict[str, Any] | None = None,
        budget: ProjectBudget | None = None,
        models: list[dict] | None = None,
        configurations: list[dict] | None = None,
        embedding_model: str | None = "text-embedding-3-small",
        llm_model: str | None = "fake-default-model",
        fail_with: PlatformError | None = None,
        fail_on: set[str] | None = None,
        max_download_bytes: int = DEFAULT_MAX_DOWNLOAD_BYTES,
        max_upload_bytes: int = DEFAULT_MAX_UPLOAD_BYTES,
    ) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.toolkits: dict[int, dict[str, Any]] = {}
        self.search_results: list[SearchHit | dict] = list(search_results or [])
        self.index_states: dict[int, list[str | IndexMeta]] = {k: list(v) for k, v in (index_states or {}).items()}
        self.tool_results: dict[str, Any] = dict(tool_results or {})
        self.budget: ProjectBudget = budget or ProjectBudget(
            monthly_limit=None, effective_limit=None, limit_source="unlimited", spent=0.0
        )
        self.models: list[dict] = list(models or [])
        self.configurations: list[dict] = list(configurations if configurations is not None else [
            {"id": 1, "type": "pgvector", "section": "vectorstorage", "elitea_title": "fake-pgvector",
             "label": "fake-pgvector", "project_id": 1, "shared": False},
        ])
        self.embedding_model = embedding_model
        self.llm_model = llm_model
        self.fail_with = fail_with
        self.fail_on = fail_on
        # buckets[project_id][bucket][filename] -> bytes
        self.buckets: dict[int, dict[str, dict[str, bytes]]] = defaultdict(dict)
        self._max_download = max_download_bytes
        self._max_upload = max_upload_bytes
        self._next_toolkit_id = 1
        self._next_task = 1
        self.started_tasks: list[tuple[str, Any, dict]] = []
        self.closed = False

    # ---- plumbing

    def _enter(self, method: str, /, **kwargs: Any) -> None:
        self.calls.append((method, kwargs))
        if self.fail_with is not None and (self.fail_on is None or method in self.fail_on):
            raise self.fail_with

    def __enter__(self) -> "FakePlatformClient":
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.close()

    def close(self) -> None:
        self.closed = True

    # ---- toolkits

    def list_toolkits(
        self, project_id: int, *, application: bool | None = None, page: int = 1, page_size: int = 100
    ) -> ToolkitsPage:
        self._enter("list_toolkits", project_id=project_id, application=application, page=page, page_size=page_size)
        _int_id(project_id, "project_id")
        rows = [t for t in self.toolkits.values() if t["project_id"] == project_id]
        if application is not None:
            rows = [t for t in rows if bool(t.get("application", False)) == application]
        start = (page - 1) * page_size
        return ToolkitsPage(items=[dict(t) for t in rows[start:start + page_size]], total=len(rows))

    def create_toolkit(self, project_id: int, *, toolkit_type: str, name: str, settings: dict) -> dict:
        self._enter("create_toolkit", project_id=project_id, toolkit_type=toolkit_type, name=name, settings=settings)
        _int_id(project_id, "project_id")
        toolkit_id = self._next_toolkit_id
        self._next_toolkit_id += 1
        row = {"id": toolkit_id, "project_id": project_id, "type": toolkit_type, "name": name, "settings": settings,
               "author_id": 1, "meta": {}}
        self.toolkits[toolkit_id] = row
        return dict(row)

    def get_toolkit(self, project_id: int, toolkit_id: int, *, expand: bool = False) -> dict:
        self._enter("get_toolkit", project_id=project_id, toolkit_id=toolkit_id, expand=expand)
        row = self.toolkits.get(toolkit_id)
        if row is None or row["project_id"] != project_id:
            raise NotFound(f"No such tool with id {toolkit_id}", status=400)
        out = {**row, "settings": dict(row.get("settings") or {})}
        if expand and isinstance(out["settings"].get("pgvector_configuration"), dict):
            out["settings"]["pgvector_configuration"] = {
                **out["settings"]["pgvector_configuration"], "connection_string": "postgresql://fake/pgvector",
            }
        return out

    def update_toolkit(self, project_id: int, toolkit_id: int, *, current: dict, settings: dict) -> dict:
        self._enter("update_toolkit", project_id=project_id, toolkit_id=toolkit_id, current=current, settings=settings)
        _int_id(toolkit_id, "toolkit_id")
        row = self.toolkits.get(toolkit_id)
        if row is None or row["project_id"] != project_id:
            raise NotFound(f"No such tool with id {toolkit_id}", status=400)
        # the platform refuses a PUT body without the type and the author
        if not current.get("type") or not isinstance(current.get("author_id"), int):
            raise PlatformError("the toolkit row has no type, name or author", kind="bad_payload")
        row["name"] = current["name"]
        row["settings"] = settings
        return dict(row)

    def delete_toolkit(self, project_id: int, toolkit_id: int) -> None:
        self._enter("delete_toolkit", project_id=project_id, toolkit_id=toolkit_id)
        row = self.toolkits.get(toolkit_id)
        if row is None or row["project_id"] != project_id:
            raise NotFound(f"No such tool with id {toolkit_id}", status=400)
        del self.toolkits[toolkit_id]

    def list_configurations(self, project_id: int, *, type: str | None = None, include_shared: bool = True) -> list[dict]:
        self._enter("list_configurations", project_id=project_id, type=type, include_shared=include_shared)
        rows = [c for c in self.configurations if type is None or c.get("type") == type]
        return [dict(c) for c in rows]

    def default_embedding_model(self, project_id: int) -> str | None:
        self._enter("default_embedding_model", project_id=project_id)
        return self.embedding_model

    def test_toolkit_tool(
        self,
        project_id: int,
        *,
        toolkit_config: dict,
        tool_name: str,
        tool_params: dict,
        await_response: bool = False,
        llm_model: str | None = None,
        llm_settings: dict | None = None,
        mcp_tokens: dict | None = None,
    ) -> ToolInvocation:
        self._enter(
            "test_toolkit_tool",
            project_id=project_id,
            toolkit_config=toolkit_config,
            tool_name=tool_name,
            tool_params=tool_params,
            await_response=await_response,
            llm_model=llm_model,
            llm_settings=llm_settings,
            mcp_tokens=mcp_tokens,
        )
        if not await_response:
            task_id = f"fake-task-{self._next_task}"
            self._next_task += 1
            self.started_tasks.append((tool_name, toolkit_config.get("toolkit_id", toolkit_config.get("id")), dict(tool_params)))
            return ToolInvocation(task_id=task_id)
        outcome = self.tool_results.get(tool_name)
        if callable(outcome):
            # A test hook: runs inside the call, so it can act while the platform "works".
            outcome = outcome(toolkit_config, tool_params)
        if isinstance(outcome, ToolInvocation):
            return outcome
        return ToolInvocation(success=True, result=outcome, execution_time_seconds=0.0)

    # ---- index

    def index_meta(self, project_id: int, toolkit_id: int, *, index_name: str | None = None) -> IndexMeta:
        self._enter("index_meta", project_id=project_id, toolkit_id=toolkit_id, index_name=index_name)
        seq = self.index_states.get(toolkit_id)
        if not seq:
            return IndexMeta(state="not_found", index_name=index_name)
        item = seq.pop(0) if len(seq) > 1 else seq[0]
        if isinstance(item, IndexMeta):
            return item
        return IndexMeta(state=str(item).lower(), index_name=index_name)

    def list_index_metas(self, project_id: int, toolkit_id: int) -> list[IndexMeta]:
        self._enter("list_index_metas", project_id=project_id, toolkit_id=toolkit_id)
        return [item if isinstance(item, IndexMeta) else IndexMeta(state=str(item).lower())
                for item in self.index_states.get(toolkit_id, [])]

    def wait_for_index(
        self,
        project_id: int,
        toolkit_id: int,
        *,
        index_name: str | None = None,
        poll_seconds: float = 5.0,
        timeout_seconds: float = 3600.0,
        sleep: Callable[[float], None] = time.sleep,
        deadline_clock: Callable[[], float] = time.monotonic,
    ) -> IndexMeta:
        self._enter("wait_for_index", project_id=project_id, toolkit_id=toolkit_id, index_name=index_name)
        return wait_for_terminal(
            lambda: self.index_meta(project_id, toolkit_id, index_name=index_name),
            poll_seconds=poll_seconds,
            timeout_seconds=timeout_seconds,
            sleep=sleep,
            deadline_clock=deadline_clock,
        )

    def search_index(
        self,
        project_id: int,
        *,
        toolkit_config: dict,
        query: str,
        index_name: str,
        filter: dict | None = None,
        search_top: int = 10,
        cut_off: float | None = None,
        full_text_search: dict | None = None,
        extended: bool = False,
    ) -> list[SearchHit]:
        self._enter(
            "search_index",
            project_id=project_id,
            toolkit_config=toolkit_config,
            query=query,
            index_name=index_name,
            filter=filter,
            search_top=search_top,
            cut_off=cut_off,
            full_text_search=full_text_search,
            extended=extended,
        )
        hits = [
            h if isinstance(h, SearchHit)
            else SearchHit(str(h.get("page_content", "")), dict(h.get("metadata") or {}), float(h.get("score", 0.0)))
            for h in self.search_results
        ]
        if cut_off is not None:
            hits = [h for h in hits if h.score >= cut_off]
        return hits[:search_top]

    # ---- artifacts

    def list_buckets(self, project_id: int) -> list[dict]:
        self._enter("list_buckets", project_id=project_id)
        return [{"name": name} for name in sorted(self.buckets[project_id])]

    def create_bucket(
        self,
        project_id: int,
        name: str,
        *,
        expiration_measure: str | None = None,
        expiration_value: int | None = None,
    ) -> dict:
        self._enter(
            "create_bucket",
            project_id=project_id,
            name=name,
            expiration_measure=expiration_measure,
            expiration_value=expiration_value,
        )
        bucket = normalize_bucket_name(name)
        if bucket in self.buckets[project_id]:
            raise PlatformError(f"Bucket with name {bucket} already exists", status=400, kind="bad_request")
        self.buckets[project_id][bucket] = {}
        return {"message": "Created", "id": f"p--{project_id}.{bucket}", "name": bucket}

    def ensure_bucket(self, project_id: int, name: str) -> str:
        self._enter("ensure_bucket", project_id=project_id, name=name)
        bucket = normalize_bucket_name(name)
        self.buckets[project_id].setdefault(bucket, {})
        return bucket

    def _bucket(self, project_id: int, bucket: str) -> dict[str, bytes]:
        files = self.buckets[project_id].get(bucket)
        if files is None:
            raise NotFound(f"bucket {bucket} not found", status=404)
        return files

    def list_artifacts(self, project_id: int, bucket: str) -> list[dict]:
        self._enter("list_artifacts", project_id=project_id, bucket=bucket)
        files = self._bucket(project_id, bucket)
        return [{"name": n, "size": len(d)} for n, d in sorted(files.items())]

    def upload_artifact(
        self,
        project_id: int,
        bucket: str,
        filename: str,
        data: bytes | IO[bytes],
        content_type: str = "application/octet-stream",
        *,
        overwrite: bool = True,
    ) -> dict:
        self._enter(
            "upload_artifact",
            project_id=project_id,
            bucket=bucket,
            filename=filename,
            content_type=content_type,
            overwrite=overwrite,
        )
        _file_name(filename)
        size = _data_size(data)
        if size is not None and size > self._max_upload:
            raise PlatformError("file too large", kind="payload_too_large", status=413)
        payload = bytes(data) if isinstance(data, (bytes, bytearray)) else data.read()
        files = self.buckets[project_id].setdefault(normalize_bucket_name(bucket), {})
        duplicate = filename in files
        if duplicate and not overwrite:
            raise PlatformError("file exists", status=409, kind="conflict")
        files[filename] = payload
        return {
            "message": "Overwritten" if duplicate else "Done",
            "ok": True,
            "filepath": f"{bucket}/{filename}",
            "bucket": bucket,
            "filename": filename,
            "size": len(payload),
        }

    def download_artifact(self, project_id: int, bucket: str, filename: str) -> bytes:
        self._enter("download_artifact", project_id=project_id, bucket=bucket, filename=filename)
        _file_name(filename)
        files = self._bucket(project_id, bucket)
        if filename not in files:
            raise NotFound("File was not found", status=400)
        if len(files[filename]) > self._max_download:
            raise PlatformError("file too large to download", kind="response_too_large")
        return files[filename]

    def delete_artifact(self, project_id: int, bucket: str, filename: str) -> None:
        self._enter("delete_artifact", project_id=project_id, bucket=bucket, filename=filename)
        _file_name(filename)
        self._bucket(project_id, bucket).pop(filename, None)

    # ---- budget and models

    def project_budget(self, project_id: int) -> ProjectBudget:
        self._enter("project_budget", project_id=project_id)
        return self.budget

    def default_llm_model(self, project_id: int) -> str | None:
        self._enter("default_llm_model", project_id=project_id)
        return self.llm_model

    def list_models(self, project_id: int, *, include_shared: bool = True, section: str = "llm") -> list[dict]:
        self._enter("list_models", project_id=project_id, include_shared=include_shared, section=section)
        return [dict(m) for m in self.models]
