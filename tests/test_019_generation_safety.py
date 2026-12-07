from pathlib import Path
from types import SimpleNamespace

import pytest

from datam8 import config, errors, generate
from datam8_model.solution import GeneratorTarget


def _generator_model(target):
    return SimpleNamespace(
        get_generator_target=lambda _: target,
        solution=SimpleNamespace(
            basePath=Path("Base"),
            modelPath=Path("Model"),
            pluginsPath=Path("Plugins"),
            diagramPath=Path("Diagrams"),
            generatorTargets=[
                target,
                GeneratorTarget(
                    name="other", sourcePath=Path("Other/Input"), outputPath=Path("unused")
                ),
            ],
        ),
    )


@pytest.mark.parametrize("output_path", ["Output", "../Output", "absolute"])
def test_clean_output_replaces_previous_output_only_after_success(
    tmp_path, monkeypatch, output_path
):
    root = tmp_path / "Solution"
    templates = root / "Generate"
    templates.mkdir(parents=True)
    if output_path == "absolute":
        output_path = str(tmp_path / "Output")
    target = GeneratorTarget(name="test", sourcePath=Path("Generate"), outputPath=Path(output_path))
    output = (root / target.outputPath).resolve()
    output.mkdir()
    (output / "old.sql").write_text("-- old output", encoding="utf-8")
    (output / "notes.txt").write_text("manual notes", encoding="utf-8")
    (templates / "first.sql").write_text("SELECT 1", encoding="utf-8")

    monkeypatch.setattr(config, "solution_folder_path", root)
    monkeypatch.setattr(generate, "payload_functions", {})
    monkeypatch.setattr(generate.importer, "enable_target_modules", lambda _: None)
    model = _generator_model(target)

    @generate.register_payload("first.sql", order=1)
    def first(_model, _cache):
        return [generate.BasePayload({}, Path("first.sql"))]

    @generate.register_payload("second.sql", order=2)
    def second(_model, _cache):
        return [generate.BasePayload({}, Path("second.sql"))]

    def run():
        return generate.generate_output(model, "test", [], generate_all=False, clean_output=True)

    with pytest.raises(SystemExit) as failure:
        run()
    assert failure.value.code == 1
    assert {file.name: file.read_text(encoding="utf-8") for file in output.iterdir()} == {
        "old.sql": "-- old output",
        "notes.txt": "manual notes",
    }

    (templates / "second.sql").write_text("SELECT 2", encoding="utf-8")
    rename = Path.rename

    def fail_publish(source, destination):
        if source.name == "output" and destination == output:
            raise PermissionError("cannot publish")
        return rename(source, destination)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "rename", fail_publish)
        with pytest.raises(PermissionError, match="cannot publish"):
            run()
    assert sorted(file.name for file in output.iterdir()) == ["notes.txt", "old.sql"]

    assert run() == root / target.outputPath
    assert {file.name: file.read_text(encoding="utf-8") for file in output.iterdir()} == {
        "first.sql": "SELECT 1",
        "second.sql": "SELECT 2",
    }
    assert not list(output.parent.glob(".datam8-output-*"))


@pytest.mark.parametrize(
    "output",
    [
        ".",
        "..",
        "root",
        "Model",
        "Model/Sub/../Nested",
        "Base",
        "Plugins",
        "Diagrams/Nested",
        "Generate",
        "Other",
        ".git/objects",
        "linked",
    ],
)
def test_clean_output_rejects_protected_paths_before_loading_modules(tmp_path, monkeypatch, output):
    root = tmp_path / "Solution"
    original = root / "Model/Nested/entity.json"
    original.parent.mkdir(parents=True)
    original.write_bytes(b"keep")
    if output == "linked":
        try:
            (root / "linked").symlink_to(original.parent, target_is_directory=True)
        except OSError as err:
            pytest.skip(f"Cannot create symlink: {err}")
    path = Path(root.anchor) if output == "root" else Path(output)
    target = GeneratorTarget(name="test", sourcePath=Path("Generate"), outputPath=path)
    monkeypatch.setattr(config, "solution_folder_path", root)
    monkeypatch.setattr(
        generate.importer, "enable_target_modules", lambda _: pytest.fail("loaded target modules")
    )
    with pytest.raises(errors.Datam8ValidationError, match="protected path"):
        generate.generate_output(
            _generator_model(target), "test", [], generate_all=False, clean_output=True
        )
    assert original.read_bytes() == b"keep"


@pytest.mark.parametrize("clean_output", [False, True])
@pytest.mark.parametrize("escape", ["traversal", "absolute", "symlink"])
def test_payload_output_cannot_escape_directory(tmp_path, monkeypatch, clean_output, escape):
    templates = tmp_path / "Generate"
    templates.mkdir()
    (templates / "test.sql").write_text("new content", encoding="utf-8")
    output = tmp_path / "Output"
    output.mkdir()
    outside = tmp_path / "existing.sql"
    outside.write_bytes(b"keep")
    if escape == "symlink":
        try:
            (output / "link").symlink_to(tmp_path, target_is_directory=True)
        except OSError as err:
            pytest.skip(f"Cannot create symlink: {err}")
    target = GeneratorTarget(name="test", sourcePath=Path("Generate"), outputPath=Path("Output"))
    monkeypatch.setattr(config, "solution_folder_path", tmp_path)
    monkeypatch.setattr(generate, "payload_functions", {})
    monkeypatch.setattr(generate.importer, "enable_target_modules", lambda _: None)

    @generate.register_payload("test.sql")
    def payload(_model, _cache):
        paths = {
            "traversal": Path("../existing.sql"),
            "absolute": outside,
            "symlink": Path("link/existing.sql"),
        }
        return [generate.BasePayload({}, paths[escape])]

    with pytest.raises(errors.Datam8ValidationError, match="Payload output is outside"):
        generate.generate_output(
            _generator_model(target), "test", [], generate_all=False, clean_output=clean_output
        )
    assert outside.read_bytes() == b"keep"
