"""The one place that applies ``project_id`` to queries and new rows (PLAN.md §3, §8).

API handlers and worker stages never write ``filter(Model.project_id == ...)``
themselves; they go through these helpers, and a test asserts that every mapped
table has a ``project_id`` column so nothing can fall outside the scope.
"""

from __future__ import annotations

from typing import Any, Type, TypeVar

from sqlalchemy import Select, select
from sqlalchemy.orm import Session

from .base import Base, ProjectScoped

M = TypeVar("M", bound=Base)


class ScopeError(ValueError):
    """A model without ``project_id`` was used with a scoped helper."""


def _check_scoped(model: Type[Base]) -> None:
    if not issubclass(model, ProjectScoped):
        raise ScopeError(f"{model.__name__} is not project scoped")


def _check_project_id(project_id: Any) -> int:
    if isinstance(project_id, bool) or not isinstance(project_id, int) or project_id <= 0:
        raise ScopeError("project_id must be a positive integer")
    return project_id


def scoped_select(model: Type[M], project_id: int, *criteria: Any) -> Select:
    """``select(model)`` restricted to ``project_id`` plus optional criteria."""
    _check_scoped(model)
    pid = _check_project_id(project_id)
    stmt = select(model).where(model.project_id == pid)
    if criteria:
        stmt = stmt.where(*criteria)
    return stmt


def scoped_query(session: Session, model: Type[M], project_id: int, *criteria: Any):
    """Legacy-style ``session.query(model)`` restricted to ``project_id``."""
    _check_scoped(model)
    pid = _check_project_id(project_id)
    query = session.query(model).filter(model.project_id == pid)
    if criteria:
        query = query.filter(*criteria)
    return query


def scoped_get(session: Session, model: Type[M], project_id: int, row_id: int) -> M | None:
    """Row by id inside the project, or ``None``. A foreign project's row is ``None``,
    so "not found" and "forbidden" look the same to the caller (no existence leak)."""
    _check_scoped(model)
    pid = _check_project_id(project_id)
    return session.execute(
        select(model).where(model.project_id == pid, model.id == int(row_id))
    ).scalar_one_or_none()


def new_scoped(model: Type[M], project_id: int, /, **values: Any) -> M:
    """Instantiate ``model`` with ``project_id`` set; refuses a conflicting value."""
    _check_scoped(model)
    pid = _check_project_id(project_id)
    if "project_id" in values and values["project_id"] != pid:
        raise ScopeError("project_id in values conflicts with the scope")
    values["project_id"] = pid
    return model(**values)


def unscoped_tables() -> list[str]:
    """Names of mapped tables without ``project_id``; the guard test expects ``[]``."""
    return sorted(
        mapper.class_.__tablename__
        for mapper in Base.registry.mappers
        if not issubclass(mapper.class_, ProjectScoped)
    )
