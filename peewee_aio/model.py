"""Async model classes and queries."""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Coroutine, Generator, Iterable
from typing import TYPE_CHECKING, Any, Generic, Literal, cast, overload

from peewee import (
    SQL,
    Case,
    ColumnBase,
    CompositeKey,
    Expression,
    Field,
    ForeignKeyField,
    Metadata,
    Model,
    ModelAlias,
    ModelBase,
    ModelCompoundSelectQuery,
    ModelDelete,
    ModelInsert,
    ModelRaw,
    ModelSelect,
    ModelUpdate,
    Node,
    Query,
    Table,
    chunked,
)

from .types import TV, TVAIOModel

if TYPE_CHECKING:
    from typing import Self

    from peewee_aio.fields import AIODeferredForeignKey, AIOForeignKeyField, GenericField

    from .manager import Manager


class AIOModelBase(ModelBase):
    inheritable = ModelBase.inheritable | {"manager"}

    def __new__(cls, name, bases, attrs):
        kls = super().__new__(cls, name, bases, attrs)
        meta = kls._meta  # type: ignore[missing-attribute]
        if getattr(kls, "_manager", None) and not meta.database:
            meta.database = kls._manager.pw_database

        return kls


class AIOModelAlias(ModelAlias, Generic[TVAIOModel]):
    def select(self, *selection: Any) -> AIOModelSelect[TVAIOModel]:
        return AIOModelSelect(self, selection)


