"""Application discovery must be bounded.

The previous implementation called ``rglob("*.exe")`` across ``%LOCALAPPDATA%`` and
registry ``InstallLocation`` trees on the request thread. These tests pin the bound and
the caching behaviour.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from jarvis.tools import discovery


@pytest.fixture(autouse=True)
def clear_cache():
    discovery.clear_cache()
    yield
    discovery.clear_cache()


def make_tree(root: Path, depth: int, width: int = 3) -> int:
    """Create a nested tree of dummy executables. Returns how many were created."""

    created = 0
    current = [root]
    for level in range(depth):
        next_level = []
        for parent in current:
            for index in range(width):
                child = parent / f"lvl{level}-dir{index}"
                child.mkdir(parents=True, exist_ok=True)
                (child / f"app{level}{index}.exe").write_text("x")
                created += 1
                next_level.append(child)
        current = next_level
    return created


def test_iter_files_respects_the_depth_limit(tmp_path):
    make_tree(tmp_path, depth=3)
    deadline = discovery._Deadline(5)
    found = list(
        discovery._iter_files(
            tmp_path, deadline=deadline, max_depth=1, max_entries=1000, suffixes=(".exe",)
        )
    )
    assert found, "expected to find executables at the first level"
    assert all(candidate.depth <= 1 for candidate in found)
    # make_tree puts every executable one directory below the scanned root
    assert {candidate.depth for candidate in found} == {1}


def test_iter_files_respects_the_entry_budget(tmp_path):
    make_tree(tmp_path, depth=3, width=4)
    deadline = discovery._Deadline(5)
    found = list(
        discovery._iter_files(
            tmp_path, deadline=deadline, max_depth=5, max_entries=5, suffixes=(".exe",)
        )
    )
    assert len(found) <= 6  # the budget is checked per directory entry


def test_iter_files_stops_when_the_deadline_expires(tmp_path):
    """A scan must be abandonable: the request thread cannot wait for a huge tree."""

    class Expired:
        expired = True
        remaining = 0.0

    make_tree(tmp_path, depth=3)
    found = list(
        discovery._iter_files(
            tmp_path, deadline=Expired(), max_depth=5, max_entries=10_000, suffixes=(".exe",)
        )
    )
    assert found == []


def test_installers_and_updaters_are_never_candidates(tmp_path):
    (tmp_path / "unins000.exe").write_text("x")
    (tmp_path / "updater.exe").write_text("x")
    (tmp_path / "real_app.exe").write_text("x")

    deadline = discovery._Deadline(5)
    names = [
        Path(candidate.path).name
        for candidate in discovery._iter_files(
            tmp_path, deadline=deadline, max_depth=2, max_entries=100, suffixes=(".exe",)
        )
    ]
    assert names == ["real_app.exe"]


def test_candidate_scoring_prefers_an_exact_stem_match():
    candidates = [
        discovery.Candidate(r"C:\x\my_app_extras.exe", is_link=False, depth=0),
        discovery.Candidate(r"C:\x\my_app.exe", is_link=False, depth=2),
    ]
    assert discovery._best(candidates, "my app").endswith("my_app.exe")


def test_known_applications_resolve_without_scanning_the_disk(monkeypatch):
    def explode(*args, **kwargs):
        raise AssertionError("a full disk scan must not happen for a known path")

    monkeypatch.setattr(discovery, "_from_program_files", explode)
    monkeypatch.setattr(discovery, "_from_start_menu", explode)
    monkeypatch.setattr(discovery, "_from_uninstall_registry", explode)

    system_notepad = Path(r"C:\Windows\System32\notepad.exe")
    result = discovery.resolve_application("notepad")
    if system_notepad.is_file():
        assert result == str(system_notepad)
    else:  # pragma: no cover - non-standard Windows installation
        assert result is None or result.endswith("notepad.exe")


def test_results_are_cached_including_negative_results(monkeypatch):
    calls = {"count": 0}

    def counted(app):
        calls["count"] += 1
        return None

    monkeypatch.setattr(discovery, "discover_application", counted)
    monkeypatch.setattr(discovery, "_known_paths", lambda app: None)

    assert discovery.resolve_application("totally-unknown-app") is None
    assert discovery.resolve_application("totally-unknown-app") is None
    assert calls["count"] == 1


def test_explicit_paths_are_returned_as_is(tmp_path):
    target = tmp_path / "my app.exe"
    target.write_text("x")
    assert discovery.resolve_application(str(target)) == str(target)


def test_preferred_exe_names_are_known_for_builtin_apps():
    assert "chrome.exe" in discovery.preferred_exe_names("chrome")
    assert "notepad.exe" in discovery.preferred_exe_names("notepad")
    assert discovery.preferred_exe_names("unknown-app-xyz") == frozenset()
