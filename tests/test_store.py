import pytest

from twinloop.dtdl import TwinError
from twinloop.models import LINE, PRESS, SITE, STOREROOM
from twinloop.store import Conflict, Twin

from .fakes import SITE as SITE_ID
from .fakes import new_store


def seed(store):
    site = store.put(Twin(SITE_ID, SITE_ID, SITE, {"name": "Plant"}))
    line = store.put(Twin("line-a", SITE_ID, LINE, {"name": "Line A", "minimumPresses": 2}))
    presses = [store.put(Twin(f"press-0{i}", SITE_ID, PRESS, {"criticality": "medium"})) for i in (1, 2)]
    for press in presses:
        store.relate(SITE_ID, line, "contains", press)
    store.relate(SITE_ID, site, "hasLine", line)
    return site, line, presses


def test_put_get_and_find():
    store, _ = new_store()
    written = store.put(Twin("press-01", SITE_ID, PRESS, {"name": "Press 01"}))
    assert written.etag
    assert store.get(SITE_ID, "press-01").get("name") == "Press 01"
    assert store.get("other-site", "press-01") is None
    assert store.find("press-01").site_id == SITE_ID
    assert store.find("press-99") is None


def test_writes_are_validated_against_the_model():
    store, container = new_store()
    with pytest.raises(TwinError):
        store.put(Twin("press-01", SITE_ID, PRESS, {"criticality": "extreme"}))
    assert container.writes == 0


def test_replace_needs_the_current_etag():
    store, _ = new_store()
    first = store.put(Twin("press-01", SITE_ID, PRESS, {"name": "A"}))
    store.replace(Twin(first.id, SITE_ID, PRESS, {"name": "B"}, first.etag))
    with pytest.raises(Conflict):
        store.replace(Twin(first.id, SITE_ID, PRESS, {"name": "C"}, first.etag))
    with pytest.raises(ValueError, match="ETag"):
        store.replace(Twin(first.id, SITE_ID, PRESS, {"name": "C"}))
    assert store.get(SITE_ID, "press-01").get("name") == "B"


def test_update_retries_conflicts_and_skips_no_ops():
    store, container = new_store()
    store.put(Twin("press-01", SITE_ID, PRESS, {"name": "A"}))
    container.conflicts_left = 2
    written = store.update(SITE_ID, "press-01", lambda t: {**t.properties, "name": "B"})
    assert written.get("name") == "B"
    writes = container.writes
    assert store.update(SITE_ID, "press-01", lambda t: dict(t.properties)) is None
    assert store.update(SITE_ID, "press-01", lambda t: None) is None
    assert store.update(SITE_ID, "missing", lambda t: {"name": "X"}) is None
    assert container.writes == writes


def test_update_gives_up_after_repeated_conflicts():
    store, container = new_store()
    store.put(Twin("press-01", SITE_ID, PRESS, {"name": "A"}))
    container.conflicts_left = 10
    with pytest.raises(Conflict):
        store.update(SITE_ID, "press-01", lambda t: {"name": "B"}, attempts=3)


def test_graph_navigation():
    store, _ = new_store()
    _, line, _presses = seed(store)
    graph = store.graph(SITE_ID)
    assert [p.id for p in graph.targets("line-a", "contains")] == ["press-01", "press-02"]
    assert [t.id for t in graph.sources("press-02", "contains")] == ["line-a"]
    assert [t.id for t in graph.of_model(PRESS)] == ["press-01", "press-02"]
    assert graph.targets(SITE_ID, "hasLine")[0].id == line.id


def test_relationships_are_validated_and_limited():
    store, _ = new_store()
    site, line, _presses = seed(store)
    with pytest.raises(TwinError, match="must target"):
        store.relate(SITE_ID, line, "contains", site)
    rooms = [store.put(Twin(name, SITE_ID, STOREROOM, {"stock": {}})) for name in ("room-1", "room-2")]
    store.relate(SITE_ID, site, "hasStoreroom", rooms[0])
    store.relate(SITE_ID, site, "hasStoreroom", rooms[0])  # idempotent
    with pytest.raises(ValueError, match="already has 1"):
        store.relate(SITE_ID, site, "hasStoreroom", rooms[1])