class AIOModel(Model, metaclass=AIOModelBase):
    """Peewee model with awaitable class methods and queries."""

    if TYPE_CHECKING:
        _manager: Manager
        _meta: Metadata

        # Loaded relations cache and the row data the model was built from
        __rel__: dict[str, AIOModel]
        __data__: dict[str, Any]

        DoesNotExist: type[Exception]  # type: ignore[bad-override]

        # Support for dynamic attributes like `model.name_id`, `model.name_set`, etc
        def __getattr__(self, name: str) -> Any: ...

        def __setattr__(self, name: str, value: Any) -> None: ...

    # Class methods
    # -------------

    @classmethod
    async def create_table(cls, *, safe: bool = True, **kwargs: Any):  # type: ignore[bad-override]
        await cls._manager.create_tables(cls, safe=safe, **kwargs)

    @classmethod
    async def drop_table(cls, *, safe: bool = True, **kwargs: Any):  # type: ignore[bad-override]
        return await cls._manager.drop_tables(cls, safe=safe, **kwargs)

    @classmethod
    async def get_or_none(  # type: ignore[bad-override]
        cls: type[TVAIOModel], *args: Node, **kwargs: Any
    ) -> TVAIOModel | None:
        return await cls._manager.get_or_none(cls, *args, **kwargs)

    @classmethod
    async def get(  # type: ignore[bad-override]
        cls: type[TVAIOModel], *args: Node, **kwargs: Any
    ) -> TVAIOModel:
        return await cls._manager.get(cls, *args, **kwargs)

    @classmethod
    async def get_by_id(  # type: ignore[bad-override]
        cls: type[TVAIOModel], pk: Any
    ) -> TVAIOModel:
        return await cls._manager.get_by_id(cls, pk)

    @classmethod
    async def set_by_id(cls, key: Any, value: Any):
        return await cls._manager.set_by_id(cls, key, value)

    @classmethod
    async def delete_by_id(cls, pk: Any):
        return await cls._manager.delete_by_id(cls, pk)

    @classmethod
    async def get_or_create(
        cls: type[TVAIOModel], defaults: dict[str, Any] | None = None, **kwargs: Any
    ) -> tuple[TVAIOModel, bool]:
        return await cls._manager.get_or_create(cls, defaults, **kwargs)

    @classmethod
    async def create(cls: type[TVAIOModel], **kwargs: Any) -> TVAIOModel:  # type: ignore[]
        inst = cls(**kwargs)
        return await inst.save(force_insert=True)

    @classmethod
    async def bulk_create(  # type: ignore[bad-override]
        cls: type[TVAIOModel], model_list: Iterable[TVAIOModel], batch_size: int | None = None
    ) -> None:
        meta = cls._meta

        field_names = list(meta.sorted_field_names)
        if meta.auto_increment:
            pk_name = cast("Field", meta.primary_key).name
            field_names.remove(pk_name)

        fields = [cls._meta.fields[field_name] for field_name in field_names]
        attrs = [
            field.object_id_name if isinstance(field, ForeignKeyField) else field.name
            for field in fields
        ]

        if meta.database.returning_clause and meta.primary_key is not False:
            pk_fields = meta.get_primary_keys()
        else:
            pk_fields = None

        batches = chunked(model_list, batch_size) if batch_size is not None else [model_list]
        for batch in batches:
            accum = ([getattr(model, f) for f in attrs] for model in batch)

            res = await cls.insert_many(accum, fields=fields)
            if pk_fields and res is not None:
                for row, model in zip(res, batch, strict=False):
                    for pk_field, obj_id in zip(pk_fields, row, strict=False):
                        setattr(model, pk_field.name, obj_id)

    @classmethod
    async def bulk_update(
        cls: type[TVAIOModel],
        model_list: Iterable[TVAIOModel],
        fields: Iterable[str | Field],
        batch_size: int | None = None,
    ) -> int:
        meta = cls._meta
        if isinstance(meta.primary_key, CompositeKey):
            raise TypeError(
                "bulk_update() is not supported for models with a composite primary key."
            )

        # First normalize list of fields so all are field instances.
        model_fields = [cast("Field", meta.fields[f]) if isinstance(f, str) else f for f in fields]

        # Now collect list of attribute names to use for values.
        attrs = [
            field.object_id_name if isinstance(field, ForeignKeyField) else field.name
            for field in model_fields
        ]

        n = 0
        pk = cast("Field", meta.primary_key)
        batches = chunked(model_list, batch_size) if batch_size is not None else [model_list]
        for batch in batches:
            id_list = [model._pk for model in batch]
            update = {}
            for field, attr in zip(model_fields, attrs, strict=False):
                accum = []
                for model in batch:
                    value = getattr(model, attr)
                    if not isinstance(value, Node):
                        value = field.to_value(value)
                    accum.append((pk.to_value(model._pk), value))
                # The ELSE branch is unreachable (every row is in `accum`) but it gives
                # the CASE expression the column's type, otherwise Postgres infers
                # untyped THEN parameters as `text` and rejects the assignment.
                update[field] = Case(pk, accum, default=field)

            n += await cls.update(update).where(pk.in_(id_list))  # type: ignore[]

        return n

    # Queryset methods
    # ----------------

    @classmethod
    def alias(  # type: ignore[bad-override]
        cls: type[TVAIOModel], alias: str | None = None
    ) -> AIOModelAlias[TVAIOModel]:
        return AIOModelAlias(cls, alias)

    @classmethod
    def select(  # type: ignore[bad-override]
        cls: type[TVAIOModel], *select: type[Model] | ColumnBase | Table | ModelAlias
    ) -> AIOModelSelect[TVAIOModel]:
        return AIOModelSelect(
            cls,
            select or cls._meta.sorted_fields,
            is_default=not select,
        )

    @classmethod
    def update(
        cls: type[TVAIOModel], __data: Any = None, /, **update: Any
    ) -> AIOModelUpdate[TVAIOModel]:
        return AIOModelUpdate(cls, cls._normalize_data(__data, update))  # type: ignore[]

    @classmethod
    def insert(
        cls: type[TVAIOModel], __data: Any = None, /, **insert: Any
    ) -> AIOModelInsert[TVAIOModel]:
        return AIOModelInsert(cls, cls._normalize_data(__data, insert))  # type: ignore[]

    @classmethod
    def insert_many(
        cls: type[TVAIOModel], rows: Iterable[Any], fields: Any = None
    ) -> AIOModelInsert[TVAIOModel]:
        rows = [row.__data__ if isinstance(row, Model) else row for row in rows]
        if not rows:
            raise AIOModelInsert.DefaultValuesException("Error: no rows to insert.")
        return AIOModelInsert(cls, insert=rows, columns=fields)

    @classmethod
    def insert_from(
        cls: type[TVAIOModel], query: ModelSelect, fields: Any
    ) -> AIOModelInsert[TVAIOModel]:
        columns = [getattr(cls, field) if isinstance(field, str) else field for field in fields]
        return AIOModelInsert(cls, insert=query, columns=columns)

    @classmethod
    def raw(cls: type[TVAIOModel], sql: Any, *params: Any) -> AIOModelRaw[TVAIOModel]:
        return AIOModelRaw(cls, sql, params)

    @classmethod
    def delete(cls: type[TVAIOModel]) -> AIOModelDelete[TVAIOModel]:  # type: ignore[bad-override]
        return AIOModelDelete(cls)

    # Instance methods
    # ----------------

    async def save(self, **kwargs: Any) -> Self:  # type: ignore[bad-override]
        return await self._manager.save(self, **kwargs)

    async def delete_instance(self, **kwargs: Any):  # type: ignore[bad-override]
        return await self._manager.delete_instance(self, **kwargs)

    @overload
    def fetch(
        self, fk: AIOForeignKeyField[Coroutine[None, None, TV]], *, silent: Literal[True]
    ) -> TV | None: ...

    @overload
    def fetch(
        self, fk: AIOForeignKeyField[Coroutine[None, None, TV]], *, silent: bool = False
    ) -> TV: ...

    @overload
    def fetch(
        self, fk: AIODeferredForeignKey[Coroutine[None, None, TV]], *, silent: Literal[True]
    ) -> TV | None: ...

    @overload
    def fetch(
        self, fk: AIODeferredForeignKey[Coroutine[None, None, TV]], *, silent: bool = False
    ) -> TV: ...

    @overload
    def fetch(
        self, fk: GenericField[Coroutine[None, None, TV]], *, silent: Literal[True]
    ) -> TV | None: ...

    @overload
    def fetch(self, fk: GenericField[Coroutine[None, None, TV]], *, silent: bool = False) -> TV: ...

    def fetch(self, fk: Any, *, silent: bool = False) -> Any:
        """Get a relation from the instance cache, raising ValueError if not loaded.

        Pass ``silent=True`` to return None instead.
        """

        attr = fk.name
        relations = self.__rel__
        if attr in relations:
            return relations[attr]

        if attr not in self.__data__:
            if silent:
                return None
            raise ValueError(f"Relation {attr} is not loaded into {self!r}") from None

        if self.__data__[attr] is None:
            return None

        if silent:
            return None
        raise ValueError(f"Relation {attr} is not loaded into {self!r}") from None

    # Support await syntax
    # --------------------

    def __await__(self) -> Generator[Any, None, Self]:
        return self.__anext__().__await__()

    async def __anext__(self):
        return self


