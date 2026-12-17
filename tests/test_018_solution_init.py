import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from datam8 import config, factory, generate, solution
from datam8.api.app import create_app
from datam8.utils import importer
from datam8_model import base
from datam8_model.plugin import PluginManifest
from datam8_model.solution import Solution


def test_init_solution_creates_loadable_defaults(tmp_path: Path) -> None:
    solution_path = tmp_path / "blank" / "Blank.dm8s"

    solution.init_solution(solution_path)

    loaded = Solution.from_json_file(solution_path)
    assert loaded.modelPath == Path("model")
    assert loaded.basePath == Path("base")
    expected_files = {
        "AttributeTypes.json",
        "DataTypes.json",
        "Properties.json",
        "PropertyValues.json",
        "Zones.json",
        "DataSources.json",
        "DataSourceTypes.json",
        "DataProducts.json",
    }
    assert expected_files <= {path.name for path in (solution_path.parent / "base").glob("*.json")}
    for filename in expected_files:
        base.BaseEntities.from_json_file(solution_path.parent / "base" / filename)


@pytest.mark.parametrize("layout", ["internal", "relative", "absolute"])
def test_solution_paths_through_http_open_plugins_and_generation(tmp_path, monkeypatch, layout):
    current = tmp_path / "Current/Current.dm8s"
    solution.init_solution(current)
    monkeypatch.setattr(config, "solution_path", current)
    monkeypatch.setattr(config, "solution_folder_path", current.parent)
    monkeypatch.setattr(factory, "_model", None)
    monkeypatch.setattr(factory, "_plugin_manager", None)
    monkeypatch.setattr(generate, "payload_functions", {})
    monkeypatch.chdir(tmp_path)
    factory.create_model()

    root = tmp_path / "Created"
    storage = root if layout == "internal" else tmp_path / "Shared"
    paths = {
        name: storage / name
        for name in ("Base", "Model", "Plugins", "Diagrams", "Templates", "Output")
    }

    def setting(name):
        if layout == "absolute":
            return paths[name].as_posix()
        return f"./{name}" if layout == "internal" else f"../Shared/{name}"

    settings = {
        "basePath": setting("Base"),
        "modelPath": setting("Model"),
        "pluginsPath": setting("Plugins"),
        "diagramPath": setting("Diagrams"),
        "generatorTargets": [
            {
                "name": "local",
                "isDefault": True,
                "sourcePath": setting("Templates"),
                "outputPath": setting("Output"),
            }
        ],
    }
    if layout != "internal":
        paths["Base"].mkdir(parents=True)
        custom = paths["Base"] / "CustomZones.json"
        custom.write_bytes(b'{"type":"zones","zones":[]}')
        for name in ("Plugins", "Templates", "Output"):
            paths[name].mkdir()
            (paths[name] / "keep.txt").write_bytes(b"existing")

    try:
        with TestClient(create_app(token="test", workspace_switch=True)) as client:
            client.headers["Authorization"] = "Bearer test"
            client.headers["X-DataM8-Workspace"] = client.get("/workspace").json()["workspaceId"]
            response = client.post(
                "/solution/new-project",
                json={"saveDir": str(root), "solutionName": "External", "settings": settings},
            )
            assert response.status_code == 200, response.text
            descriptor = Path(response.json()["solutionPath"])
            assert all(path.is_dir() for path in paths.values())
            persisted = json.loads(descriptor.read_bytes())
            assert persisted == {"schemaVersion": config.latest_schema_version(), **settings}
            if layout != "internal":
                assert list(paths["Base"].iterdir()) == [custom]
                assert custom.read_bytes() == b'{"type":"zones","zones":[]}'
                for name in ("Plugins", "Templates", "Output"):
                    assert list(paths[name].iterdir()) == [paths[name] / "keep.txt"]

            (paths["Plugins"] / "path_test_connector.py").write_text(
                "class Marker:\n    value = 'external'\n"
            )
            manifest = PluginManifest(
                id="local",
                displayName="Local",
                version="1",
                capabilities=[],
                entryPoint="path_test_connector.py:Marker",
            )
            (paths["Plugins"] / "plugin.json").write_text(manifest.model_dump_json())
            modules = paths["Templates"] / "__modules"
            modules.mkdir()
            (modules / "persistence_path_payload.py").write_text(
                "from pathlib import Path\n"
                "from datam8.generate import BasePayload, register_payload\n"
                "@register_payload('test.jinja2')\n"
                "def path_test_payload(model, cache):\n"
                "    return [BasePayload('loaded', Path('test.txt'))]\n"
            )
            (paths["Templates"] / "test.jinja2").write_text("{{ data }}")
            switched = client.post("/workspace/open", json={"path": str(descriptor)})
            assert switched.status_code == 200, switched.text
            client.headers["X-DataM8-Workspace"] = switched.json()["workspaceId"]
            assert (
                client.get("/solution").json()["generatorTargets"] == settings["generatorTargets"]
            )
            assert factory.get_plugin_manager().get_plugin("local").value == "external"

            for clean in (False, True):
                generated = client.post(
                    "/model/generate", json={"target": "local", "cleanOutput": clean}
                )
                assert generated.status_code == 200, generated.text
                assert (paths["Output"] / "test.txt").read_bytes() == b"loaded"
            configured_diagrams = paths["Diagrams"].with_name("NewDiagrams")
            updated_path = setting("Diagrams").replace("Diagrams", configured_diagrams.name)
            updated = client.patch("/solution", json={"diagramPath": updated_path})
            assert updated.status_code == 200, updated.text
            assert json.loads(descriptor.read_bytes()) == {**persisted, "diagramPath": updated_path}
            assert client.get("/solution").json()["modelPath"] == settings["modelPath"]
    finally:
        importer.clear_workspace_modules()


def test_init_undoes_only_its_own_files_if_descriptor_cannot_be_written(tmp_path, monkeypatch):
    descriptor = tmp_path / "Created/External.dm8s"
    base = tmp_path / "Base"
    base.mkdir()
    existing = base / "README.md"
    existing.write_bytes(b"keep")
    open_file = Path.open

    def fail_publish(path, mode="r", *args, **kwargs):
        if path == descriptor and mode == "xb":
            assert (base / "Zones.json").exists()
            raise PermissionError("descriptor locked")
        return open_file(path, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", fail_publish)
    with pytest.raises(PermissionError, match="descriptor locked"):
        solution.init_solution(descriptor, {"basePath": "../Base", "modelPath": "../ExternalModel"})
    assert not descriptor.parent.exists()
    assert not (tmp_path / "ExternalModel").exists()
    assert list(base.iterdir()) == [existing]
    assert existing.read_bytes() == b"keep"
