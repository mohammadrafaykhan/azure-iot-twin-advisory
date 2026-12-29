"""The twin graph on Azure Cosmos DB for NoSQL.

One container holds twins and relationships, partitioned by site, so reading a
whole site's graph is a single-partition query and the change feed delivers each
site's changes in order. Every write is validated against the DTDL models, and
read-modify-write uses the document ETag so two writers never overwrite each other.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from typing import Any, Protocol

from azure.core import MatchConditions
from azure.cosmos import exceptions

from twinloop.dtdl import ModelSet

TWIN = "twin"
RELATIONSHIP = "relationship"
WRITE_ATTEMPTS = 5


class Conflict(Exception):
    """The document changed since it was read (ETag mismatch)."""


class Container(Protocol):
    def read_item(self, item: str, partition_key: str, **kwargs: Any) -> dict[str, Any]: ...
    def upsert_item(self, body: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...
    def replace_item(self, item: str, body: dict[str, Any], **kwargs: Any) -> dict[str, Any]: ...
    def query_items(self, query: str, **kwargs: Any) -> Iterable[dict[str, Any]]: ...


@dataclass
class Twin:
    id: str
    site_id: str
    model: str
    properties: dict[str, Any] = field(default_factory=dict)
    etag: str | None = None

    def get(self, name: str, default: Any = None) -> Any:
        value = self.properties.get(name)
        return default if value is None else value

    def document(self) -> dict[str, Any]:
        return {"id": self.id, "siteId": self.site_id, "kind": TWIN, "model": self.model, "properties": self.properties}

    @classmethod
    def from_document(cls, document: dict[str, Any]) -> Twin:
        return cls(
            id=document["id"],
            site_id=document["siteId"],
            model=document["model"],
            properties=dict(document.get("properties") or {}),
            etag=document.get("_etag"),
        )


@dataclass(frozen=True)
class Relationship:
    site_id: str
    source: str
    name: str
    target: str

    @property
    def id(self) -> str:
        return f"{self.source}:{self.name}:{self.target}"

    def document(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "siteId": self.site_id,
            "kind": RELATIONSHIP,
            "source": self.source,
            "name": self.name,
            "target": self.target,
        }


@dataclass
class SiteGraph:
    site_id: str
    twins: dict[str, Twin]
    relationships: list[Relationship]

    def targets(self, source: str, name: str) -> list[Twin]:
        ids = [r.target for r in self.relationships if r.source == source and r.name == name]
        return [self.twins[i] for i in sorted(ids) if i in self.twins]

    def sources(self, target: str, name: str) -> list[Twin]:
        ids = [r.source for r in self.relationships if r.target == target and r.name == name]
        return [self.twins[i] for i in sorted(ids) if i in self.twins]

    def of_model(self, model: str) -> list[Twin]:
        return sorted((t for t in self.twins.values() if t.model == model), key=lambda t: t.id)


class TwinStore:
    def __init__(self, container: Container, models: ModelSet) -> None:
        self._container = container
        self.models = models

    def get(self, site_id: str, twin_id: str) -> Twin | None:
        try:
            document = self._container.read_item(item=twin_id, partition_key=site_id)
        except exceptions.CosmosResourceNotFoundError:
            return None
        return Twin.from_document(document) if document.get("kind") == TWIN else None

    def find(self, twin_id: str) -> Twin | None:
        """Look a twin up by id alone (a cross-partition query); used when the site is unknown."""
        documents = list(
            self._container.query_items(
                query="SELECT * FROM c WHERE c.id = @id AND c.kind = @kind",
                parameters=[{"name": "@id", "value": twin_id}, {"name": "@kind", "value": TWIN}],
                enable_cross_partition_query=True,
            )
        )
        return Twin.from_document(documents[0]) if documents else None

    def put(self, twin: Twin) -> Twin:
        """Create or overwrite a twin without a concurrency check (loading, new work orders)."""
        self.models.validate_twin(twin.model, twin.properties)
        return Twin.from_document(self._container.upsert_item(body=twin.document()))

    def replace(self, twin: Twin) -> Twin:
        """Write a twin only if nobody changed it since it was read."""
        if twin.etag is None:
            raise ValueError(f"{twin.id}: replace needs the ETag from a read")
        self.models.validate_twin(twin.model, twin.properties)
        try:
            document = self._container.replace_item(
                item=twin.id, body=twin.document(), etag=twin.etag, match_condition=MatchConditions.IfNotModified
            )
        except exceptions.CosmosAccessConditionFailedError as exc:
            raise Conflict(twin.id) from exc
        return Twin.from_document(document)

    def update(
        self,
        site_id: str,
        twin_id: str,
        change: Callable[[Twin], dict[str, Any] | None],
        attempts: int = WRITE_ATTEMPTS,
    ) -> Twin | None:
        """Read, apply ``change`` (new properties, or None for no change), write; retry on conflict.

        Returns the written twin, or None when the twin does not exist or nothing changed.
        """
        for _ in range(attempts):
            twin = self.get(site_id, twin_id)
            if twin is None:
                return None
            properties = change(twin)
            if properties is None or properties == twin.properties:
                return None
            try:
                return self.replace(Twin(twin.id, twin.site_id, twin.model, properties, twin.etag))
            except Conflict:
                continue
        raise Conflict(f"{twin_id}: still conflicting after {attempts} attempts")

    def relate(self, site_id: str, source: Twin, name: str, target: Twin) -> Relationship:
        self.models.validate_relationship(source.model, name, target.model)
        limit = self.models.model(source.model).max_multiplicity.get(name)
        relationship = Relationship(site_id, source.id, name, target.id)
        if limit is not None:
            existing = {r.target for r in self.graph(site_id).relationships if r.source == source.id and r.name == name}
            if relationship.target not in existing and len(existing) >= limit:
                raise ValueError(f"{source.id} already has {limit} {name} relationship(s)")
        self._container.upsert_item(body=relationship.document())
        return relationship

    def graph(self, site_id: str) -> SiteGraph:
        twins: dict[str, Twin] = {}
        relationships: list[Relationship] = []
        for document in self._container.query_items(query="SELECT * FROM c", partition_key=site_id):
            if document.get("kind") == TWIN:
                twin = Twin.from_document(document)
                twins[twin.id] = twin
            elif document.get("kind") == RELATIONSHIP:
                relationships.append(Relationship(site_id, document["source"], document["name"], document["target"]))
        return SiteGraph(site_id, twins, relationships)
