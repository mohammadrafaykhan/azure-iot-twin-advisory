import json
import zipfile

import pytest

from infra.package import package

from .fakes import ROOT

INFRA = ROOT / "infra"
MAIN = (INFRA / "main.bicep").read_text(encoding="utf-8")
WORKFLOW = json.loads((INFRA / "cmms-workflow.json").read_text(encoding="utf-8"))


def walk_actions(actions, path=()):
    """Yield (path, name, action, siblings) for every action, including those nested in If/Switch."""
    for name, action in actions.items():
        yield path, name, action, actions
        for key in ("actions",):
            if key in action:
                yield from walk_actions(action[key], (*path, name))
        if "else" in action:
            yield from walk_actions(action["else"]["actions"], (*path, name, "else"))
        for case_name, case in (action.get("cases") or {}).items():
            yield from walk_actions(case["actions"], (*path, name, case_name))
        if "default" in action:
            yield from walk_actions(action["default"]["actions"], (*path, name, "default"))


ALL_ACTIONS = list(walk_actions(WORKFLOW["actions"]))


def test_run_after_only_names_siblings():
    for _, name, action, siblings in ALL_ACTIONS:
        for dependency in action.get("runAfter", {}):
            assert dependency in siblings, f"{name} runs after unknown {dependency}"


def test_every_storage_call_uses_the_logic_apps_managed_identity():
    calls = [action for _, _, action, _ in ALL_ACTIONS if action["type"] == "Http"]
    assert len(calls) == 4
    for action in calls:
        assert action["inputs"]["authentication"] == {
            "type": "ManagedServiceIdentity",
            "audience": "https://storage.azure.com/",
        }
        assert action["inputs"]["headers"]["x-ms-version"] >= "2019-02-02"  # first version with OAuth for Tables


def test_each_action_answers_with_a_response():
    route = WORKFLOW["actions"]["Route"]
    assert set(route["cases"]) == {"Open", "Update", "Close"}
    assert {c["case"] for c in route["cases"].values()} == set(
        WORKFLOW["triggers"]["manual"]["inputs"]["schema"]["properties"]["action"]["enum"]
    )
    responses = {
        name: action["inputs"]["statusCode"] for _, name, action, _ in ALL_ACTIONS if action["type"] == "Response"
    }
    assert responses == {
        "Already_filed": 200,
        "Filed": 201,
        "Updated": 200,
        "Update_not_filed": 404,
        "Closed": 200,
        "Close_not_filed": 404,
        "Unknown_action": 400,
        "Store_failed": 502,
    }
    assert WORKFLOW["actions"]["Store_failed"]["runAfter"] == {"Route": ["Failed", "TimedOut"]}
    assert route["runAfter"] == {"Find": ["Succeeded", "Failed"]}


def test_trigger_validates_the_request_body():
    trigger = WORKFLOW["triggers"]["manual"]
    assert trigger["operationOptions"] == "EnableSchemaValidation"
    schema = trigger["inputs"]["schema"]
    assert {"action", "siteId", "advisoryId"} <= set(schema["required"])
    # Keys become an OData entity address: quotes are doubled and the key is URL-encoded.
    # (Logic Apps trigger schemas do not support "pattern".)
    assert "pattern" not in json.dumps(schema)
    entity = WORKFLOW["actions"]["Entity"]["inputs"]
    assert entity.count("uriComponent(replace(") == 2


def test_logic_app_accepts_only_the_advisors_entra_id_token():
    assert "sasAuthenticationPolicy: { state: 'Disabled' }" in MAIN
    assert "{ name: 'iss', value: 'https://sts.windows.net/${tenant().tenantId}/' }" in MAIN
    assert "{ name: 'sub', value: advisor.properties.principalId }" in MAIN
    assert "{ name: 'aud', value: environment().resourceManager }" in MAIN
    # With SAS disabled the callback URL has no sig; LogicAppCmms refuses one that does.
    cmms_url = MAIN[MAIN.index("name: 'CMMS_URL'") :].split("\n")[1]
    assert "cmmsTrigger.listCallbackUrl().value" in cmms_url


def test_no_keys_or_connection_strings_anywhere():
    for path in INFRA.glob("*.bicep"):
        text = path.read_text(encoding="utf-8")
        assert "listKeys" not in text and "AccountKey" not in text and "SharedAccessKey" not in text, path.name
    settings = ("disableLocalAuth: true", "allowSharedKeyAccess: false", "disableKeyBasedMetadataWriteAccess: true")
    for setting in settings:
        assert setting in MAIN
    assert MAIN.count("disableLocalAuth: true") == 4  # hub, Service Bus, Cosmos DB, Log Analytics


def test_identity_based_connections_name_the_user_assigned_identity():
    for prefix in ("AzureWebJobsStorage", "ServiceBusConnection", "CosmosConnection"):
        assert f"'{prefix}__credential', value: 'managedidentity'" in MAIN
        assert f"'{prefix}__clientId', value: advisor.properties.clientId" in MAIN
    assert "type: 'UserAssignedIdentity'" in MAIN


def test_hub_routes_to_the_queue_with_its_identity_and_tags_the_site():
    routing = (INFRA / "hub-routing.bicep").read_text(encoding="utf-8")
    assert "authenticationType: 'identityBased'" in routing
    assert "{ key: 'siteId', value: '$twin.tags.siteId'" in routing
    assert "source: 'TwinChangeEvents'" in routing and "source: 'DeviceMessages'" in routing


def test_lease_container_and_partition_key_match_the_code():
    assert "paths: ['/siteId']" in MAIN and "name: 'leases'" in MAIN
    function_app = (ROOT / "functions" / "function_app.py").read_text(encoding="utf-8")
    assert 'lease_container_name="leases"' in function_app
    assert "create_lease_container_if_not_exists=False" in function_app


def test_package_contains_the_app_shared_code_and_models(tmp_path):
    target = tmp_path / "app.zip"
    names = package(ROOT, target)
    assert {"function_app.py", "host.json", "requirements.txt"} <= set(names)
    assert "twinloop/reconcile.py" in names and "models/Press.json" in names
    assert not any("__pycache__" in n or n.endswith(".pyc") or "\\" in n for n in names)
    with zipfile.ZipFile(target) as archive:
        assert sorted(archive.namelist()) == sorted(names)


def test_package_refuses_an_incomplete_tree(tmp_path):
    (tmp_path / "functions").mkdir()
    with pytest.raises(FileNotFoundError, match=r"function_app\.py"):
        package(tmp_path, tmp_path / "x.zip")
