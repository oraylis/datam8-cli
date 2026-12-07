from pathlib import Path
from types import SimpleNamespace

import pytest

from datam8 import config, generate
from datam8_model.solution import GeneratorTarget


@pytest.mark.parametrize("output_path", ["Output", "../Output"])
def test_clean_output_replaces_previous_output_only_after_success(
    tmp_path, monkeypatch, output_path
):
    root = tmp_path / "Solution"
    templates = root / "Generate"
    templates.mkdir(parents=True)
    target = GeneratorTarget(name="test", sourcePath=Path("Generate"), outputPath=Path(output_path))
    output = (root / target.outputPath).resolve()
    output.mkdir()
    (output / "old.sql").write_text("-- old output", encoding="utf-8")
    (output / "notes.txt").write_text("manual notes", encoding="utf-8")
    (templates / "first.sql").write_text("SELECT 1", encoding="utf-8")

    monkeypatch.setattr(config, "solution_folder_path", root)
    monkeypatch.setattr(generate, "payload_functions", {})
    monkeypatch.setattr(generate.importer, "enable_target_modules", lambda _: None)
    model = SimpleNamespace(get_generator_target=lambda _: target)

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
