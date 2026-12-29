import copy

import pytest

from twinloop import condition
from twinloop.dtdl import ModelError, ModelSet, TwinError, default_models
from twinloop.models import LINE, PRESS, SITE, STOREROOM, WORK_ORDER

from .fakes import T0, readings


@pytest.fixture(scope="module")
def models() -> ModelSet:
    return default_models()


def interface(**overrides):
    document = {
        "@context": "dtmi:dtdl:context;3",
        "@id": "dtmi:test:Thing;1",
        "@type": "Interface",
        "contents": [{"@type": "Property", "name": "name", "schema": "string"}],
    }
    document.update(overrides)
    return document


def test_shipped_models_load_with_their_relationships(models):
    assert set(models.models) == {SITE, LINE, PRESS, STOREROOM, WORK_ORDER}
    press = models.model(PRESS)
    assert {"condition", "advisory", "lastMaintenance", "criticality"} <= set(press.properties)
    assert press.relationships == {"hasWorkOrder": WORK_ORDER}
    assert "CompleteMaintenance" in press.commands and "vibration_mm_s" in press.telemetry
    assert models.model(SITE).max_multiplicity == {"hasStoreroom": 1}
    assert "dtmi:pressline:Priority;1" in models.schemas


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"@id": "dtmi:test:Thing"}, "@id"),
        ({"@id": "urn:thing"}, "@id"),
        ({"@context": "dtmi:dtdl:context;2"}, "@context"),
        ({"@type": "Component"}, "Interface"),
        ({"extends": "dtmi:test:Base;1"}, "extends"),
        ({"contents": [{"@type": "Property", "name": "a", "schema": "string"}] * 2}, "twice"),
        ({"contents": [{"@type": "Property", "name": "1a", "schema": "string"}]}, "name"),
        ({"contents": [{"@type": "Property", "name": "a", "schema": "varchar"}]}, "unknown schema"),
        ({"contents": [{"@type": "Gadget", "name": "a"}]}, "needs one of"),
        ({"contents": [{"@type": "Relationship", "name": "r", "target": "dtmi:test:Missing;1"}]}, "unknown model"),
        ({"contents": [{"@type": "Relationship", "name": "r", "maxMultiplicity": 0}]}, "maxMultiplicity"),
        (
            {
                "contents": [
                    {
                        "@type": "Property",
                        "name": "e",
                        "schema": {
                            "@type": "Enum",
                            "valueSchema": "string",
                            "enumValues": [{"name": "a", "enumValue": 1}],
                        },
                    }
                ]
            },
            "enumValue",
        ),
        (
            {
                "contents": [
                    {
                        "@type": "Property",
                        "name": "m",
                        "schema": {
                            "@type": "Map",
                            "mapKey": {"name": "k", "schema": "integer"},
                            "mapValue": {"name": "v", "schema": "string"},
                        },
                    }
                ]
            },
            "mapKey",
        ),
        ({"contents": [{"@type": "Property", "name": "o", "schema": {"@type": "Object", "fields": []}}]}, "fields"),
    ],
)
def test_invalid_models_are_rejected(overrides, message):
    with pytest.raises(ModelError, match=message):
        ModelSet.from_documents([interface(**overrides)])


def test_duplicate_model_ids_are_rejected():
    with pytest.raises(ModelError, match="twice"):
        ModelSet.from_documents([interface(), interface()])


def test_reusable_schemas_resolve_by_dtmi():
    enum = {
        "@id": "dtmi:test:Level;1",
        "@type": "Enum",
        "valueSchema": "integer",
        "enumValues": [{"name": "low", "enumValue": 1}, {"name": "high", "enumValue": 2}],
    }
    models = ModelSet.from_documents(
        [interface(schemas=[enum], contents=[{"@type": "Property", "name": "level", "schema": "dtmi:test:Level;1"}])]
    )
    models.validate_twin("dtmi:test:Thing;1", {"level": 2})
    with pytest.raises(TwinError, match="not in"):
        models.validate_twin("dtmi:test:Thing;1", {"level": 3})


def press_properties():
    state = condition.update(None, readings(), T0, 1, 0.0)
    return {
        "name": "Press 01",
        "criticality": "high",
        "condition": state,
        "advisory": {
            "id": "adv-press-01-20261124T090000",
            "revision": 1,
            "priority": "P2",
            "faultMode": "bearing",
            "action": "Replace the main bearing.",
            "derate": 0.2,
            "dueBy": "2026-11-25T09:00:00.000Z",
            "kit": None,
            "parts": "none",
            "capacityAtRisk": False,
            "issuedAt": "2026-11-24T09:00:00.000Z",
            "deliveredRevision": 0,
            "ack": {"revision": 1, "state": "accepted", "derate": 0.2, "at": "2026-11-24T09:00:05.000Z"},
        },
        "lastAdvisory": None,
    }


def test_a_full_press_twin_is_valid(models):
    models.validate_twin(PRESS, press_properties())


@pytest.mark.parametrize(
    ("path", "value", "message"),
    [
        (("criticality",), "extreme", "not in"),
        (("condition", "healthIndex"), "high", "expected double"),
        (("condition", "sequence"), True, "expected integer"),
        (("condition", "sequence"), 2**40, "expected integer"),
        (("condition", "lastTelemetry"), "2026-11-24T09:00:00", "expected dateTime"),
        (("condition", "lastTelemetry"), "yesterday", "expected dateTime"),
        (("condition", "band"), "panic", "not in"),
        (("condition", "colour"), "red", "unknown field"),
        (("advisory", "priority"), "P0", "not in"),
        (("advisory", "ack", "state"), "maybe", "not in"),
        (("name",), 7, "expected string"),
    ],
)
def test_twin_values_are_checked_against_the_schema(models, path, value, message):
    properties = copy.deepcopy(press_properties())
    target = properties
    for key in path[:-1]:
        target = target[key]
    target[path[-1]] = value
    with pytest.raises(TwinError, match=message):
        models.validate_twin(PRESS, properties)


def test_unknown_properties_maps_and_arrays_are_checked(models):
    with pytest.raises(TwinError, match="no property"):
        models.validate_twin(PRESS, {"colour": "red"})
    models.validate_twin(STOREROOM, {"stock": {"bearing-kit": 2}, "consumedBy": ["WO-1"]})
    with pytest.raises(TwinError, match="expected integer"):
        models.validate_twin(STOREROOM, {"stock": {"bearing-kit": "two"}})
    with pytest.raises(TwinError, match="expected string"):
        models.validate_twin(STOREROOM, {"consumedBy": ["WO-1", 2]})
    with pytest.raises(TwinError, match="expected an array"):
        models.validate_twin(STOREROOM, {"consumedBy": "WO-1"})


def test_relationships_must_match_the_model(models):
    models.validate_relationship(LINE, "contains", PRESS)
    with pytest.raises(TwinError, match="must target"):
        models.validate_relationship(LINE, "contains", STOREROOM)
    with pytest.raises(TwinError, match="no relationship"):
        models.validate_relationship(PRESS, "contains", PRESS)
    with pytest.raises(TwinError, match="unknown model"):
        models.validate_twin("dtmi:test:Nothing;1", {})
