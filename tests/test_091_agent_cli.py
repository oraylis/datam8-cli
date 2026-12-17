"""Exercise the public CLI against disposable, self-contained solutions."""

import json
import os
import subprocess
import sys
from pathlib import Path, PureWindowsPath

import pytest
from fastapi.testclient import TestClient
from test_016_base_creation import BASE_ITEMS
from typer.testing import CliRunner

from datam8 import config, factory, solution, utils
from datam8.api.app import create_app
from datam8.app import app
from datam8.utils.file_safety import solution_lock


@pytest.fixture
def workspace(tmp_path):
    path = tmp_path / "CLI.dm8s"
    solution.init_solution(path)
    zones = path.parent / "base/Zones.json"
    zones.write_text(
        json.dumps(
            {"type": "zones", "zones": [{"name": "Raw", "targetName": "raw", "displayName": "Raw"}]}
        )
    )
    return path


def run(workspace, *args, stdin=None, code=0):
    result = CliRunner().invoke(app, [*args, "-s", str(workspace), "--json"], input=stdin)
    assert result.exit_code == code, (result.output, result.exception)
    payload = json.loads(result.stdout)
    assert len(result.stdout.splitlines()) == 1
    assert payload["ok"] == (code == 0)
    return payload


@pytest.mark.parametrize("kind", BASE_ITEMS)
def test_base_roundtrip_selected_collection(workspace, kind):
    target = next(
        path
        for path in (workspace.parent / "base").glob("*.json")
        if json.loads(path.read_text())["type"] == kind
    )
    before = set(workspace.parent.rglob("*.json"))
    data = {**BASE_ITEMS[kind], "name": "AgentItem"}
    locator = f"{kind}/Priority/AgentItem" if kind == "propertyValues" else f"{kind}/AgentItem"
    run(
        workspace,
        "create",
        locator,
        "--source-file",
        target.relative_to(workspace.parent).as_posix(),
        "--file",
        "-",
        stdin=json.dumps(data),
    )
    assert set(workspace.parent.rglob("*.json")) == before
    run(workspace, "update", locator, "--data", '{"displayName":"Changed"}')
    assert run(workspace, "show", locator)["item"]["data"]["displayName"] == "Changed"
    run(workspace, "clone", locator, locator.replace("AgentItem", "Copy"))
    run(workspace, "rename", locator, "Renamed")
    renamed = locator.replace("AgentItem", "Renamed")
    assert any(row["name"] == "Renamed" for row in json.loads(target.read_text())[kind])
    run(workspace, "delete", renamed)
    assert run(workspace, "show", renamed, code=3)["error"]["code"] == "not_found"


def entity_data(name="Customer"):
    return {
        "name": name,
        "attributes": [
            {
                "name": "Id",
                "ordinalNumber": 1,
                "attributeType": "Regular",
                "dataType": {"type": "int", "nullable": False},
                "dateAdded": "2026-01-01T00:00:00Z",
            }
        ],
        "sources": [],
        "relationships": [],
        "transformations": [],
    }


def test_nested_updates_batch_failure_and_reload(workspace):
    locator = "modelEntities/Raw/Customer"
    run(workspace, "create", locator, "--data", json.dumps(entity_data()))
    operations = [
        {
            "op": "update",
            "locator": locator,
            "at": ["attributes", {"name": "Id"}],
            "data": {"description": "Changed"},
        },
        {
            "op": "update",
            "locator": locator,
            "at": ["attributes", {"name": "Id"}, "dataType", "nullable"],
            "data": True,
        },
        {"op": "update", "locator": locator, "data": {"id": 999}},
        {"op": "delete", "locator": locator},
    ]
    response = run(
        workspace, "apply", "--file", "-", stdin=json.dumps({"operations": operations}), code=2
    )
    assert response["failedIndex"] == 2
    assert len(response["results"]) == 2
    attribute = run(workspace, "show", locator, "--at", '["attributes",{"name":"Id"}]')["item"][
        "data"
    ]
    assert attribute["description"] == "Changed"
    assert attribute["dataType"] == {"type": "int", "nullable": True}
    assert run(workspace, "update", locator, "--at", '["attributes",{}]', "--data", "{}", code=2)
    assert run(
        workspace,
        "update",
        locator,
        "--at",
        '["attributes",{"name":"missing"}]',
        "--data",
        "{}",
        code=2,
    )
    run(
        workspace,
        "create",
        locator,
        "--at",
        '["parameters"]',
        "--data",
        '{"name":"size","value":3}',
    )
    run(workspace, "delete", locator, "--at", '["parameters",{"name":"size"}]')
    assert run(workspace, "show", locator, "--at", '["parameters"]')["item"]["data"] == []
    invalid = {
        "operations": [{"op": "delete", "locator": locator}, {"op": "update", "locator": locator}]
    }
    run(workspace, "apply", "--file", "-", stdin=json.dumps(invalid), code=2)
    assert run(workspace, "show", locator)["item"]["data"]["name"] == "Customer"


