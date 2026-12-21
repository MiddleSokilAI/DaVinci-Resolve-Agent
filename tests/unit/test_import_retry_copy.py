"""Recovery evidence is copied byte-for-byte and never overwrites an archive."""

from pathlib import Path

import pytest

from providers.resolve.import_retry import _copy_evidence, _hash, _io_path


@pytest.mark.parametrize("long_path", [False, True])
def test_evidence_copy_preserves_bytes_and_refuses_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, long_path: bool,
) -> None:
    import shutil

    monkeypatch.setattr(shutil, "copy2", lambda *_: pytest.fail("No CopyFile2 path"))
    root = tmp_path
    if long_path:
        root = tmp_path / ("x" * 100) / ("y" * 100)
        _io_path(root).mkdir(parents=True)
        assert len(str(root / "archived.json")) > 260
    original = _io_path(root / "original.json")
    destination = root / "archived.json"
    content = b'{"phase":"uncertain","original_key":"unchanged"}'
    original.write_bytes(content)
    _copy_evidence(original, destination)
    assert original.read_bytes() == _io_path(destination).read_bytes() == content
    assert _hash(original) == _hash(destination)
    original.write_bytes(b"changed")
    with pytest.raises(FileExistsError):
        _copy_evidence(original, destination)
    assert _io_path(destination).read_bytes() == content
