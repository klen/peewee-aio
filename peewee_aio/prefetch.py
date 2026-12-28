"""Async prefetch support for :class:`peewee_aio.Manager`."""

from __future__ import annotations

import operator
from collections.abc import Sequence
from functools import reduce
from typing import TYPE_CHECKING, Any

import peewee as pw
from peewee import (
    PREFETCH_TYPE,
    ModelAlias,
    PrefetchQuery,
    Query,
    is_model,  # type: ignore[]
)
from peewee import Model as PWModel

if TYPE_CHECKING:
    from .manager import Manager


def _is_limited(query: Any) -> bool:
    return isinstance(query, Query) and (
        getattr(query, "_limit", None) is not None or getattr(query, "_offset", None) is not None
    )


def _has_limit(sq: Any, subqueries: tuple[Any, ...]) -> bool:
    if _is_limited(sq):
        return True
    for subquery in subqueries:
        query = subquery[0] if isinstance(subquery, tuple) else subquery
        if _is_limited(query):
            return True
    return False


def _materialize(query: Query, pairs: Sequence, instances: Sequence) -> Query:
    """Build a WHERE over the parent keys already loaded, like peewee's MATERIALIZE."""
    exprs = []
    for col, key in pairs:
        keys = dict.fromkeys(inst.__data__.get(key.name) for inst in instances)
        keys.pop(None, None)
        exprs.append(col << list(keys))
    return query.where(reduce(operator.or_, exprs))


async def _prefetch_add_subquery(  # noqa: C901
    manager: Manager,
    sq: Query,
    subqueries: tuple[Any, ...],
    prefetch_type: int,
) -> tuple[list[PrefetchQuery], list[list[Any] | None]]:
    """Resolve prefetch dependencies without iterating a limited parent synchronously."""
    fixed_queries = [PrefetchQuery(sq)]
    loaded: list[list[Any] | None] = [None]

    for i, entry in enumerate(subqueries):
        if isinstance(entry, tuple):
            subquery, target_model = entry
        else:
            subquery, target_model = entry, None
        if (not isinstance(subquery, Query) and is_model(subquery)) or isinstance(
            subquery, ModelAlias
        ):
            subquery = subquery.select()
        subquery_model = subquery.model

        for j in reversed(range(i + 1)):
            fks = backrefs = pks = None
            fixed = fixed_queries[j]
            last_query = fixed.query
            last_model = last_obj = fixed.model
            if isinstance(last_model, ModelAlias):
                last_model = last_model.model
            rels = subquery_model._meta.model_refs.get(last_model, [])
            if rels:
                fks = [getattr(subquery_model, fk.name) for fk in rels]
                pks = [getattr(last_obj, fk.rel_field.name) for fk in rels]
            else:
                backrefs = subquery_model._meta.model_backrefs.get(last_model)
            if (fks or backrefs) and ((target_model is last_obj) or (target_model is None)):
                break
        else:
            tgt_err = f" using {target_model}" if target_model else ""
            raise AttributeError(
                f"Error: unable to find foreign key for query: {subquery}{tgt_err}"
            )

        dest = (last_obj,)
        if fks:
            assert pks is not None
            pairs = list(zip(fks, pks, strict=True))
            fields, is_backref = fks, False
        else:
            assert backrefs is not None
            pairs = [
                (
                    getattr(subquery_model, backref.rel_field.name),
                    getattr(last_obj, backref.name),
                )
                for backref in backrefs
            ]
            fields, is_backref = backrefs, True

        if last_query._limit is not None or last_query._offset is not None:
            strategy = PREFETCH_TYPE.MATERIALIZE
        else:
            strategy = prefetch_type

        if strategy == PREFETCH_TYPE.MATERIALIZE:
            instances = loaded[j]
            if instances is None:
                instances = await manager.run(last_query)
                loaded[j] = instances
            subquery = _materialize(subquery, pairs, instances)
        else:
            subquery = pw._relate(  # type: ignore[missing-attribute]
                subquery, last_query, pairs, strategy
            )

        fixed_queries.append(PrefetchQuery(subquery, fields, is_backref, dest))
        loaded.append(None)

    return fixed_queries, loaded


async def prefetch(  # noqa: C901
    manager: Manager, sq: Query, *subqueries: Any, **kwargs: Any
) -> Any:
    """Prefetch related objects for a query and its subqueries.

    Runs the base query plus one query per subquery and populates relation
    caches on the returned instances. Subqueries are matched in order and
    can be model classes or select queries. ``prefetch_type`` selects the
    strategy (`PREFETCH_TYPE.WHERE` by default).
    """
    if not subqueries:
        return await manager.run(sq)

    prefetch_type = kwargs.pop("prefetch_type", PREFETCH_TYPE.WHERE)
    if hasattr(pw, "_relate") and _has_limit(sq, subqueries):
        fixed_queries, loaded = await _prefetch_add_subquery(manager, sq, subqueries, prefetch_type)
    else:
        fixed_queries = pw.prefetch_add_subquery(  # type: ignore[missing-attribute]
            sq, subqueries, prefetch_type
        )
        loaded = [None] * len(fixed_queries)

    result = None
    deps: dict[PWModel, dict] = {}
    rel_map: dict[PWModel, list] = {}
    for idx, pq in reversed(list(enumerate(fixed_queries))):
        query_model = pq.model
        if pq.fields:
            for rel_model in pq.rel_models:
                rel_map.setdefault(rel_model, [])
                rel_map[rel_model].append(pq)

        id_map = deps.setdefault(query_model, {})
        has_relations = bool(rel_map.get(query_model))
        result = loaded[idx]
        if result is None:
            result = await manager.run(pq.query)
        for instance in result:
            if pq.fields:
                pq.store_instance(instance, id_map)
            if has_relations:
                for rel in rel_map[query_model]:
                    rel.populate_instance(instance, deps[rel.model])

    return result