class AIOQuery(Query, Generic[TVAIOModel]):
    model: type[TVAIOModel]
    manager: Manager

    if TYPE_CHECKING:
        _order_by: tuple | None

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.manager = self.model._manager

    def __await__(self) -> Generator[Any, None, Any]:
        return self.manager.run(self).__await__()


class BaseModelSelect(AIOQuery[TVAIOModel]):
    def union_all(self, rhs: Any):
        return AIOModelCompoundSelectQuery(self.model, self, "UNION ALL", rhs)

    __add__ = union_all

    def union(self, rhs: Any):
        return AIOModelCompoundSelectQuery(self.model, self, "UNION", rhs)

    __or__ = union

    def intersect(self, rhs: Any):
        return AIOModelCompoundSelectQuery(self.model, self, "INTERSECT", rhs)

    __and__ = intersect

    def except_(self, rhs: Any):
        return AIOModelCompoundSelectQuery(self.model, self, "EXCEPT", rhs)

    __sub__ = except_

    async def prefetch(self, *subqueries: Any) -> list[TVAIOModel]:
        """Prefetch related objects for this query; see ``Manager.prefetch``."""
        return await self.manager.prefetch(self, *subqueries)


class TQuery:
    if TYPE_CHECKING:
        _limit: int | None
        _offset: int | None
        _where: Expression | None
        _order_by: tuple | None
        _group_by: tuple | None
        _having: Expression | None

        def select(self, *select: type[Model] | Node) -> Self: ...  # type: ignore[bad-override]
        def with_cte(self, *cte: Any) -> Self: ...  # type: ignore[bad-override]
        def where(self, *expressions: Any) -> Self: ...  # type: ignore[bad-override]
        def orwhere(self, *expressions: Any) -> Self: ...  # type: ignore[bad-override]
        def order_by(self, *ordering: Any) -> Self: ...  # type: ignore[bad-override]
        def order_by_extend(self, *ordering: Any) -> Self: ...  # type: ignore[bad-override]
        def limit(self, value: int | None) -> Self: ...  # type: ignore[bad-override]
        def offset(self, value: int | None) -> Self: ...  # type: ignore[bad-override]
        def paginate(self, page: int, paginate_by: int = 20) -> Self: ...  # type: ignore[bad-override]