def test_apply_can_update_a_newly_referenced_function(workspace):
    locator = "modelEntities/Raw/Customer"
    entity = entity_data()
    entity["transformations"] = [
        {"stepNo": 1, "kind": "function", "name": "Clean", "function": {"source": "a.py"}}
    ]
    run(workspace, "create", locator, "--data", json.dumps(entity))
    directory = workspace.parent / "model/Raw"
    (directory / "a.py").write_bytes(b"# original")
    (directory / "b.py").write_bytes(b"# existing")
    operations = [
        {
            "op": "update",
            "locator": locator,
            "at": ["transformations", 0, "function", "source"],
            "data": "b.py",
        },
        {"op": "functions.update", "locator": locator, "stepNo": 1, "sourceCode": "# changed"},
    ]
    run(workspace, "apply", "--file", "-", stdin=json.dumps({"operations": operations}))
    assert (directory / "a.py").read_bytes() == b"# original"
    assert (directory / "b.py").read_bytes() == b"# changed"
    shown = run(workspace, "functions", "show", locator, "--step-no", "1")
    assert shown["item"]["sourceCode"] == "# changed"


@pytest.mark.parametrize(
    "extra", [{"delete_extra_fields": ["owner"]}, {"replace_extra_fields": "x"}]
)
def test_cli_update_preserves_custom_fields_named_like_options(workspace, extra):
    path = workspace.parent / "base/PropertyValues.json"
    row = {"property": "mode", "name": "Default", "owner": "keep", **extra}
    path.write_text(
        json.dumps({"type": "propertyValues", "propertyValues": [row]}), encoding="utf-8"
    )
    run(workspace, "update", "propertyValues/mode/Default", "--data", '{"displayName":"Changed"}')
    assert json.loads(path.read_bytes())["propertyValues"] == [{**row, "displayName": "Changed"}]


def test_function_lifecycle_and_folder_move(workspace):
    locator = "modelEntities/Raw/Customer"
    created = run(workspace, "create", locator, "--data", json.dumps(entity_data()))
    assert created["item"]["id"] > 0
    run(
        workspace,
        "functions",
        "create",
        locator,
        "--step-no",
        "1",
        "--name",
        "Clean",
        "--source",
        "clean.py",
        "--file",
        "-",
        stdin="def transform(df):\n    return df\n",
    )
    file = workspace.parent / "model/Raw/clean.py"
    run(
        workspace,
        "functions",
        "create",
        locator,
        "--step-no",
        "2",
        "--name",
        "Other",
        "--source",
        "clean.py",
        "--code",
        "overwritten",
        code=2,
    )
    run(workspace, "functions", "update", locator, "--step-no", "1", "--code", "# changed\n")
    assert file.read_text() == "# changed\n"
    run(workspace, "functions", "move", locator, "clean.txt", "--name", "Clean", code=2)
    assert file.read_text() == "# changed\n"
    run(workspace, "functions", "move", locator, "scripts/clean.py", "--name", "Clean")
    assert not file.exists()
    run(workspace, "move", locator, "modelEntities/Raw/Sub/Customer")
    locator = "modelEntities/Raw/Sub/Customer"
    assert (
        run(workspace, "functions", "show", locator, "--name", "Clean")["item"]["sourceCode"]
        == "# changed\n"
    )
    run(workspace, "functions", "move", locator, "../../../escape.py", "--name", "Clean", code=2)
    run(workspace, "functions", "delete", locator, "--name", "Clean")
    assert not list((workspace.parent / "model").rglob("*.py"))
    run(workspace, "create", "folders/Raw/Folder", "--data", '{"id":101}')
    assert run(workspace, "show", "folders/Raw/Folder")["item"]["data"]["path"] == "Raw/Folder"


def test_cli_and_api_updates_persist_the_same_payload(workspace):
    run(workspace, "update", "dataTypes/int", "--data", '{"displayName":"CLI"}')
    config.set_solution(workspace)
    config.lazy = True
    factory.create_model()
    client = TestClient(create_app())
    assert client.patch("/entities/dataTypes/int", json={"displayName": "API"}).status_code == 200
    assert client.post("/model/save").status_code == 204
    assert client.put("/entities/folders/Raw/ApiFolder", json={"id": 102}).status_code == 200
    assert client.post("/model/save").status_code == 204
    assert (workspace.parent / "model/Raw/ApiFolder/.properties.json").is_file()
    assert run(workspace, "show", "dataTypes/int")["item"]["data"]["displayName"] == "API"


