"""An in-memory stand-in for the Firestore client, for tests of code that uses the real Firestore classes.

Covers what this repo uses: collection/document get, create (AlreadyExists if present), set (merge),
update, and where(filter=FieldFilter(field, "==", value)).stream(). Positional where() is refused,
as Firestore deprecates it.
"""

from __future__ import annotations

from typing import Any

from google.api_core.exceptions import AlreadyExists


class Snap:
    def __init__(self, data: dict[str, Any] | None, id: str = "") -> None:
        self._data = data
        self.id = id

    @property
    def exists(self) -> bool:
        return self._data is not None

    def to_dict(self) -> dict[str, Any] | None:
        return None if self._data is None else dict(self._data)


class Ref:
    def __init__(self, store: dict[str, dict[str, Any]], key: str) -> None:
        self.store, self.key = store, key

    def get(self) -> Snap:
        return Snap(self.store.get(self.key), self.key)

    def create(self, data: dict[str, Any]) -> None:
        if self.key in self.store:
            raise AlreadyExists(self.key)
        self.store[self.key] = dict(data)

    def set(self, data: dict[str, Any], merge: bool = False) -> None:
        self.store[self.key] = {**self.store.get(self.key, {}), **data} if merge else dict(data)

    def update(self, data: dict[str, Any]) -> None:
        if self.key not in self.store:
            raise KeyError(self.key)
        self.store[self.key].update(data)


class Query:
    def __init__(self, rows: list[tuple[str, dict[str, Any]]]) -> None:
        self.rows = rows

    def stream(self) -> list[Snap]:
        return [Snap(r, k) for k, r in self.rows]


class Collection:
    def __init__(self) -> None:
        self.store: dict[str, dict[str, Any]] = {}

    def document(self, key: str) -> Ref:
        return Ref(self.store, key)

    def where(self, *args: Any, filter: Any = None) -> Query:
        assert not args and filter is not None, (
            "positional where() is deprecated: use filter=FieldFilter(...)"
        )
        assert filter.op_string == "=="
        return Query([(k, r) for k, r in self.store.items() if r.get(filter.field_path) == filter.value])

    def stream(self) -> list[Snap]:
        return [Snap(r, k) for k, r in self.store.items()]


class Client:
    def __init__(self) -> None:
        self.cols: dict[str, Collection] = {}

    def collection(self, name: str) -> Collection:
        return self.cols.setdefault(name, Collection())