class AIOModelSelect(BaseModelSelect[TVAIOModel], TQuery, ModelSelect):
    def __aiter__(self) -> AsyncIterator[TVAIOModel]:
        return self.manager.run(self).__aiter__()

    @overload
    def __getitem__(self, value: int) -> Coroutine[None, None, TVAIOModel]: ...

    @overload
    def __getitem__(self, value: slice) -> AIOModelSelect[TVAIOModel]: ...

    def __getitem__(self, value) -> Any:
        if isinstance(value, slice):
            if value.step not in (None, 1):
                raise IndexError("slice step is not supported")

            start = value.start or 0
            stop = value.stop
            if start < 0 or (stop is not None and stop < 0):
                raise IndexError("negative indexes are not supported")

            query = self.offset(start)
            if stop is not None:
                query = query.limit(max(stop - start, 0))
            return query

        if value < 0:
            raise IndexError("negative indexes are not supported")
        return self.limit(1).offset(value).get()

    @overload
    async def peek(self, n: Literal[1] = 1) -> TVAIOModel | None: ...  # type: ignore[bad-override, overload-overlap]

    @overload
    async def peek(self, n: int) -> list[TVAIOModel]: ...

    async def peek(self, n: int = 1) -> Any:
        limit = self._limit
        query = self if limit is not None and limit <= n else self.limit(n)
        if n == 1:
            return await self.manager.fetchone(query)
        return await self.manager.fetchmany(n, query)

    @overload
    async def first(self, n: Literal[1] = 1) -> TVAIOModel | None: ...  # type: ignore[bad-override, overload-overlap]

    @overload
    async def first(self, n: int) -> list[TVAIOModel]: ...

    def first(self, n: int = 1):
        return self.peek(n)

    async def scalar(self, *, as_dict=False, as_tuple=False) -> Any:  # type: ignore[bad-override]
        if as_dict:
            return await self.dicts().peek()

        row = await self.tuples().peek()
        if as_tuple:
            return row

        return row[0] if row else None

    async def scalars(self) -> list[Any]:  # type: ignore[bad-override]
        return [row[0] for row in await self.tuples()]

    async def count(self, *, clear_limit: bool = False) -> int:  # type: ignore[bad-override]
        return await self.manager.count(self, clear_limit=clear_limit)

    async def exists(self) -> bool:  # type: ignore[bad-override]
        clone: AIOModelSelect = self.columns(SQL("1"))
        clone._limit = 1
        clone._offset = None
        return bool(await clone.scalar())

    async def get(  # type: ignore[bad-override]
        self, *expressions: Node, **filters: Any
    ) -> TVAIOModel:
        qs = self

        if expressions:
            qs = qs.where(*expressions)

        if filters:
            qs = qs.filter(**filters)

        res = await qs.peek()
        if res is None:
            sql, params = qs.sql()
            raise self.model.DoesNotExist(
                f"{self.model} matching query does not exist:\n SQL: {sql}\n Params: {params}"
            )
        return res

    async def get_or_none(  # type: ignore[bad-override]
        self, *expressions: Node, **filters: Any
    ) -> TVAIOModel | None:
        try:
            return await self.get(*expressions, **filters)
        except self.model.DoesNotExist:
            return None

    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def dicts(self, *, as_dict: bool = True) -> AIOModelSelect[dict[str, Any]]: ...  # type: ignore[bad-override, type-var]
        def tuples(self, *, as_tuples: bool = True) -> AIOModelSelect[tuple[Any, ...]]: ...  # type: ignore[bad-override, type-var]
        def namedtuples(self, *field_names: Any) -> AIOModelSelect[tuple[Any, ...]]: ...  # type: ignore[bad-override, type-var]
        @overload
        def objects(self, constructor: None = None) -> AIOModelSelect[TVAIOModel]: ...

        @overload
        def objects(self, constructor: Callable[..., Any]) -> AIOModelSelect[Any]: ...

        def objects(self, constructor: Any = None) -> AIOModelSelect[Any]: ...

        columns: Callable[..., Self]
        distinct: Callable[..., Self]
        filter: Callable[..., Self]
        for_update: Callable[..., Self]
        from_: Callable[..., Self]
        group_by: Callable[..., Self]
        having: Callable[..., Self]
        join: Callable[..., Self]
        join_from: Callable[..., Self]
        lateral: Callable[..., Self]
        select_extend: Callable[..., Self]
        switch: Callable[..., Self]
        window: Callable[..., Self]

        def __await__(self) -> Generator[Any, None, list[TVAIOModel]]:
            return self.manager.run(self).__await__()


