import asyncio
import json
import os
import shutil
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from datam8 import config, factory, functions, generate
from datam8.api.app import create_app
from datam8.errors import Datam8Error
from datam8.model.model import EntityFileRef
from datam8.operations import ModelSession, Operation
from datam8.utils import importer
from datam8_model.model import ModelEntity


@pytest.fixture
def function_solution(tmp_path, monkeypatch):
    root = tmp_path.resolve()

    def write(relative, content):
        file = root / relative
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_text(json.dumps(content), encoding="utf-8")
        return file

    solution = write(
        "Functions.dm8s",
        {
            "schemaVersion": "2.0.0",
            "basePath": "Base",
            "modelPath": "Model",
            "pluginsPath": "Plugins",
            "generatorTargets": [
                {"name": "test", "sourcePath": "Generate", "outputPath": "Output"}
            ],
        },
    )
    write(
        "Base/Zones.json",
        {
            "type": "zones",
            "zones": [{"name": "Core", "targetName": "core", "displayName": "Core"}],
        },
    )
    entity = {
        "id": 1,
        "name": "Customer",
        "attributes": [
            {
                "ordinalNumber": 1,
                "name": "Id",
                "attributeType": "ID",
                "dataType": {"type": "int", "nullable": False},
                "dateAdded": "2026-01-01T00:00:00Z",
            }
        ],
        "sources": [],
        "relationships": [],
        "transformations": [],
    }
    monkeypatch.setattr(config, "solution_path", solution)
    monkeypatch.setattr(config, "solution_folder_path", root)
    monkeypatch.setattr(config, "lazy", True)
    monkeypatch.setattr(factory, "_model", None)

    def load(
        source,
        actual_source=None,
        shared=False,
        missing=False,
        neighbour_source=None,
        folder="Core",
        second_source=None,
    ):
        transformations = [
            {"stepNo": 1, "kind": "function", "name": "Clean", "function": {"source": source}},
            {
                "stepNo": 2,
                "kind": "function",
                "name": "Again",
                "function": {"source": second_source or source},
            },
            {"stepNo": 3, "kind": "builtin", "name": "Builtin"},
        ]
        write(f"Model/{folder}/Customer.json", {**entity, "transformations": transformations})
        file = (root / "Model" / folder / (actual_source or source)).resolve()
        if not missing:
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text("def transform(df):\n    return df\n", encoding="utf-8")
        if shared or neighbour_source is not None:
            write(
                "Model/Core/Neighbour.json",
                {
                    **entity,
                    "id": 2,
                    "name": "Neighbour",
                    "transformations": [
                        {
                            "stepNo": 1,
                            "kind": "function",
                            "name": "Shared",
                            "function": {"source": neighbour_source or actual_source or source},
                        }
                    ],
                },
            )
        factory._model = asyncio.run(factory.load_model(solution))
        return TestClient(create_app()), root, file

    return load


LAYOUTS = [
    ("clean.py", "clean.py"),
    ("Customer/clean.py", "Customer/clean.py"),
    ("clean.py", "Customer/clean.py"),
    ("scripts/clean.py", "scripts/clean.py"),
]


def test_case_only_rename_preserves_entity_after_reload(function_solution):
    client, _, source = function_solution("clean.py")
    original = source.with_name("Customer.json")
    target = source.with_name("customer.json")
    same_file = target.exists() and target.samefile(original)
    before = original.read_bytes()
    response = client.post(
        "/entities/rename", json={"from": "modelEntities/Core/Customer", "to": "customer"}
    )
    if same_file:
        assert response.status_code == 409, response.text
        assert factory.get_model().get_unsaved_entities() == ([], [])
        assert original.read_bytes() == before
    else:
        assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    assert client.post("/model/reload").status_code == 200
    wrapper = factory.get_model().modelEntities.get_by_id(1)
    assert wrapper.entity.name == ("Customer" if same_file else "customer")
    assert wrapper.source_file.is_file()
    assert client.get("/functions/1/1").status_code == 200


