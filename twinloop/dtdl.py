"""DTDL v3 models: load, check, and validate twins and relationships against them.

Covers the part of DTDL the twin graph uses: Interfaces with Properties, Telemetry,
Commands and Relationships; primitive schemas; Object, Enum, Map and Array; and
reusable schemas declared in an Interface's ``schemas`` and referenced by DTMI.
Twins hold property values only; telemetry and commands document the device
contract and are checked for shape but never stored.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

CONTEXT = "dtmi:dtdl:context;3"
_SEGMENT = r"[A-Za-z](?:[A-Za-z0-9_]*[A-Za-z0-9])?"
DTMI = re.compile(rf"^dtmi:{_SEGMENT}(?::{_SEGMENT})*;[1-9][0-9]{{0,8}}$")
NAME = re.compile(rf"^{_SEGMENT}$")
DURATION = re.compile(r"P(?=\d|T\d)(\d+Y)?(\d+M)?(\d+W)?(\d+D)?(T(\d+H)?(\d+M)?(\d+(\.\d+)?S)?)?")
MAX_NAME = 512
PRIMITIVES = {"boolean", "date", "dateTime", "double", "duration", "float", "integer", "long", "string", "time"}
CONTENT_TYPES = {"Property", "Telemetry", "Command", "Relationship"}
INT32 = (-(2**31), 2**31 - 1)
INT64 = (-(2**63), 2**63 - 1)


class ModelError(ValueError):
    """A model document that is not valid DTDL (for the subset this project supports)."""


class TwinError(ValueError):
    """A twin or relationship that does not conform to its model."""

    def __init__(self, problems: list[str]) -> None:
        super().__init__("; ".join(problems))
        self.problems = problems


def _types(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, list) and all(isinstance(item, str) for item in value):
        return set(value)
    return set()


@dataclass(frozen=True)
class Model:
    id: str
    display_name: str
    properties: dict[str, Any]
    relationships: dict[str, str | None]
    max_multiplicity: dict[str, int]
    telemetry: frozenset[str]
    commands: frozenset[str]


@dataclass
class ModelSet:
    models: dict[str, Model] = field(default_factory=dict)
    schemas: dict[str, Any] = field(default_factory=dict)

    # ------------------------------------------------------------------ loading

    @classmethod
    def from_directory(cls, directory: Path) -> ModelSet:
        documents = []
        for path in sorted(directory.glob("*.json")):
            try:
                documents.append(json.loads(path.read_text(encoding="utf-8")))
            except ValueError as exc:
                raise ModelError(f"{path.name}: not JSON ({exc})") from exc
        if not documents:
            raise ModelError(f"no models in {directory}")
        return cls.from_documents(documents)

    @classmethod
    def from_documents(cls, documents: Iterable[Mapping[str, Any]]) -> ModelSet:
        models = cls()
        interfaces = list(documents)
        for document in interfaces:
            models._collect_schemas(document)
        for document in interfaces:
            model = models._interface(document)
            if model.id in models.models:
                raise ModelError(f"{model.id} is defined twice")
            models.models[model.id] = model
        for model in models.models.values():
            for name, target in model.relationships.items():
                if target is not None and target not in models.models:
                    raise ModelError(f"{model.id} relationship {name} targets unknown model {target}")
        return models

    def _collect_schemas(self, document: Mapping[str, Any]) -> None:
        for schema in document.get("schemas") or []:
            schema_id = schema.get("@id") if isinstance(schema, dict) else None
            if not isinstance(schema_id, str) or not DTMI.fullmatch(schema_id):
                raise ModelError(f"{document.get('@id')}: reusable schema needs a valid @id")
            if schema_id in self.schemas:
                raise ModelError(f"schema {schema_id} is defined twice")
            self.schemas[schema_id] = schema

    def _interface(self, document: Mapping[str, Any]) -> Model:
        model_id = document.get("@id")
        where = model_id or "<model without @id>"
        if not isinstance(model_id, str) or not DTMI.fullmatch(model_id):
            raise ModelError(f"{where}: @id must be a DTMI such as dtmi:example:Thing;1")
        context = document.get("@context")
        if CONTEXT not in _types(context):
            raise ModelError(f"{where}: @context must include {CONTEXT}")
        if "Interface" not in _types(document.get("@type")):
            raise ModelError(f"{where}: @type must be Interface")
        if "extends" in document:
            raise ModelError(f"{where}: extends is not supported by this twin store")
        for schema in document.get("schemas") or []:
            self._check_schema(schema, f"{where} schema {schema.get('@id')}", allow_reference=False)
        properties: dict[str, Any] = {}
        relationships: dict[str, str | None] = {}
        multiplicity: dict[str, int] = {}
        telemetry: set[str] = set()
        commands: set[str] = set()
        seen: set[str] = set()
        for content in document.get("contents") or []:
            if not isinstance(content, dict):
                raise ModelError(f"{where}: contents must be objects")
            kinds = _types(content.get("@type")) & CONTENT_TYPES
            if len(kinds) != 1:
                raise ModelError(f"{where}: content {content.get('name')!r} needs one of {sorted(CONTENT_TYPES)}")
            kind = kinds.pop()
            name = content.get("name")
            if not isinstance(name, str) or len(name) > MAX_NAME or not NAME.fullmatch(name):
                raise ModelError(f"{where}: invalid content name {name!r}")
            if name in seen:
                raise ModelError(f"{where}: {name} is declared twice")
            seen.add(name)
            context_name = f"{where} {kind.lower()} {name}"
            if kind == "Property":
                self._check_schema(content.get("schema"), context_name)
                properties[name] = content["schema"]
            elif kind == "Telemetry":
                self._check_schema(content.get("schema"), context_name)
                telemetry.add(name)
            elif kind == "Command":
                for part in ("request", "response"):
                    if part in content:
                        payload = content[part]
                        if not isinstance(payload, dict) or not NAME.fullmatch(str(payload.get("name", ""))):
                            raise ModelError(f"{context_name}: {part} needs a name")
                        self._check_schema(payload.get("schema"), f"{context_name} {part}")
                commands.add(name)
            else:
                target = content.get("target")
                if target is not None and (not isinstance(target, str) or not DTMI.fullmatch(target)):
                    raise ModelError(f"{context_name}: target must be a DTMI")
                relationships[name] = target
                if "maxMultiplicity" in content:
                    limit = content["maxMultiplicity"]
                    if not isinstance(limit, int) or isinstance(limit, bool) or limit < 1:
                        raise ModelError(f"{context_name}: maxMultiplicity must be a positive integer")
                    multiplicity[name] = limit
        display = document.get("displayName")
        return Model(
            id=model_id,
            display_name=display if isinstance(display, str) else model_id,
            properties=properties,
            relationships=relationships,
            max_multiplicity=multiplicity,
            telemetry=frozenset(telemetry),
            commands=frozenset(commands),
        )

    def _check_schema(self, schema: Any, where: str, allow_reference: bool = True) -> None:
        if isinstance(schema, str):
            if schema in PRIMITIVES:
                return
            if allow_reference and schema in self.schemas:
                return
            raise ModelError(f"{where}: unknown schema {schema!r}")
        if not isinstance(schema, dict):
            raise ModelError(f"{where}: schema must be a primitive name, a DTMI, or an object")
        kind = _types(schema.get("@type"))
        if kind == {"Object"}:
            fields = schema.get("fields")
            if not isinstance(fields, list) or not fields:
                raise ModelError(f"{where}: Object needs fields")
            names: set[str] = set()
            for item in fields:
                name = item.get("name") if isinstance(item, dict) else None
                if not isinstance(name, str) or not NAME.fullmatch(name) or name in names:
                    raise ModelError(f"{where}: invalid or repeated field name {name!r}")
                names.add(name)
                self._check_schema(item.get("schema"), f"{where}.{name}")
        elif kind == {"Enum"}:
            value_schema = schema.get("valueSchema")
            if value_schema not in ("integer", "string"):
                raise ModelError(f"{where}: Enum valueSchema must be integer or string")
            values = schema.get("enumValues")
            if not isinstance(values, list) or not values:
                raise ModelError(f"{where}: Enum needs enumValues")
            seen: set[Any] = set()
            for item in values:
                value = item.get("enumValue") if isinstance(item, dict) else None
                expected = str if value_schema == "string" else int
                if not isinstance(value, expected) or isinstance(value, bool) or value in seen:
                    raise ModelError(f"{where}: invalid or repeated enumValue {value!r}")
                seen.add(value)
        elif kind == {"Map"}:
            key = schema.get("mapKey")
            if not isinstance(key, dict) or key.get("schema") != "string":
                raise ModelError(f"{where}: Map mapKey schema must be string")
            value = schema.get("mapValue")
            if not isinstance(value, dict):
                raise ModelError(f"{where}: Map needs mapValue")
            self._check_schema(value.get("schema"), f"{where}.mapValue")
        elif kind == {"Array"}:
            self._check_schema(schema.get("elementSchema"), f"{where}.elementSchema")
        else:
            raise ModelError(f"{where}: unsupported schema type {schema.get('@type')!r}")

    # ------------------------------------------------------------------ validation

    def model(self, model_id: str) -> Model:
        try:
            return self.models[model_id]
        except KeyError:
            raise TwinError([f"unknown model {model_id}"]) from None

    def validate_twin(self, model_id: str, properties: Mapping[str, Any]) -> None:
        model = self.model(model_id)
        problems: list[str] = []
        for name, value in properties.items():
            if name not in model.properties:
                problems.append(f"{model.display_name} has no property {name!r}")
            elif value is not None:
                problems.extend(self._value_problems(model.properties[name], value, name))
        if problems:
            raise TwinError(problems)

    def validate_relationship(self, source_model: str, name: str, target_model: str) -> None:
        model = self.model(source_model)
        if name not in model.relationships:
            raise TwinError([f"{model.display_name} has no relationship {name!r}"])
        target = model.relationships[name]
        if target is not None and target != target_model:
            raise TwinError([f"{name} must target {target}, not {target_model}"])

    def _value_problems(self, schema: Any, value: Any, path: str) -> list[str]:
        if isinstance(schema, str) and schema in self.schemas:
            schema = self.schemas[schema]
        if isinstance(schema, str):
            return [] if _primitive_ok(schema, value) else [f"{path}: expected {schema}, got {value!r}"]
        kind = _types(schema.get("@type"))
        if kind == {"Object"}:
            if not isinstance(value, dict):
                return [f"{path}: expected an object"]
            fields = {item["name"]: item["schema"] for item in schema["fields"]}
            problems = [f"{path}: unknown field {key!r}" for key in value if key not in fields]
            for key, item in value.items():
                if key in fields and item is not None:
                    problems.extend(self._value_problems(fields[key], item, f"{path}.{key}"))
            return problems
        if kind == {"Enum"}:
            allowed = [item["enumValue"] for item in schema["enumValues"]]
            return [] if value in allowed and not isinstance(value, bool) else [f"{path}: {value!r} not in {allowed}"]
        if kind == {"Map"}:
            if not isinstance(value, dict):
                return [f"{path}: expected a map"]
            problems = []
            for key, item in value.items():
                problems.extend(self._value_problems(schema["mapValue"]["schema"], item, f"{path}[{key!r}]"))
            return problems
        if not isinstance(value, list):
            return [f"{path}: expected an array"]
        problems = []
        for index, item in enumerate(value):
            problems.extend(self._value_problems(schema["elementSchema"], item, f"{path}[{index}]"))
        return problems


def _primitive_ok(schema: str, value: Any) -> bool:
    if schema == "boolean":
        return isinstance(value, bool)
    if isinstance(value, bool):
        return False
    if schema in ("integer", "long"):
        low, high = INT32 if schema == "integer" else INT64
        return isinstance(value, int) and low <= value <= high
    if schema in ("double", "float"):
        return isinstance(value, int | float)
    if not isinstance(value, str):
        return False
    if schema == "dateTime":
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return False
        return parsed.tzinfo is not None
    if schema == "date":
        return re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) is not None
    if schema == "time":
        return re.fullmatch(r"\d{2}:\d{2}:\d{2}(\.\d+)?", value) is not None
    if schema == "duration":
        return DURATION.fullmatch(value) is not None
    return True


def default_models() -> ModelSet:
    """The models shipped with the code: ``models/`` at the repository or function app root."""
    here = Path(__file__).resolve().parent
    for candidate in (here.parent / "models", here / "models"):
        if candidate.is_dir():
            return ModelSet.from_directory(candidate)
    raise ModelError("models directory not found next to the twinloop package")