class AIOModelCompoundSelectQuery(BaseModelSelect[TVAIOModel], TQuery, ModelCompoundSelectQuery):
    if TYPE_CHECKING:
        filter: Callable[..., Self]

        def dicts(self, *, as_dict: bool = True) -> AIOModelSelect[dict[str, Any]]: ...  # type: ignore[bad-override, type-var]
        def tuples(self, *, as_tuples: bool = True) -> AIOModelSelect[tuple[Any, ...]]: ...  # type: ignore[bad-override, type-var]
        def namedtuples(self, *field_names: Any) -> AIOModelSelect[tuple[Any, ...]]: ...  # type: ignore[bad-override, type-var]
        def objects(self, constructor: Callable | None = None) -> AIOModelSelect[Any]: ...  # type: ignore[bad-override]

        columns: Callable[..., Self]
        select_extend: Callable[..., Self]
        from_: Callable[..., Self]
        join: Callable[..., Self]  # type: ignore[bad-override]
        join_from: Callable[..., Self]
        group_by: Callable[..., Self]
        having: Callable[..., Self]
        distinct: Callable[..., Self]
        window: Callable[..., Self]
        for_update: Callable[..., Self]
        lateral: Callable[..., Self]


class AIOModelUpdate(AIOQuery[TVAIOModel], TQuery, ModelUpdate):
    if TYPE_CHECKING:
        from_: Callable[..., AIOModelUpdate[TVAIOModel]]

        def returning(self, *returning: Any) -> AIOModelUpdateReturning[TVAIOModel]: ...

        def __await__(self) -> Generator[Any, None, int]: ...


class AIOModelUpdateReturning(AIOModelUpdate[TVAIOModel]):
    """`returning()` switches the awaited result from rowcount to rows."""

    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def __await__(self) -> Generator[Any, None, list[TVAIOModel]]: ...  # type: ignore[bad-override, override]


class AIOModelInsert(AIOQuery[TVAIOModel], TQuery, ModelInsert):
    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def returning(self, *returning: Any) -> AIOModelInsertReturning[TVAIOModel]: ...

        on_conflict: Callable[..., AIOModelInsert[TVAIOModel]]
        on_conflict_ignore: Callable[..., AIOModelInsert[TVAIOModel]]
        on_conflict_replace: Callable[..., AIOModelInsert[TVAIOModel]]


class AIOModelInsertReturning(AIOModelInsert[TVAIOModel]):
    """`returning()` switches the awaited result from rowcount to rows."""

    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def __await__(self) -> Generator[Any, None, list[TVAIOModel]]: ...


class AIOModelDelete(AIOQuery[TVAIOModel], TQuery, ModelDelete):
    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def returning(self, *returning: Any) -> AIOModelDeleteReturning[TVAIOModel]: ...

        def __await__(self) -> Generator[Any, None, int]: ...


class AIOModelDeleteReturning(AIOModelDelete[TVAIOModel]):
    """`returning()` switches the awaited result from rowcount to rows."""

    if TYPE_CHECKING:
        _returning: tuple[ColumnBase, ...] | None

        def __await__(self) -> Generator[Any, None, list[TVAIOModel]]: ...  # type: ignore[bad-override, override]


class AIOModelRaw(ModelRaw, AIOQuery[TVAIOModel]):
    pass