def test_move_rejects_same_metadata_path_before_staging(function_solution, monkeypatch):
    client, _, source = function_solution("clean.py")
    original = source.with_name("Customer.json")
    target = source.with_name("customer.json")
    model = factory.get_model()
    model.modelEntities["Core/Customer"].update(displayName="Pending")
    pending = model.get_unsaved_entities()
    resolve = Path.resolve

    def resolve_case_insensitive(path, *args, **kwargs):
        return resolve(original if path == target else path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", resolve_case_insensitive)
    response = client.post(
        "/entities/move-single",
        json={"from": "modelEntities/Core/Customer", "to": "modelEntities/Core/customer"},
    )
    assert response.status_code == 409, response.text
    assert model.get_unsaved_entities() == pending
    assert not model.has_locator("modelEntities/Core/customer")
    assert client.post("/model/save").status_code == 204
    assert json.loads(original.read_bytes())["displayName"] == "Pending"


def test_entity_file_ref_never_deletes_a_file_with_a_pending_replacement(function_solution):
    function_solution("clean.py")
    model = factory.get_model()
    wrapper = model.modelEntities["Core/Customer"]
    before = wrapper.source_file.read_bytes()
    ref = model._model_files[wrapper.source_file]
    with pytest.raises(Datam8Error) as error:
        ref.update(wrappers=[wrapper.model_copy(deep=True)], deleted=[wrapper])
    assert error.value.code == "conflict"
    assert wrapper.source_file.read_bytes() == before
    assert ref.locators == [wrapper.locator]


@pytest.mark.parametrize(
    "source, actual_source", LAYOUTS, ids=["direct", "nested", "legacy", "other-nested"]
)
def test_rename_keeps_function_files_and_reload_resolves_them(
    function_solution, source, actual_source
):
    client, root, file = function_solution(source, actual_source)
    original = file.read_bytes()
    response = client.post(
        "/entities/rename", json={"from": "modelEntities/Core/Customer", "to": "Renamed"}
    )
    assert response.status_code == 200, response.text
    response = client.post("/model/save")
    assert response.status_code == 204, response.text
    assert not (root / "Model/Core/Customer.json").exists()
    assert file.read_bytes() == original
    saved = json.loads((root / "Model/Core/Renamed.json").read_text())
    assert saved["transformations"][0]["function"]["source"] == actual_source
    assert saved["transformations"][1]["function"]["source"] == actual_source
    assert not (root / "Model/Core/Renamed").exists()
    assert client.post("/model/reload").status_code == 200
    response = client.get("/functions/1/1")
    assert response.status_code == 200, response.text
    assert response.json()["item"]["source_code"] == file.read_text(encoding="utf-8")
    response = client.get("/functions/1")
    assert response.status_code == 200, response.text
    assert len(response.json()["items"]) == 2
    assert (
        client.post("/functions/1/1", json={"sourceCode": "# edited after rename\n"}).status_code
        == 204
    )
    assert file.read_text() == "# edited after rename\n"


@pytest.mark.parametrize(
    "source, actual_source", LAYOUTS, ids=["direct", "nested", "legacy", "other-nested"]
)
@pytest.mark.parametrize("missing", [False, True], ids=["existing", "missing"])
def test_delete_entity_removes_only_its_function_files(
    function_solution, source, actual_source, missing
):
    client, root, file = function_solution(source, actual_source, missing=missing)
    unrelated = root / "Model/Core/keep.py"
    unrelated.write_text("# unrelated", encoding="utf-8")
    response = client.delete("/entities/modelEntities/Core/Customer")
    assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    assert not (root / "Model/Core/Customer.json").exists()
    assert not file.exists()
    assert unrelated.read_text() == "# unrelated"
    if file.parent != unrelated.parent:
        assert not file.parent.exists()
    assert client.post("/model/reload").status_code == 200


@pytest.mark.parametrize(
    "source, actual_source", LAYOUTS, ids=["direct", "nested", "legacy", "other-nested"]
)
def test_delete_preserves_function_referenced_by_another_entity(
    function_solution, source, actual_source
):
    client, root, file = function_solution(source, actual_source, shared=True)
    original = file.read_bytes()
    assert client.delete("/entities/modelEntities/Core/Customer").status_code == 200
    assert client.post("/model/save").status_code == 204
    assert file.read_bytes() == original
    assert (root / "Model/Core/Neighbour.json").exists()
    assert client.post("/model/reload").status_code == 200
    assert client.get("/functions/2/1").status_code == 200
    assert client.delete("/entities/modelEntities/Core/Neighbour").status_code == 200
    assert client.post("/model/save").status_code == 204
    assert not file.exists()


def test_delete_preserves_sources_outside_entity_directory(function_solution):
    client, root, file = function_solution("../shared.py")
    assert client.delete("/entities/modelEntities/Core/Customer").status_code == 200
    assert client.post("/model/save").status_code == 204
    assert file.read_text().startswith("def transform")
    assert not (root / "Model/Core/Customer.json").exists()


def test_folder_delete_removes_referenced_functions_and_empty_directories(function_solution):
    client, root, file = function_solution("Customer/clean.py")
    assert client.delete("/entities/modelEntities/Core/").status_code == 200
    assert client.post("/model/save").status_code == 204
    assert not file.exists()
    assert not (root / "Model/Core").exists()


def test_direct_source_takes_precedence_over_legacy_folder(function_solution):
    client, root, file = function_solution("clean.py")
    legacy = root / "Model/Core/Customer/clean.py"
    legacy.parent.mkdir()
    legacy.write_text("# keep unreferenced legacy file", encoding="utf-8")
    assert client.delete("/entities/modelEntities/Core/Customer").status_code == 200
    assert client.post("/model/save").status_code == 204
    assert not file.exists()
    assert legacy.read_text() == "# keep unreferenced legacy file"


def test_entity_move_preserves_target_functions_on_save(function_solution):
    client, root, file = function_solution("Customer/clean.py")
    # Keep one step to exercise a physical move, rather than repeated references.
    wrapper = factory.get_model().modelEntities["Core/Customer"]
    wrapper.entity.transformations = wrapper.entity.transformations[:1]
    original = file.read_bytes()
    response = client.post(
        "/entities/move",
        json={
            "from": "modelEntities/Core/Customer",
            "to": "modelEntities/Core/Archive/Customer",
        },
    )
    assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    target = root / "Model/Core/Archive/Customer/clean.py"
    assert target.read_bytes() == original
    assert not file.exists()
    assert client.post("/model/reload").status_code == 200
    assert client.get("/functions/1/1").status_code == 200


def test_move_does_not_delete_unreferenced_legacy_fallback(function_solution):
    client, root, _ = function_solution("clean.py")
    legacy = root / "Model/Core/Customer/clean.py"
    legacy.parent.mkdir()
    legacy.write_text("# unreferenced fallback", encoding="utf-8")
    wrapper = factory.get_model().modelEntities["Core/Customer"]
    wrapper.entity.transformations = wrapper.entity.transformations[:1]
    response = client.post(
        "/entities/move",
        json={
            "from": "modelEntities/Core/Customer",
            "to": "modelEntities/Core/Archive/Customer",
        },
    )
    assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    assert legacy.read_text() == "# unreferenced fallback"
    assert (root / "Model/Core/Archive/clean.py").exists()


def test_api_function_create_and_delete_use_cli_operations(function_solution):
    client, root, _ = function_solution("clean.py", missing=True)
    response = client.post(
        "/functions/1",
        json={
            "stepNo": 4,
            "name": "Created",
            "source": "created.py",
            "sourceCode": "def transform(df):\n    return df\n",
        },
    )
    assert response.status_code == 204, response.text
    source = root / "Model/Core/created.py"
    assert source.read_text(encoding="utf-8").startswith("def transform")
    assert client.get("/functions/1/4").json()["item"]["source_code"] == source.read_text()
    saved = json.loads((root / "Model/Core/Customer.json").read_text())
    assert any(item["name"] == "Created" for item in saved["transformations"])

    response = client.delete("/functions/1/Created")
    assert response.status_code == 204, response.text
    assert not source.exists()
    saved = json.loads((root / "Model/Core/Customer.json").read_text())
    assert not any(item["name"] == "Created" for item in saved["transformations"])


def test_api_function_create_converts_existing_non_function_step(function_solution):
    client, root, _ = function_solution("clean.py", missing=True)
    response = client.post(
        "/functions/1",
        json={
            "stepNo": 3,
            "name": "Builtin",
            "source": "builtin.py",
            "sourceCode": "def transform(df):\n    return df\n",
        },
    )
    assert response.status_code == 204, response.text
    entity = json.loads((root / "Model/Core/Customer.json").read_text(encoding="utf-8"))
    converted = next(item for item in entity["transformations"] if item["stepNo"] == 3)
    assert converted["kind"] == "function"
    assert converted["function"]["source"] == "builtin.py"
    assert (root / "Model/Core/builtin.py").is_file()


def test_api_function_create_rejects_collision_and_non_python_source(function_solution):
    client, root, _ = function_solution("clean.py", missing=True)
    source = root / "Model/Core/created.py"
    source.write_text("# preserve", encoding="utf-8")
    body = {"stepNo": 4, "name": "Created", "source": "created.py", "sourceCode": "new"}
    response = client.post("/functions/1", json=body)
    assert response.status_code == 409
    assert source.read_text(encoding="utf-8") == "# preserve"

    response = client.post("/functions/1", json={**body, "source": "created.txt"})
    assert response.status_code == 400
    assert source.read_text(encoding="utf-8") == "# preserve"


@pytest.mark.parametrize("stage_deletion", [False, True])
def test_api_function_mutations_leave_other_entity_pending(function_solution, stage_deletion):
    client, root, _ = function_solution("clean.py", shared=True)
    neighbour = root / "Model/Core/Neighbour.json"
    original = neighbour.read_bytes()
    endpoint = "/entities/modelEntities/Core/Neighbour"
    response = (
        client.delete(endpoint)
        if stage_deletion
        else client.patch(endpoint, json={"description": "Pending"})
    )
    assert response.status_code == 200
    pending = client.get("/model/unsaved").json()

    response = client.post(
        "/functions/1",
        json={"stepNo": 4, "name": "New", "source": "new.py", "sourceCode": "# created"},
    )
    assert response.status_code == 204, response.text
    assert (root / "Model/Core/new.py").is_file()
    assert neighbour.read_bytes() == original
    assert client.get("/model/unsaved").json() == pending

    response = client.delete("/functions/1/4")
    assert response.status_code == 204, response.text
    assert not (root / "Model/Core/new.py").exists()
    assert neighbour.read_bytes() == original
    assert client.get("/model/unsaved").json() == pending
    assert client.post("/model/save").status_code == 204
    if stage_deletion:
        assert not neighbour.exists()
    else:
        assert json.loads(neighbour.read_bytes())["description"] == "Pending"


@pytest.mark.parametrize("shared", [False, True])
def test_api_function_delete_accepts_other_entities_legacy_references(function_solution, shared):
    client, root, source = function_solution(
        "clean.py",
        neighbour_source="../Core/clean.py" if shared else "../shared.py",
    )
    legacy = root / "Model/shared.py"
    legacy.write_text("# preserve", encoding="utf-8")
    for step in (1, 2):
        response = client.delete(f"/functions/1/{step}")
        assert response.status_code == 204, response.text
    entity = json.loads((root / "Model/Core/Customer.json").read_bytes())
    assert [step["name"] for step in entity["transformations"]] == ["Builtin"]
    assert source.exists() == shared
    assert legacy.read_text(encoding="utf-8") == "# preserve"


def test_api_function_delete_preserves_disk_reference_with_pending_edit(function_solution):
    client, root, source = function_solution("clean.py", shared=True)
    neighbour = root / "Model/Core/Neighbour.json"
    original = neighbour.read_bytes()
    assert (
        client.patch(
            "/entities/modelEntities/Core/Neighbour", json={"transformations": []}
        ).status_code
        == 200
    )
    for step in (1, 2):
        response = client.delete(f"/functions/1/{step}")
        assert response.status_code == 204, response.text
    assert neighbour.read_bytes() == original
    assert source.is_file()


def test_api_function_delete_rolls_back_if_source_cannot_be_removed(function_solution, monkeypatch):
    client, root, source = function_solution("clean.py")
    assert client.delete("/functions/1/1").status_code == 204
    entity = root / "Model/Core/Customer.json"
    original = entity.read_bytes()
    unlink = type(source).unlink

    def fail_unlink(path, *args, **kwargs):
        if path == source:
            raise PermissionError("locked source")
        return unlink(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(type(source), "unlink", fail_unlink)
        with pytest.raises(PermissionError, match="locked source"):
            client.delete("/functions/1/2")
    assert entity.read_bytes() == original
    assert client.get("/functions/1/2").status_code == 200
    assert client.get("/model/unsaved").json()["count"] == 0
    assert client.delete("/functions/1/2").status_code == 204
    assert not source.exists()


class InterruptedFunctionSave(BaseException):
    pass


@pytest.mark.parametrize("same_entity", [True, False])
def test_force_move_rejects_referenced_destination_before_staging(function_solution, same_entity):
    client, _, source = function_solution(
        "a.py",
        second_source="./b.py" if same_entity else None,
        neighbour_source=None if same_entity else "../Core/b.py",
    )
    target = source.with_name("b.py")
    target.write_bytes(b"# other code")
    assert client.post("/model/reload").status_code == 200
    model = factory.get_model()
    wrapper = model.modelEntities["Core/Customer"]
    original = {p: p.read_bytes() for p in (source, target, wrapper.source_file)}
    response = client.post("/functions/1/1/move", json={"newPath": target.name, "force": True})
    assert response.status_code == 409, response.text
    assert model.get_unsaved_entities() == ([], [])
    assert not wrapper._function_moves
    assert wrapper.entity.transformations[0].function.source == source.name
    assert client.post("/model/save").status_code == 204
    assert all(p.read_bytes() == data for p, data in original.items())


@pytest.mark.parametrize("local_first", [True, False])
def test_force_entity_move_cannot_replace_its_own_shared_function(function_solution, local_first):
    local, shared = "clean.py", "../After/clean.py"
    _, root, _ = function_solution(
        local if local_first else shared,
        second_source=shared if local_first else local,
        folder="Core/Before",
    )
    source = root / "Model/Core/Before/clean.py"
    target = root / "Model/Core/After/clean.py"
    target.parent.mkdir(exist_ok=True)
    source.write_bytes(b"# local")
    target.write_bytes(b"# shared")
    model = asyncio.run(factory.load_model(config.solution_path))
    with pytest.raises(FileExistsError):
        model.move_entities(
            "modelEntities/Core/Before/Customer", "modelEntities/Core/After/Customer", force=True
        )
    assert model.get_unsaved_entities() == ([], [])
    assert source.read_bytes() == b"# local"
    assert target.read_bytes() == b"# shared"


def test_force_move_cannot_replace_an_alias_of_a_referenced_file(function_solution):
    client, _, source = function_solution("a.py", second_source="b.py")
    target = source.with_name("b.py")
    alias = source.with_name("B.py")
    target.write_bytes(b"# other")
    if not alias.exists():
        alias.hardlink_to(target)
    assert alias.samefile(target)
    assert client.post("/model/reload").status_code == 200
    response = client.post("/functions/1/1/move", json={"newPath": alias.name, "force": True})
    assert response.status_code == 409, response.text
    assert factory.get_model().get_unsaved_entities() == ([], [])
    assert target.read_bytes() == b"# other"
    assert source.is_file()


def test_function_create_cannot_overwrite_a_staged_move(function_solution):
    client, _, source = function_solution("clean.py")
    target = source.with_name("pending.py")
    assert client.post("/functions/1/1/move", json={"newPath": target.name}).status_code == 204
    response = client.post(
        "/functions/1",
        json={"stepNo": 4, "name": "New", "source": target.name, "sourceCode": "# overwrite"},
    )
    assert response.status_code == 409, response.text
    assert not target.exists()
    assert client.post("/model/save").status_code == 204
    assert target.read_bytes() == source.read_bytes()


@pytest.mark.parametrize("failure", [OSError, InterruptedFunctionSave])
def test_force_function_move_rolls_back_both_sources(function_solution, monkeypatch, failure):
    client, root, source = function_solution("clean.py")
    model = factory.get_model()
    wrapper = model.modelEntities["Core/Customer"]
    wrapper.update(transformations=wrapper.entity.transformations[:1])
    model.save()
    target = source.with_name("target.py")
    target.write_bytes(b"# existing destination")
    entity = root / "Model/Core/Customer.json"
    original = {p: p.read_bytes() for p in (entity, source, target)}
    response = client.post("/functions/1/1/move", json={"newPath": target.name, "force": True})
    assert response.status_code == 204, response.text
    assert all(p.read_bytes() == data for p, data in original.items())
    assert client.get("/functions/1/1").json()["item"]["source_code"] == source.read_text()

    update = EntityFileRef.update

    def fail_after_write(self, **kwargs):
        update(self, **kwargs)
        assert target.read_bytes() == original[source]
        raise failure("after writing metadata")

    unlink = Path.unlink

    def interrupt_after_removal(path, *args, **kwargs):
        result = unlink(path, *args, **kwargs)
        if path == source:
            raise failure("after removing original")
        return result

    with monkeypatch.context() as patch:
        if failure is InterruptedFunctionSave:
            patch.setattr(Path, "unlink", interrupt_after_removal)
        else:
            patch.setattr(EntityFileRef, "update", fail_after_write)
        with pytest.raises(failure):
            model.save()

    if failure is InterruptedFunctionSave:
        factory._model = asyncio.run(factory.load_model(config.solution_path))
        assert client.get("/functions/1/1").json()["item"]["source_code"] == source.read_text()
        assert (
            client.post(
                "/functions/1/1/move", json={"newPath": target.name, "force": True}
            ).status_code
            == 204
        )
    else:
        assert factory.get_model().modelEntities["Core/Customer"].has_changed
    assert all(p.read_bytes() == data for p, data in original.items())

    assert client.post("/model/save").status_code == 204
    assert target.read_bytes() == original[source]
    assert not source.exists()


@pytest.mark.parametrize("folder", [False, True])
def test_tree_move_keeps_shared_function_and_rolls_back_on_target_error(
    function_solution, monkeypatch, folder
):
    client, root, source = function_solution("clean.py", neighbour_source="../Core/clean.py")
    entity = root / "Model/Core/Customer.json"
    before = entity.read_bytes()
    if folder:
        # Move just this subtree, leaving the neighbouring entity outside it.
        original_dir = root / "Model/Core/Before"
        original_dir.mkdir()
        entity = entity.rename(original_dir / entity.name)
        source = source.rename(original_dir / source.name)
        neighbour = root / "Model/Core/Neighbour.json"
        neighbour.write_text(neighbour.read_text().replace("../Core/clean.py", "Before/clean.py"))
        factory._model = asyncio.run(factory.load_model(config.solution_path))

    name = "Core/Before/" if folder else "Core/Customer"
    destination = "Core/After/" if folder else "Core/After/Customer"
    response = client.post(
        "/entities/move",
        json={"from": f"modelEntities/{name}", "to": f"modelEntities/{destination}"},
    )
    assert response.status_code == 200, response.text
    original = source.read_bytes()
    target = root / "Model/Core/After/clean.py"
    assert source.read_bytes() == original
    assert not target.exists()
    replace = Path.replace

    def fail_move(path, destination):
        if destination == target:
            raise PermissionError("locked destination")
        return replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_move)
        with pytest.raises(PermissionError, match="locked destination"):
            client.post("/model/save")
    assert source.read_bytes() == original
    assert entity.read_bytes() == before
    assert not target.exists()
    assert client.post("/model/save").status_code == 204
    assert not entity.exists()
    assert target.read_bytes() == original
    assert client.get("/functions/2/1").json()["item"]["source_code"] == source.read_text()


@pytest.mark.parametrize("failure", [OSError, InterruptedFunctionSave])
def test_function_create_recovers_metadata_and_new_file(function_solution, monkeypatch, failure):
    _, root, _ = function_solution("clean.py")
    entity = root / "Model/Core/Customer.json"
    target = entity.with_name("created.py")
    before = entity.read_bytes()
    wrapper = factory.get_model().modelEntities["Core/Customer"]
    update = EntityFileRef.update

    def fail_after_write(self, **kwargs):
        update(self, **kwargs)
        assert target.read_bytes() == b"# new"
        raise failure("create interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(EntityFileRef, "update", fail_after_write)
        with pytest.raises(failure, match="create interrupted"):
            ModelSession(model=factory.get_model()).execute(
                Operation(
                    op="functions.create",
                    locator="modelEntities/Core/Customer",
                    data={
                        "stepNo": 4,
                        "name": "New",
                        "kind": "function",
                        "function": {"source": target.name},
                    },
                    source_code="# new",
                )
            )
    if failure is InterruptedFunctionSave:
        factory._model = asyncio.run(factory.load_model(config.solution_path))
        wrapper = factory.get_model().modelEntities["Core/Customer"]
    assert entity.read_bytes() == before
    assert not target.exists()
    assert not wrapper.has_changed
    assert [t.stepNo for t in wrapper.entity.transformations] == [1, 2, 3]


def test_function_update_is_atomic_and_does_not_save_other_edits(function_solution, monkeypatch):
    client, root, source = function_solution("clean.py", shared=True)
    other = factory.get_model().modelEntities["Core/Neighbour"]
    other.update(displayName="Pending")
    before = (root / "Model/Core/Neighbour.json").read_bytes()
    original = source.read_bytes()
    source.chmod(0o640)
    mode = source.stat().st_mode
    replace = Path.replace

    def fail_replacement(path, destination):
        if destination == source:
            assert path.read_bytes() == b"# edited"
            raise PermissionError("locked source")
        return replace(path, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", fail_replacement)
        with pytest.raises(PermissionError, match="locked source"):
            client.post("/functions/1/1", json={"sourceCode": "# edited"})
    assert source.read_bytes() == original
    assert client.post("/functions/1/1", json={"sourceCode": "# edited"}).status_code == 204
    assert source.read_bytes() == b"# edited"
    assert source.stat().st_mode == mode
    assert other.source_file.read_bytes() == before
    assert other.has_changed


@pytest.mark.parametrize("pending_delete", [False, True])
def test_selective_entity_delete_keeps_persisted_shared_reference(
    function_solution, pending_delete
):
    client, root, source = function_solution("clean.py", neighbour_source="../Core/clean.py")
    model = factory.get_model()
    other = model.modelEntities["Core/Neighbour"]
    before = other.source_file.read_bytes()
    if pending_delete:
        model.delete_entities("modelEntities/Core/Neighbour")
    else:
        other.update(transformations=[])
    model.delete_entities("modelEntities/Core/Customer")
    saved = client.post("/model/save", json={"locator": "modelEntities/Core/Customer"})
    assert saved.status_code == 204, saved.text
    assert not (root / "Model/Core/Customer.json").exists()
    assert other.source_file.read_bytes() == before
    assert source.is_file()
    assert other.is_deleted if pending_delete else other.has_changed
    if pending_delete:
        assert client.post("/model/save").status_code == 204
        assert not source.exists()


def test_newly_cloned_entity_can_update_its_existing_function(function_solution):
    client, _, original = function_solution("clean.py")
    target = original.parent / "Copy/clean.py"
    target.parent.mkdir()
    target.write_bytes(b"# copy")
    response = client.put(
        "/entities/clone",
        json={
            "locator": "modelEntities/Core/Customer",
            "newLocator": "modelEntities/Core/Copy/Customer",
        },
    )
    assert response.status_code == 200, response.text
    clone = factory.get_model().modelEntities["Core/Copy/Customer"]
    assert client.post("/model/save").status_code == 204
    response = client.post(f"/functions/{clone.entity.id}/1", json={"sourceCode": "# edited"})
    assert response.status_code == 204, response.text
    assert target.read_bytes() == b"# edited"
    assert original.read_bytes().startswith(b"def transform")


@pytest.mark.parametrize("external_edit", [False, True])
def test_newly_referenced_source_is_tracked_from_patch(function_solution, external_edit):
    client, _, original = function_solution("clean.py")
    target = original.with_name("existing.py")
    target.write_bytes(b"# existing")
    steps = [
        {"stepNo": 1, "name": "Clean", "kind": "function", "function": {"source": target.name}}
    ]
    response = client.patch(
        "/entities/modelEntities/Core/Customer", json={"transformations": steps}
    )
    assert response.status_code == 200, response.text
    if external_edit:
        target.write_bytes(b"# external")
        assert client.post("/model/save").status_code == 204
    response = client.post("/functions/1/1", json={"sourceCode": "# edit"})
    if external_edit:
        assert response.status_code == 409, response.text
        assert response.json()["details"]["files"] == [str(target)]
        assert target.read_bytes() == b"# external"
    else:
        assert response.status_code == 204, response.text
        assert target.read_bytes() == b"# edit"
    assert original.read_bytes().startswith(b"def transform")


def test_independent_models_can_save_disjoint_files_and_reload_after_conflict(function_solution):
    function_solution("clean.py", shared=True)
    first = factory.get_model()
    second = asyncio.run(factory.load_model(config.solution_path))
    stale = second.modelEntities["Core/Customer"]
    first.modelEntities["Core/Customer"].update(displayName="First")
    first.save()
    saved = stale.source_file.read_bytes()
    second.modelEntities["Core/Neighbour"].update(displayName="Independent")
    second.save()
    stale.update(displayName="Stale")
    with pytest.raises(Datam8Error) as error:
        second.save()
    assert error.value.code == "conflict"
    assert error.value.details["files"] == [str(stale.source_file)]
    assert stale.source_file.read_bytes() == saved
    assert stale.has_changed
    assert stale.entity.displayName == "Stale"
    reloaded = asyncio.run(factory.load_model(config.solution_path))
    for label in ("Retry", "Next edit"):
        reloaded.modelEntities["Core/Customer"].update(displayName=label)
        reloaded.save()
        assert json.loads(stale.source_file.read_bytes())["displayName"] == label


@pytest.mark.parametrize("kind", ["changed", "deleted", "created", "descriptor", "function"])
def test_save_conflicts_do_not_touch_any_affected_files(function_solution, kind):
    client, root, source = function_solution("clean.py", shared=True)
    model = factory.get_model()
    other = model.modelEntities["Core/Neighbour"]
    other.update(displayName="Pending")
    metadata = root / "Model/Core/Customer.json"
    target = source.with_name("new.py")
    assert client.post("/functions/1/1/move", json={"newPath": target.name}).status_code == 204
    if kind == "changed":
        conflict = metadata
        conflict.write_bytes(conflict.read_bytes() + b"\n")
    elif kind == "deleted":
        conflict = metadata
        conflict.unlink()
    elif kind == "created":
        conflict = target
        conflict.write_bytes(b"# external destination")
    elif kind == "descriptor":
        conflict = config.solution_path
        conflict.write_bytes(conflict.read_bytes() + b"\n")
    else:
        conflict = source
        conflict.write_bytes(b"# external source")
    originals = {
        p: p.read_bytes() if p.exists() else None
        for p in (metadata, other.source_file, source, target, config.solution_path)
    }
    response = client.post("/model/save")
    assert response.status_code == 409, response.text
    assert response.json()["code"] == "conflict"
    assert response.json()["details"]["files"] == [str(conflict)]
    assert model.modelEntities["Core/Customer"].has_changed and other.has_changed
    assert all((p.read_bytes() if p.exists() else None) == data for p, data in originals.items())


@pytest.mark.parametrize("absolute", [True, False])
def test_model_save_with_external_solution_paths(
    function_solution, tmp_path_factory, monkeypatch, absolute
):
    _, root, source = function_solution("clean.py")
    external = tmp_path_factory.mktemp("external-model")
    target_model = (root / "Model").rename(external / "Model")
    target_base = (root / "Base").rename(external / "Base")
    descriptor = json.loads(config.solution_path.read_bytes())
    paths = (target_base, target_model)
    if not absolute:
        paths = tuple(path.relative_to(root, walk_up=True) for path in paths)
    descriptor.update(basePath=str(paths[0]), modelPath=str(paths[1]))
    config.solution_path.write_text(json.dumps(descriptor), encoding="utf-8")
    model = asyncio.run(factory.load_model(config.solution_path))
    model.move_entities("modelEntities/Core/Customer", "modelEntities/Core/Archive/Customer")
    moved = target_model / "Core/Archive/clean.py"
    old = target_model / source.relative_to(root / "Model")
    original = old.read_bytes()
    original_json = old.with_name("Customer.json").read_bytes()
    create = EntityFileRef.create

    def interrupt(self, **kwargs):
        create(self, **kwargs)
        if self.file_path.parent == moved.parent:
            assert moved.read_bytes() == original
            raise InterruptedFunctionSave

    with monkeypatch.context() as patch:
        patch.setattr(EntityFileRef, "create", interrupt)
        with pytest.raises(InterruptedFunctionSave):
            model.save()
    model = asyncio.run(factory.load_model(config.solution_path))
    assert old.read_bytes() == original
    assert old.with_name("Customer.json").read_bytes() == original_json
    assert not moved.exists()
    model.move_entities("modelEntities/Core/Customer", "modelEntities/Core/Archive/Customer")
    model.save()
    assert moved.read_bytes() == original
    assert asyncio.run(factory.load_model(config.solution_path)).has_locator(
        "modelEntities/Core/Archive/Customer"
    )


@pytest.mark.parametrize("operation", ["function", "entity", "folder"])
def test_api_update_rejects_pending_move_of_shared_source(function_solution, operation):
    location = "Core/Before" if operation == "folder" else "Core"
    client, root, source = function_solution(
        "clean.py",
        folder=location,
        neighbour_source="../" + location + "/clean.py",
    )
    initial = source.read_bytes()
    if operation == "function":
        target = source.with_name("moved.py")
        response = client.post("/functions/1/1/move", json={"newPath": target.name})
    else:
        target = root / "Model/Core/After/clean.py"
        origin = "Core/Before/" if operation == "folder" else "Core/Customer"
        dest = "Core/After/" if operation == "folder" else "Core/After/Customer"
        response = client.post(
            "/entities/move",
            json={"from": f"modelEntities/{origin}", "to": f"modelEntities/{dest}"},
        )
    assert response.is_success, response.text
    pending = factory.get_model().get_unsaved_entities()
    for entity_id in (1, 2):
        denied = client.post(f"/functions/{entity_id}/1", json={"sourceCode": "# new"})
        assert denied.status_code == 409, denied.text
        assert denied.json()["code"] == "conflict"
    assert source.read_bytes() == initial
    assert not target.exists()
    assert factory.get_model().get_unsaved_entities() == pending
    assert client.post("/model/save").status_code == 204
    assert client.post("/functions/1/1", json={"sourceCode": "# new"}).status_code == 204
    assert target.read_bytes() == b"# new"
    assert source.read_bytes() == initial
    assert client.post("/functions/2/1", json={"sourceCode": "# shared"}).status_code == 204
    assert source.read_bytes() == b"# shared"
    assert target.read_bytes() == b"# new"


def test_update_rejects_an_alias_of_a_pending_source(function_solution):
    client, _, source = function_solution(
        "clean.py", second_source="other.py", neighbour_source="CLEAN.py"
    )
    alias = source.with_name("CLEAN.py")
    if not alias.exists():
        alias.hardlink_to(source)
    assert client.post("/model/reload").status_code == 200
    assert client.post("/functions/1/1/move", json={"newPath": "new.py"}).status_code == 204
    response = client.post("/functions/2/1", json={"sourceCode": "# overwrite"})
    assert response.status_code == 409, response.text
    assert source.read_bytes().startswith(b"def transform")
    assert alias.samefile(source)
    assert client.post("/model/save").status_code == 204
    assert source.with_name("new.py").read_bytes() == alias.read_bytes()
    assert alias.samefile(source)


@pytest.mark.parametrize("collision", ["locator", "metadata", "function", "staged_function"])
def test_folder_move_validates_every_target_before_staging(function_solution, collision):
    client, root, source = function_solution(
        "clean.py", folder="Core/Before", neighbour_source="other.py"
    )
    model_dir = root / "Model/Core"
    second = model_dir / "Neighbour.json"
    second.rename(model_dir / "Before/Neighbour.json")
    (model_dir / "Before/other.py").write_bytes(b"# other")
    dest = model_dir / "After"
    dest.mkdir()
    if collision == "locator":
        data = json.loads((model_dir / "Before/Neighbour.json").read_bytes())
        (dest / "Neighbour.json").write_text(json.dumps({**data, "id": 3}), encoding="utf-8")
    elif collision == "function":
        (dest / "other.py").write_bytes(b"# occupied")
    elif collision == "staged_function":
        data = json.loads((model_dir / "Before/Neighbour.json").read_bytes())
        (model_dir / "Outside.json").write_text(
            json.dumps({**data, "id": 3, "name": "Outside"}), encoding="utf-8"
        )
        (model_dir / "other.py").write_bytes(b"# outside")
    model = factory._model = asyncio.run(factory.load_model(config.solution_path))
    if collision == "metadata":
        (dest / "Neighbour.json").write_bytes(b"# arrived after loading")
    if collision == "staged_function":
        assert (
            client.post("/functions/3/1/move", json={"newPath": "After/other.py"}).status_code
            == 204
        )
    model.modelEntities["Core/Before/Customer"].update(displayName="Pending")
    pending = model.get_unsaved_entities()
    response = client.post(
        "/entities/move",
        json={"from": "modelEntities/Core/Before/", "to": "modelEntities/Core/After/"},
    )
    assert response.status_code == 409, response.text
    assert model.get_unsaved_entities() == pending
    assert model.has_locator("modelEntities/Core/Before/Neighbour")
    assert model.has_locator("modelEntities/Core/Before/Customer")
    assert client.post("/model/save").status_code == 204
    assert json.loads(source.with_name("Customer.json").read_bytes())["displayName"] == "Pending"
    assert source.is_file()
    assert not (dest / "Customer.json").exists()
    assert not (dest / "clean.py").exists()


@pytest.mark.parametrize("collision", ["metadata", "function", "staged_function"])
def test_single_entity_move_preserves_pending_changes_on_collision(function_solution, collision):
    client, root, source = function_solution("clean.py", neighbour_source="other.py")
    (source.parent / "other.py").write_bytes(b"# neighbour")
    model = factory._model = asyncio.run(factory.load_model(config.solution_path))
    target = source.parent / "After"
    target.mkdir()
    if collision == "metadata":
        (target / "Customer.json").write_bytes(b"# appeared after load")
    elif collision == "function":
        (target / "clean.py").write_bytes(b"# existing source")
    else:
        staged = client.post("/functions/2/1/move", json={"newPath": "After/clean.py"})
        assert staged.status_code == 204, staged.text
    model.modelEntities["Core/Neighbour"].update(displayName="Existing edit")
    before = {path: path.read_bytes() for path in root.rglob("*") if path.is_file()}
    locators = set(model.modelEntities)
    pending = model.get_unsaved_entities()

    response = client.post(
        "/entities/move-single",
        json={"from": "modelEntities/Core/Customer", "to": "modelEntities/Core/After/Customer"},
    )

    assert response.status_code == 409, response.text
    assert set(model.modelEntities) == locators
    assert model.get_unsaved_entities() == pending
    assert model.modelEntities["Core/Neighbour"].entity.displayName == "Existing edit"
    assert {path: path.read_bytes() for path in root.rglob("*") if path.is_file()} == before


@pytest.mark.parametrize("layout", ["internal", "relative", "absolute"])
def test_delete_last_entity_keeps_configured_model_root(function_solution, layout):
    client, initial_root, _ = function_solution("scripts/clean.py", folder="Core/Deep")
    model_root = initial_root / "Model"
    settings = json.loads(config.solution_path.read_bytes())
    if layout != "internal":
        solution_root = initial_root / "Solution"
        solution_root.mkdir()
        descriptor = config.solution_path.rename(solution_root / "Functions.dm8s")
        settings["modelPath"] = "../Model" if layout == "relative" else model_root.as_posix()
        settings["basePath"] = "../Base"
        descriptor.write_text(json.dumps(settings), encoding="utf-8")
        config.set_solution(descriptor)
        factory._model = asyncio.run(factory.load_model(descriptor))
        client = TestClient(create_app())
    (model_root / "Core/Deep/Empty/Nested").mkdir(parents=True)
    unrelated = initial_root / "Unrelated"
    unrelated.mkdir()
    unrelated_file = unrelated / "keep.txt"
    unrelated_file.write_bytes(b"preserve")

    response = client.delete("/entities/modelEntities/Core/Deep/Customer")
    assert response.status_code == 200, response.text
    assert client.post("/model/save").status_code == 204
    assert model_root.is_dir()
    assert not list(model_root.iterdir())
    assert unrelated_file.read_bytes() == b"preserve"


@pytest.mark.parametrize(
    "relative",
    [
        "normalize.py",
        "functions/normalize.py",
        "./normalize.py",
        "../Shared/normalize.py",
        "../../Shared/normalize.py",
    ],
)
def test_api_function_paths_share_resolution_across_lifecycle(function_solution, relative):
    client, root, _ = function_solution("clean.py", folder="Core/Sub")
    directory = root / "Model/Core/Sub"
    target = (directory / relative).resolve()
    created = client.post(
        "/functions/1",
        json={"stepNo": 4, "name": "New", "source": relative, "sourceCode": "# new"},
    )
    assert created.status_code == 204, created.text
    assert target.read_bytes() == b"# new"
    assert client.get("/functions/1/4").json()["item"]["source_code"] == "# new"
    assert len(client.get("/functions/1").json()["items"]) == 3
    assert client.post("/functions/1/4", json={"sourceCode": "# changed"}).status_code == 204
    assert target.read_bytes() == b"# changed"
    assert (
        client.post("/functions/1/4/move", json={"newPath": "../../Shared/moved.py"}).status_code
        == 204
    )
    assert client.post("/model/save").status_code == 204
    new = root / "Model/Shared/moved.py"
    assert new.read_bytes() == b"# changed"
    assert client.delete("/functions/1/4").status_code == 204
    assert new.read_bytes() == b"# changed"
    assert len(client.get("/functions/1").json()["items"]) == 2


def test_function_links_follow_real_path_boundaries(function_solution):
    client, root, source = function_solution("clean.py")
    outside = root / "external.py"
    outside.write_bytes(b"# external")
    try:
        source.with_name("internal-link.py").symlink_to(source)
        source.with_name("external-link.py").symlink_to(outside)
    except OSError as err:
        pytest.skip(f"Cannot create symlink: {err}")
    wrapper = factory.get_model().modelEntities["Core/Customer"]
    for step, name in [(0, "internal-link.py"), (1, "external-link.py")]:
        wrapper.entity.transformations[step].function.source = name
    assert client.get("/functions/1/1").json()["item"]["source_code"] == source.read_text()
    assert client.post("/functions/1/1", json={"sourceCode": "# internal"}).status_code == 204
    assert source.read_bytes() == b"# internal"
    assert client.get("/functions/1/2").json()["item"]["source_code"] == "# external"
    assert client.post("/functions/1/2", json={"sourceCode": "# denied"}).status_code == 400
    denied = client.post("/functions/1/1/move", json={"newPath": "external-link.py", "force": True})
    assert denied.status_code == 400, denied.text
    assert outside.read_bytes() == b"# external"
    assert client.delete("/functions/1/2").status_code == 204
    assert outside.read_bytes() == b"# external"


def test_absolute_legacy_reference_remains_readable(function_solution, tmp_path_factory):
    source = tmp_path_factory.mktemp("legacy") / "absolute.py"
    client, _, _ = function_solution(source.as_posix())
    code = source.read_bytes()
    assert client.get("/functions/1/1").json()["item"]["source_code"] == source.read_text()
    assert client.post("/functions/1/1", json={"sourceCode": "# invalid"}).status_code == 400
    assert client.delete("/functions/1/1").status_code == 204
    assert source.read_bytes() == code


def test_python_function_update_uses_owning_model_and_detects_conflicts(function_solution):
    _, root, source = function_solution("clean.py")
    active = factory.get_model()
    functions.update_function(active.modelEntities["Core/Customer"], 1, "# active")
    assert source.read_bytes() == b"# active"

    subsolution = root / "Subsolution/Child.dm8s"
    subsolution.parent.mkdir()
    settings = json.loads(config.solution_path.read_bytes())
    settings.update(basePath="../Base", modelPath="../Submodel")
    subsolution.write_text(json.dumps(settings), encoding="utf-8")
    shutil.copytree(root / "Model", root / "Submodel")
    submodel = asyncio.run(factory.load_model(subsolution))
    wrapper = submodel.modelEntities["Core/Customer"]
    child_source = wrapper.source_file.with_name(source.name)

    with pytest.raises(Datam8Error, match="wrapper from the selected model"):
        functions.update_function(wrapper, 1, "# wrong model")
    assert child_source.read_bytes() == b"# active"
    functions.update_function(wrapper, 1, "# child", model=submodel)
    assert child_source.read_bytes() == b"# child"
    assert source.read_bytes() == b"# active"
    child_source.write_bytes(b"# external edit")
    with pytest.raises(Datam8Error) as error:
        functions.update_function(wrapper, 1, "# would overwrite", model=submodel)
    assert error.value.code == "conflict"
    assert child_source.read_bytes() == b"# external edit"


def test_pending_move_is_readable_during_generation_and_discarded_on_reload(
    function_solution, monkeypatch
):
    client, root, source = function_solution("clean.py")
    target = source.with_name("moved.py")
    modules = root / "Generate/__modules"
    modules.mkdir(parents=True)
    (modules / "pending_function_payload.py").write_text(
        "from pathlib import Path\n"
        "from datam8.functions import get_function\n"
        "from datam8.generate import BasePayload, register_payload\n"
        "@register_payload('function.j2')\n"
        "def pending_function(model, cache):\n"
        "    function = get_function(model.modelEntities['Core/Customer'], 1)\n"
        "    return [BasePayload((function.source_file_path.name, function.source_code), "
        "Path('function.txt'))]\n",
        encoding="utf-8",
    )
    (modules.parent / "function.j2").write_text("{{ data[0] }}\n{{ data[1] }}", encoding="utf-8")
    monkeypatch.setattr(generate, "payload_functions", {})

    assert client.post("/functions/1/1/move", json={"newPath": target.name}).status_code == 204
    try:
        generated = client.post("/model/generate", json={"target": "test"})
    finally:
        importer.clear_workspace_modules()
    assert generated.status_code == 200, generated.text
    assert (root / "Output/function.txt").read_text(encoding="utf-8") == (
        target.name + "\n" + source.read_text(encoding="utf-8")
    )
    assert not target.exists()
    assert client.post("/model/reload").status_code == 409
    assert client.post("/model/reload?force=true").status_code == 200
    assert not factory.get_model().get_unsaved_entities()[0]
    saved = client.get("/functions/1/1").json()["item"]
    assert Path(saved["source_file_path"]) == source
    assert source.is_file() and not target.exists()


@pytest.mark.parametrize("target", ["clean.txt", "../Shared/clean"])
def test_function_move_requires_python_target(function_solution, target):
    client, _, source = function_solution("clean.py")
    response = client.post("/functions/1/1/move", json={"newPath": target, "force": True})
    assert response.status_code == 400
    assert factory.get_model().get_unsaved_entities() == ([], [])
    assert source.is_file()


@pytest.mark.parametrize("operation", ["create", "move", "entity_move"])
def test_function_write_cannot_shadow_legacy_source(function_solution, operation):
    folder = "Core/Before" if operation == "entity_move" else "Core"
    source = "clean.py" if operation == "entity_move" else "a.py"
    client, root, original = function_solution(source, folder=folder, neighbour_source="clean.py")
    legacy = root / "Model/Core/Neighbour/clean.py"
    legacy.parent.mkdir()
    legacy.write_bytes(b"# neighbour")
    assert client.post("/model/reload").status_code == 200
    metadata = original.with_name("Customer.json")
    before = metadata.read_bytes()
    if operation == "create":
        response = client.post(
            "/functions/1",
            json={"stepNo": 4, "name": "New", "source": "clean.py", "sourceCode": "# customer"},
        )
    elif operation == "move":
        response = client.post("/functions/1/1/move", json={"newPath": "clean.py", "force": True})
    else:
        response = client.post(
            "/entities/move-single",
            json={
                "from": "modelEntities/Core/Before/Customer",
                "to": "modelEntities/Core/Customer",
            },
        )
    assert response.status_code == 409, response.text
    assert factory.get_model().get_unsaved_entities() == ([], [])
    assert metadata.read_bytes() == before
    assert original.is_file()
    assert not (legacy.parent.parent / "clean.py").exists()
    assert client.post("/model/reload").status_code == 200
    assert client.get("/functions/2/1").json()["item"]["source_code"] == "# neighbour"


def test_direct_file_does_not_conflict_with_explicit_legacy_path(function_solution):
    client, root, _ = function_solution("a.py", neighbour_source="Neighbour/clean.py")
    legacy = root / "Model/Core/Neighbour/clean.py"
    legacy.parent.mkdir()
    legacy.write_bytes(b"# neighbour")
    assert client.post("/model/reload").status_code == 200
    assert client.post("/functions/1/1/move", json={"newPath": "clean.py"}).status_code == 204
    assert client.post("/model/save").status_code == 204
    assert client.post("/model/reload").status_code == 200
    assert client.get("/functions/2/1").json()["item"]["source_code"] == "# neighbour"


def test_function_move_rechecks_new_legacy_reference_at_save(function_solution):
    client, root, original = function_solution("a.py")
    assert client.post("/functions/1/1/move", json={"newPath": "clean.py"}).status_code == 204
    folder = root / "Model/Core"
    row = json.loads((folder / "Customer.json").read_bytes())
    row.update(id=2, name="Neighbour")
    row["transformations"][0]["function"]["source"] = "clean.py"
    (folder / "Neighbour.json").write_text(json.dumps(row), encoding="utf-8")
    (folder / "Neighbour").mkdir()
    (folder / "Neighbour/clean.py").write_bytes(b"# legacy")
    response = client.post("/model/save")
    assert response.status_code == 409, response.text
    assert original.is_file()
    assert not (folder / "clean.py").exists()
    assert factory.get_model().modelEntities["Core/Customer"].has_changed


def test_function_save_reuses_only_unchanged_persisted_references(function_solution, monkeypatch):
    client, root, source = function_solution("a.py", neighbour_source="b.py")
    neighbour = root / "Model/Core/Neighbour.json"
    parse = ModelEntity.model_validate_json
    parsed = []

    def record(data, **kwargs):
        entity = parse(data, **kwargs)
        parsed.append(entity.name)
        return entity

    monkeypatch.setattr(ModelEntity, "model_validate_json", record)
    assert client.delete("/functions/1/1").status_code == 204
    assert parsed == []
    # Same size and timestamp, new reference. The second deletion must keep a.py.
    before = neighbour.stat()
    neighbour.write_bytes(neighbour.read_bytes().replace(b"b.py", b"a.py"))
    os.utime(neighbour, ns=(before.st_atime_ns, before.st_mtime_ns))
    assert client.delete("/functions/1/2").status_code == 204
    assert parsed == ["Neighbour"]
    assert source.is_file()
    # Discovering the external reference must not clear the original conflict.
    factory.get_model().modelEntities["Core/Neighbour"].update(displayName="Local")
    assert client.post("/model/save").status_code == 409