def test_api_save_detects_write_from_separate_cli_process(workspace, monkeypatch):
    locator = "modelEntities/Raw/Customer"
    run(workspace, "create", locator, "--data", json.dumps(entity_data()))
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    assert (
        client.patch(f"/entities/{locator}", json={"displayName": "API pending"}).status_code == 200
    )
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "datam8",
            "update",
            locator,
            "-s",
            str(workspace),
            "--data",
            json.dumps({"displayName": "CLI saved"}),
            "--json",
        ],
        capture_output=True,
        check=True,
        text=True,
    )
    assert json.loads(process.stdout)["ok"]
    response = client.post("/model/save")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"
    entity = factory.get_model().modelEntities["Raw/Customer"]
    assert json.loads(entity.source_file.read_bytes())["displayName"] == "CLI saved"
    assert entity.has_changed and entity.entity.displayName == "API pending"


@pytest.mark.parametrize("absolute", [False, True])
def test_external_cli_and_api_receipts(tmp_path, monkeypatch, absolute):
    workspace = tmp_path / "Solution/External.dm8s"
    base = tmp_path / "shared/Base"
    model = tmp_path / "shared/Model"
    settings = {
        "basePath": base.as_posix() if absolute else "../shared/Base",
        "modelPath": model.as_posix() if absolute else "../shared/Model",
    }

    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-m", "datam8", *args, "-s", str(workspace), "--json"],
            cwd=tmp_path,
            check=True,
            capture_output=True,
            encoding="utf-8",
        )
        return json.loads(process.stdout)

    cli("init", "External", "--settings", json.dumps(settings))
    (base / "Zones.json").write_text(
        json.dumps(
            {
                "type": "zones",
                "zones": [{"name": "Raw", "targetName": "raw", "displayName": "Raw"}],
            }
        )
    )
    assert cli("show", "zones/Raw")["item"]["sourceFile"] == "../shared/Base/Zones.json"
    base_file = base / "Zones.json"
    placement = base_file.as_posix() if absolute else "../shared/Base/Zones.json"
    base_create = cli(
        "create",
        "zones/Other",
        "--source-file",
        placement,
        "--data",
        '{"targetName":"other","displayName":"Other"}',
    )
    assert base_create["files"] == ["../shared/Base/Zones.json"]
    assert [zone["name"] for zone in json.loads(base_file.read_bytes())["zones"]] == [
        "Raw",
        "Other",
    ]
    locator = "modelEntities/Raw/Group/Customer"
    customer = model / "Raw/Group/Customer.json"
    path = "../shared/Model/Raw/Group/Customer.json"
    created = cli("create", locator, "--data", json.dumps(entity_data()))
    assert created["files"] == [path]
    assert json.loads(customer.read_bytes())["name"] == "Customer"
    assert cli("list", "modelEntities")["items"][0]["sourceFile"] == path
    assert cli("show", locator)["item"]["sourceFile"] == path
    assert cli("update", locator, "--data", '{"displayName":"External"}')["files"] == [path]
    assert json.loads(customer.read_bytes())["displayName"] == "External"

    source = model / "Shared/clean.py"
    receipt = "../shared/Model/Shared/clean.py"
    result = cli(
        "functions",
        "create",
        locator,
        "--step-no",
        "1",
        "--name",
        "Clean",
        "--source",
        "../../Shared/clean.py",
        "--code",
        "# hello",
    )
    assert receipt in result["files"] and source.read_bytes() == b"# hello"
    assert cli("functions", "list", locator)["items"][0]["sourceFile"] == receipt
    assert cli("functions", "show", locator, "--step-no", "1")["item"]["sourceCode"] == "# hello"
    assert cli("functions", "update", locator, "--step-no", "1", "--code", "# updated")[
        "files"
    ] == [receipt]
    assert source.read_bytes() == b"# updated"
    result = cli("functions", "move", locator, "../../Shared/new.py", "--step-no", "1")
    moved_source = source.with_name("new.py")
    assert "../shared/Model/Shared/new.py" in result["files"]
    assert moved_source.read_bytes() == b"# updated"
    assert not source.exists()
    target_locator = "modelEntities/Raw/Other/Customer"
    target = model / "Raw/Other/Customer.json"
    assert locator in cli("move", locator, target_locator)["deleted"]
    assert not customer.exists() and target.is_file()
    assert (
        cli("functions", "show", target_locator, "--name", "Clean")["item"]["sourceCode"]
        == "# updated"
    )
    assert cli("functions", "delete", target_locator, "--name", "Clean")["changed"] == [
        target_locator
    ]
    assert json.loads(target.read_bytes())["transformations"] == []
    assert moved_source.read_bytes() == b"# updated"

    monkeypatch.setattr(config, "solution_folder_path", workspace.parent)
    monkeypatch.setattr(config, "solution_path", workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    entity_id = created["item"]["id"]
    response = client.post(
        f"/functions/{entity_id}",
        json={"stepNo": 2, "name": "Local", "source": "local.py", "sourceCode": "# API"},
    )
    assert response.status_code == 204, response.text
    assert target.with_name("local.py").read_bytes() == b"# API"
    assert client.delete(f"/functions/{entity_id}/2").status_code == 204
    assert not target.with_name("local.py").exists()
    assert target_locator in cli("delete", target_locator)["deleted"]
    assert not target.exists()


def test_relative_paths_across_windows_drives():
    path = PureWindowsPath("D:/Metadata/Model/Customer.json")
    assert utils.relative_path(path, PureWindowsPath("C:/Workspace")) == path


def test_process_json_stdout_exit_codes_and_schema(workspace):
    env = {
        **os.environ,
        "PYTHONPATH": str(Path(__file__).parents[1] / "src"),
        "PYTHONIOENCODING": "cp1252",
    }
    run(workspace, "update", "dataTypes/int", "--data", json.dumps({"displayName": "Größe 中文"}))
    commands = [
        (["update", "dataTypes/int", "--file", "-", "-s", str(workspace)], 0),
        (["list", "zones", "--limit", "0", "-s", str(workspace)], 0),
        (["show", "dataTypes/absent", "-s", str(workspace)], 3),
        (["update"], 2),
        (["schema", "modelEntities", "--at", '["attributes","description"]'], 0),
        (["show", "dataTypes/int", "--fields", "displayName", "-s", str(workspace)], 0),
    ]
    for args, code in commands:
        result = subprocess.run(
            [sys.executable, "-m", "datam8", *args, "--json"],
            capture_output=True,
            input=json.dumps({"displayName": "Größe 中文"}, ensure_ascii=False)
            if "--file" in args
            else None,
            text=True,
            encoding="utf-8",
            env=env,
        )
        assert result.returncode == code, result.stderr
        assert json.loads(result.stdout)["ok"] == (code == 0)
        assert len(result.stdout.splitlines()) == 1
        if "displayName" in args:
            assert json.loads(result.stdout)["item"]["data"]["displayName"] == "Größe 中文"


def test_noninteractive_init_root_options_and_missing_solution(tmp_path, monkeypatch):
    monkeypatch.setenv("DATAM8_SOLUTION_PATH", str(tmp_path / "environment.dm8s"))
    path = tmp_path / "new/CLI.dm8s"
    result = run(path, "init", "CLI")
    assert Path(result["item"]["solutionFile"]).is_file()
    result = CliRunner().invoke(
        app, ["-s", str(path), "solution", "show", "--json", "--fields", "basePath"]
    )
    assert result.exit_code == 0
    assert json.loads(result.stdout)["item"] == {"basePath": "base"}
    configured_path = tmp_path / "configured/CLI.dm8s"
    configured = run(
        configured_path,
        "init",
        "CLI",
        "--settings",
        json.dumps({"basePath": "Metadata", "modelPath": "Entities"}),
    )
    assert Path(configured["item"]["solutionFile"]).is_file()
    configured_solution = json.loads(configured_path.read_text(encoding="utf-8"))
    assert configured_solution["basePath"] == "Metadata"
    assert configured_solution["modelPath"] == "Entities"
    assert (configured_path.parent / "Metadata" / "DataSources.json").is_file()
    run(tmp_path / "absent.dm8s", "list", code=3)
    run(path, "init", "CLI", code=2)
    run(tmp_path / "bad.dm8s", "init", "../bad", code=2)


def test_solution_update_cli_and_api_share_validation(workspace, monkeypatch):
    patch = {
        "generatorTargets": [
            {"name": "secondary", "sourcePath": "Generate2", "outputPath": "Output2"}
        ]
    }
    cli_result = run(workspace, "solution", "update", "--data", json.dumps(patch))
    assert cli_result["item"]["generatorTargets"][0]["name"] == "secondary"
    original = workspace.read_text(encoding="utf-8")
    invalid = run(
        workspace,
        "solution",
        "update",
        "--data",
        '{"schemaVersion":"invalid"}',
        code=2,
    )
    assert invalid["error"]["code"] == "validation_error"
    assert workspace.read_text(encoding="utf-8") == original

    config.set_solution(workspace)
    config.lazy = True
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    response = client.patch("/solution", json={"schemaVersion": "invalid"})
    assert response.status_code == 400
    assert workspace.read_text(encoding="utf-8") == original

    response = client.patch(
        "/solution",
        json={
            "generatorTargets": [
                {"name": "api", "sourcePath": "GenerateApi", "outputPath": "OutputApi"}
            ]
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["generatorTargets"][0]["name"] == "api"
    assert factory.get_model().solution.generatorTargets[0].name == "api"
    assert json.loads(workspace.read_text(encoding="utf-8"))["generatorTargets"][0]["name"] == "api"


@pytest.mark.parametrize("field", ["basePath", "modelPath"])
@pytest.mark.parametrize("kind", ["missing", "file"])
def test_solution_update_requires_directories(workspace, monkeypatch, field, kind):
    original = workspace.read_bytes()
    value = "../nowhere" if kind == "missing" else workspace.name
    patch = {field: value}
    result = run(workspace, "solution", "update", "--data", json.dumps(patch), code=2)
    assert result["error"]["code"] == "validation_error"
    assert result["error"]["details"]["field"] == field
    assert workspace.read_bytes() == original

    config.set_solution(workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    active = factory.create_model()
    client = TestClient(create_app())
    response = client.patch("/solution", json=patch)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "validation_error"
    assert response.json()["details"]["field"] == field
    assert workspace.read_bytes() == original
    assert factory.get_model() is active


def test_solution_update_accepts_empty_external_directories(workspace, tmp_path_factory):
    external = tmp_path_factory.mktemp("shared")
    (external / "Base").mkdir()
    (external / "Model").mkdir()
    patch = {
        "basePath": (external / "Base").relative_to(workspace.parent, walk_up=True).as_posix(),
        "modelPath": (external / "Model").as_posix(),
    }
    run(workspace, "solution", "update", "--data", json.dumps(patch))
    settings = json.loads(workspace.read_bytes())
    assert {field: settings[field] for field in patch} == patch


def test_solution_update_distinguishes_lock_from_external_changes(workspace, monkeypatch):
    config.set_solution(workspace)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    patch = {"diagramPath": "NewDiagrams"}
    original = workspace.read_bytes()
    with solution_lock(workspace):
        response = client.patch("/solution", json=patch)
        assert response.status_code == 409
        assert response.json()["code"] == "locked"
        assert "retry" in response.json()["hint"]
        assert "Try again" in response.json()["message"]
        result = run(workspace, "solution", "update", "--data", json.dumps(patch), code=1)
        assert result["error"]["code"] == "locked"
        assert workspace.read_bytes() == original

    assert client.patch("/solution", json=patch).status_code == 200
    external = workspace.read_bytes() + b"\n"
    workspace.write_bytes(external)
    response = client.patch("/solution", json={"diagramPath": "Other"})
    assert response.status_code == 409
    assert response.json()["code"] == "conflict"
    assert response.json()["details"]["files"] == [str(config.solution_path)]
    assert workspace.read_bytes() == external


def test_solution_update_rejects_unloadable_candidate_without_writing(workspace, monkeypatch):
    broken = workspace.parent / "Broken"
    broken.mkdir()
    (broken / "Invalid.json").write_text("{}", encoding="utf-8")
    original = workspace.read_bytes()
    patch = {"modelPath": "Broken"}
    rejected = run(workspace, "solution", "update", "--data", json.dumps(patch), code=2)
    assert rejected["error"]["code"] == "validation_error"
    assert workspace.read_bytes() == original

    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    active = factory.create_model()
    client = TestClient(create_app())
    response = client.patch("/solution", json=patch)
    assert response.status_code == 400, response.text
    assert workspace.read_bytes() == original
    assert factory.get_model() is active
    assert client.get("/solution").json()["modelPath"] == "model"


@pytest.mark.parametrize("entry_point", ["cli", "api"])
def test_solution_update_preserves_path_spelling(workspace, monkeypatch, entry_point):
    original = json.loads(workspace.read_text(encoding="utf-8"))
    original["basePath"] = "./base"
    original["generatorTargets"] = [
        {
            "name": name,
            "isDefault": index == 0,
            "sourcePath": f"./generate/{name}",
            "outputPath": f"output/{name}",
        }
        for index, name in enumerate(["databricks", "docs"])
    ]
    workspace.write_text(json.dumps(original), encoding="utf-8")

    config.set_solution(workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    settings = client.get("/solution/full").json()["solution"]
    assert settings == client.get("/solution").json()
    assert settings["basePath"] == "./base"
    assert settings["generatorTargets"] == original["generatorTargets"]
    assert run(workspace, "solution", "show")["item"] == original
    targets = settings["generatorTargets"]
    targets[0]["isDefault"] = False
    targets[1]["isDefault"] = True
    targets[1]["outputPath"] = "./output/docs"
    patch = {"basePath": settings["basePath"], "generatorTargets": targets}
    if entry_point == "cli":
        run(workspace, "solution", "update", "--data", json.dumps(patch))
    else:
        response = client.patch("/solution", json=patch)
        assert response.status_code == 200, response.text

    original["generatorTargets"][0]["isDefault"] = False
    original["generatorTargets"][1]["isDefault"] = True
    original["generatorTargets"][1]["outputPath"] = "./output/docs"
    assert json.loads(workspace.read_text(encoding="utf-8")) == original


@pytest.mark.parametrize("entry_point", ["cli", "api"])
@pytest.mark.parametrize("output_type", ["parent-relative", "absolute"])
def test_solution_update_accepts_existing_external_output(
    workspace, monkeypatch, entry_point, output_type
):
    original = json.loads(workspace.read_text(encoding="utf-8"))
    output = "../output"
    if output_type == "absolute":
        output = workspace.parent.with_name("external-output").as_posix()
    original["generatorTargets"][0]["outputPath"] = output
    workspace.write_text(json.dumps(original), encoding="utf-8")

    config.set_solution(workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    patch = {"diagramPath": "./diagrams"}
    if entry_point == "cli":
        settings = run(workspace, "solution", "update", "--data", json.dumps(patch))["item"]
    else:
        response = client.patch("/solution", json=patch)
        assert response.status_code == 200, response.text
        settings = response.json()

    assert settings["generatorTargets"][0]["outputPath"] == output
    assert settings["diagramPath"] == "./diagrams"
    assert json.loads(workspace.read_text(encoding="utf-8")) == original | patch


@pytest.mark.parametrize("entry_point", ["cli", "api"])
def test_solution_update_adds_and_renames_targets(workspace, monkeypatch, entry_point):
    original = json.loads(workspace.read_text(encoding="utf-8"))
    original["generatorTargets"][0]["sourcePath"] = "./generate"
    original["generatorTargets"][0]["outputPath"] = "./output"
    workspace.write_text(json.dumps(original), encoding="utf-8")
    config.set_solution(workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    client = TestClient(create_app())
    settings = client.get("/solution").json()
    renamed = settings["generatorTargets"][0] | {"name": "renamed"}
    added = {
        "name": "added",
        "sourcePath": "./generate/new",
        "outputPath": "output/new",
        "isDefault": False,
    }
    patch = {"generatorTargets": [added, renamed]}

    if entry_point == "cli":
        saved = run(workspace, "solution", "update", "--data", json.dumps(patch))["item"]
    else:
        response = client.patch("/solution", json=patch)
        assert response.status_code == 200, response.text
        saved = response.json()

    assert saved["generatorTargets"] == [added, renamed]
    assert renamed["sourcePath"] == "./generate"
    assert renamed["outputPath"] == "./output"
    assert json.loads(workspace.read_text(encoding="utf-8"))["generatorTargets"] == [added, renamed]


@pytest.mark.parametrize("entry_point", ["cli", "api"])
def test_solution_update_rejects_invalid_path_type(workspace, monkeypatch, entry_point):
    original = workspace.read_bytes()
    config.set_solution(workspace)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)
    factory.create_model()
    patch = {"diagramPath": 123}
    if entry_point == "cli":
        result = run(workspace, "solution", "update", "--data", json.dumps(patch), code=2)
        assert result["error"]["code"] == "validation_error"
    else:
        response = TestClient(create_app()).patch("/solution", json=patch)
        assert response.status_code == 400, response.text
        assert response.json()["code"] == "validation_error"
    assert workspace.read_bytes() == original


def test_api_create_solution_uses_initial_settings_and_backend_defaults(workspace, tmp_path):
    config.set_solution(workspace)
    config.lazy = True
    factory._model = None
    client = TestClient(create_app())
    save_dir = tmp_path / "NewSolution"
    response = client.post(
        "/solution/new-project",
        json={
            "saveDir": str(save_dir),
            "solutionName": "Analytics",
            "settings": {
                "basePath": "Metadata",
                "modelPath": "Entities",
                "pluginsPath": "Connectors",
                "diagramPath": "Diagrams",
                "generatorTargets": [
                    {
                        "name": "warehouse",
                        "isDefault": True,
                        "sourcePath": "Templates/Warehouse",
                        "outputPath": "Generated/Warehouse",
                    }
                ],
            },
        },
    )

    assert response.status_code == 200, response.text
    solution_path = Path(response.json()["solutionPath"])
    persisted = json.loads(solution_path.read_text(encoding="utf-8"))
    assert persisted["basePath"] == "Metadata"
    assert persisted["modelPath"] == "Entities"
    assert persisted["pluginsPath"] == "Connectors"
    assert persisted["diagramPath"] == "Diagrams"
    assert Path(persisted["generatorTargets"][0]["sourcePath"]).as_posix() == "Templates/Warehouse"
    assert (save_dir / "Metadata" / "DataSources.json").is_file()
    assert (save_dir / "Entities").is_dir()
    assert (save_dir / "Connectors").is_dir()
    assert (save_dir / "Diagrams").is_dir()
    assert (save_dir / "Templates/Warehouse").is_dir()
    assert (save_dir / "Generated/Warehouse").is_dir()


@pytest.mark.parametrize(
    ("settings", "message"),
    [
        ({"schemaVersion": "invalid"}, "managed by migrations"),
        ({"modelPath": "Analytics.dm8s/Model"}, "Expected a directory"),
    ],
)
def test_api_create_solution_rejects_invalid_settings_without_writing(tmp_path, settings, message):
    client = TestClient(create_app())
    save_dir = tmp_path / "NewSolution"
    response = client.post(
        "/solution/new-project",
        json={"saveDir": str(save_dir), "solutionName": "Analytics", "settings": settings},
    )
    assert response.status_code == 400
    assert message in response.text
    assert not save_dir.exists()


def test_api_create_solution_requires_empty_directory(tmp_path):
    client = TestClient(create_app())
    save_dir = tmp_path / "Existing"
    save_dir.mkdir()
    (save_dir / "keep.txt").write_text("keep", encoding="utf-8")
    response = client.post(
        "/solution/new-project",
        json={"saveDir": str(save_dir), "solutionName": "Analytics"},
    )
    assert response.status_code == 400
    assert (save_dir / "keep.txt").read_text(encoding="utf-8") == "keep"


def test_secret_stdin_batch_and_plugin_json(workspace, monkeypatch):
    from datam8 import secrets
    from datam8.cmd import secret as secret_commands

    stored = {}

    class MemorySecrets:
        def get_secret(self, path):
            return stored.get(str(path))

        def set_secret(self, path, value, force=False):
            stored[str(path)] = value

    monkeypatch.setattr(secrets, "SecretResolver", MemorySecrets)
    monkeypatch.setattr(secret_commands, "SecretResolver", MemorySecrets)
    run(workspace, "secrets", "check", "Agent/password", code=3)
    value = "private-test-value"
    receipt = run(workspace, "secrets", "set", "Agent/password", "--file", "-", stdin=value)
    assert value not in json.dumps(receipt)
    assert run(workspace, "secrets", "check", "Agent/password")["item"]["available"]
    run(
        workspace,
        "apply",
        "--file",
        "-",
        stdin=json.dumps(
            {
                "operations": [
                    {"op": "secrets.set", "path": "Agent/password", "value": value, "force": True}
                ]
            }
        ),
    )
    assert stored["Agent/password"] == value
    assert (
        run(workspace, "plugins", "show", "builtin:SQLServer")["item"]["manifest"]["id"]
        == "builtin:SQLServer"
    )


@pytest.mark.parametrize("json_output", [False, True])
def test_secret_show_is_unavailable_without_accessing_keyring(workspace, monkeypatch, json_output):
    from datam8.cmd import secret as secret_commands

    def forbidden_resolver():
        pytest.fail("Removed secret command must not access the keyring")

    monkeypatch.setattr(secret_commands, "SecretResolver", forbidden_resolver)
    args = ["secrets", "show", "Agent/password", "-s", str(workspace)]
    result = CliRunner().invoke(app, [*args, "--json"] if json_output else args, input="y\n")
    assert result.exit_code == 2, result.output
    if json_output:
        response = json.loads(result.stdout)
        assert response["ok"] is False
        assert "No such command" in response["error"]["message"]
    else:
        assert "No such command" in result.stderr


def test_ambiguous_selectors_and_shared_function_sources(workspace):
    locator = "modelEntities/Raw/Shared"
    data = entity_data("Shared")
    data["attributes"].append({**data["attributes"][0], "ordinalNumber": 2})
    run(workspace, "create", locator, "--data", json.dumps(data))
    run(
        workspace, "update", locator, "--at", '["attributes",{"name":"Id"}]', "--data", "{}", code=2
    )
    run(
        workspace,
        "functions",
        "create",
        locator,
        "--step-no",
        "1",
        "--name",
        "First",
        "--source",
        "shared.py",
        "--code",
        "# shared",
    )
    run(
        workspace,
        "create",
        locator,
        "--at",
        '["transformations"]',
        "--data",
        '{"stepNo":2,"kind":"function","name":"Second","function":{"source":"shared.py"}}',
    )
    file = workspace.parent / "model/Raw/shared.py"
    run(workspace, "functions", "delete", locator, "--step-no", "1")
    assert file.read_text() == "# shared"
    run(workspace, "functions", "delete", locator, "--step-no", "2")
    assert not file.exists()


@pytest.fixture
def generation_workspace(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "mode", config.RunMode.CLI)
    path = tmp_path / "solution/CLI.dm8s"
    solution.init_solution(path)
    descriptor = json.loads(path.read_text())
    descriptor["generatorTargets"] = [
        {"name": "test", "isDefault": True, "sourcePath": "templates", "outputPath": "output"}
    ]
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    modules = path.parent / "templates/__modules"
    modules.mkdir(parents=True)
    (modules / "payload.py").write_text(
        "from pathlib import Path\n"
        "from datam8.generate import register_payload, BasePayload\n"
        "@register_payload('test.j2')\n"
        "def cli_test_payload(model, cache):\n"
        "    return [BasePayload({'text': 'generated'}, Path('test.txt'))]\n",
        encoding="utf-8",
    )
    (path.parent / "templates/test.j2").write_text("{{ data.text }}", encoding="utf-8")
    return path


@pytest.mark.parametrize("output", ["output", "../output", "absolute"])
@pytest.mark.parametrize("mode", ["human", "json", "batch"])
def test_generate_output_paths(generation_workspace, output, mode):
    path = generation_workspace
    if output == "absolute":
        output = (path.parent.parent / "output").as_posix()
    descriptor = json.loads(path.read_text())
    descriptor["generatorTargets"][0]["outputPath"] = output
    path.write_text(json.dumps(descriptor), encoding="utf-8")
    if mode == "batch":
        receipt = run(path, "apply", "--file", "-", stdin='{"operations":[{"op":"generate"}]}')
        receipt = receipt["results"][0]
    elif mode == "json":
        receipt = run(path, "generate")
    else:
        result = CliRunner().invoke(app, ["generate", "-s", str(path)])
        assert result.exit_code == 0, result.output
        assert result.stdout.strip() == "Generation successful"
    if mode != "human":
        assert receipt["target"] == "test"
        assert receipt["outputPath"] == output
    assert (path.parent / output / "test.txt").read_text() == "generated"


@pytest.mark.parametrize("failure", ["target", "template", "module"])
@pytest.mark.parametrize("mode", ["human", "json", "batch"])
def test_generate_errors_keep_cli_output_and_batch_receipts(generation_workspace, failure, mode):
    path = generation_workspace
    target = "missing" if failure == "target" else "test"
    if failure == "template":
        (path.parent / "templates/test.j2").write_text("{{ data.missing }}", encoding="utf-8")
    if failure == "module":
        (path.parent / "templates/__modules/payload.py").write_text(
            "import datam8_review_missing_module_42\n", encoding="utf-8"
        )
    batch = {
        "operations": [
            {"op": "update", "locator": "dataTypes/int", "data": {"displayName": "Before"}},
            {"op": "generate", "target": target},
            {"op": "update", "locator": "dataTypes/int", "data": {"displayName": "After"}},
        ]
    }
    args = ["apply", "--file", "-", "--json"] if mode == "batch" else ["generate", target]
    if mode == "json":
        args.append("--json")
    result = subprocess.run(
        [sys.executable, "-m", "datam8", *args, "-s", str(path)],
        input=json.dumps(batch) if mode == "batch" else None,
        capture_output=True,
        text=True,
        encoding="utf-8",
        env={**os.environ, "PYTHONPATH": str(Path(__file__).parents[1] / "src")},
    )
    assert result.returncode == 1, result.stderr
    assert result.stderr
    if mode == "human":
        assert not result.stdout.strip()
        return
    response = json.loads(result.stdout)
    assert len(result.stdout.splitlines()) == 1
    assert response["ok"] is False
    assert response["error"]["code"] == "execution_error"
    if mode == "batch":
        assert response["failedIndex"] == 1
        assert len(response["results"]) == 1
        assert response["results"][0]["op"] == "update"
        assert run(path, "show", "dataTypes/int")["item"]["data"]["displayName"] == "Before"
