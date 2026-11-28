"""Contract tests for the curated mutation checker."""

import importlib.util
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
MUTATION_SCRIPT = REPO_ROOT / "scripts" / "mutation_check.py"


def _load_module():
    spec = importlib.util.spec_from_file_location("mutation_check_under_test", MUTATION_SCRIPT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


@pytest.fixture(scope="module")
def checker():
    """Load the mutation checker once for the whole module."""
    return _load_module()


def test_every_mutation_anchor_matches_the_current_source(checker):
    """A stale snippet would report INVALID instead of testing the guard."""
    stale = []

    for mutation in checker.MUTATIONS:
        source = (REPO_ROOT / mutation.path).read_text(encoding="utf-8")
        _old, _new, occurrences = checker._match_snippet(source, mutation.old, mutation.new)
        if occurrences != 1:
            stale.append(f"{mutation.name}: {occurrences} matches in {mutation.path}")

    assert not stale, f"Stale mutation anchors: {stale}"


def test_workspace_copy_includes_only_tracked_files(checker, tmp_path):
    """Mutations must never touch the real checkout or copy local secrets."""
    source = tmp_path / "source"
    tracked = {
        "src/main.py": "VALUE = 1\n",
        "config.ini.example": "[Discord]\n",
        "tox.ini": "[tox]\n",
    }
    for relative, text in tracked.items():
        path = source / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    (source / "__pycache__").mkdir()
    (source / "__pycache__" / "main.pyc").write_bytes(b"cache")
    (source / ".venv").mkdir()
    (source / "bot.ini").write_text("DISCORD_TOKEN=local\n", encoding="utf-8")
    (source / ".env").write_text("DISCORD_TOKEN=local\n", encoding="utf-8")
    (source / "bot.log-2026-10-30.gz").write_bytes(b"log")
    (source / "untracked.txt").write_text("local\n", encoding="utf-8")
    git = shutil.which("git")
    assert git is not None
    subprocess.run(  # noqa: S603 - resolved git executable, no shell
        [git, "init", "-q"],
        cwd=source,
        check=True,
        capture_output=True,
    )
    subprocess.run(  # noqa: S603 - resolved git executable, no shell
        [git, "add", *tracked],
        cwd=source,
        check=True,
        capture_output=True,
    )

    destination = tmp_path / "copy"
    checker._copy_workspace(source, destination)

    for relative, text in tracked.items():
        assert (destination / relative).read_text(encoding="utf-8") == text
    for excluded in (
        ".git",
        "__pycache__",
        ".venv",
        "bot.ini",
        ".env",
        "bot.log-2026-10-30.gz",
        "untracked.txt",
    ):
        assert not (destination / excluded).exists(), f"{excluded} entered the scratch copy"


def _sample_workspace(tmp_path, module):
    workspace = tmp_path / "workspace"
    (workspace / "src").mkdir(parents=True)
    (workspace / "src" / "sample.py").write_text("VALUE = 1\n", encoding="utf-8")
    mutation = module.Mutation(
        name="sample-mutation",
        path="src/sample.py",
        test="tests/test_sample.py",
        old="VALUE = 1",
        new="VALUE = 2",
    )
    return workspace, mutation


def _run_one(module, tmp_path, mutant_run):
    workspace, mutation = _sample_workspace(tmp_path, module)
    runs = iter(
        [
            module.TestRun(0, "1 passed", "1 passed in 0.10s"),
            mutant_run,
        ]
    )

    def fake_runner(_root, _test_paths, _timeout):
        return next(runs)

    return module._run_selected(workspace, [mutation], 5.0, fake_runner)


def test_a_failing_baseline_aborts_before_any_mutation(checker, tmp_path):
    """A broken unmutated copy must not make every mutant look killed."""
    workspace, mutation = _sample_workspace(tmp_path, checker)
    calls = []

    def fake_runner(_root, test_paths, _timeout):
        calls.append(list(test_paths))
        return checker.TestRun(1, "1 failed in 0.10s", "1 failed in 0.10s")

    with pytest.raises(checker.BaselineFailure, match="1 failed"):
        checker._run_selected(workspace, [mutation], 5.0, fake_runner)

    assert calls == [["tests/test_sample.py"]]
    assert (workspace / "src" / "sample.py").read_text(encoding="utf-8") == "VALUE = 1\n"


_FAILED_RUN_OUTPUT = """\
F
=================================== FAILURES ===================================
__________________________________ test_fails __________________________________

    def test_fails():
>       assert 1 == 2
E       assert 1 == 2

.probe/test_failing_probe.py:2: AssertionError
=========================== short test summary info ============================
FAILED .probe/test_failing_probe.py::test_fails - assert 1 == 2
!!!!!!!!!!!!!!!!!!!!!!!!!! stopping after 1 failures !!!!!!!!!!!!!!!!!!!!!!!!!!!
"""


def test_short_summary_failed_line_kills_the_mutant(checker, tmp_path):
    """A quiet pytest run suppresses the count but still names each failed test."""
    assert "1 failed" not in _FAILED_RUN_OUTPUT
    results = _run_one(
        checker,
        tmp_path,
        checker.TestRun(1, "FAILED .probe/test_failing_probe.py::test_fails", _FAILED_RUN_OUTPUT),
    )

    assert results[0].status == "KILLED"
    assert checker._failure_exit_code(results) == 0


@pytest.mark.parametrize(
    "case",
    [
        (2, "pytest interrupted", "INCONCLUSIVE", 1, "pytest exit 2"),
        (1, "1 failed, 0 passed in 0.10s", "KILLED", 0, "1 failed"),
        (0, "1 passed in 0.10s", "SURVIVED", 1, "1 passed"),
    ],
    ids=["exit-two", "failed-test", "green"],
)
def test_mutant_outcome_maps_to_status_and_exit_code(checker, tmp_path, case):
    """Only a failed test kills a mutant; every other exit stays inconclusive."""
    returncode, detail, expected_status, expected_exit, needle = case
    results = _run_one(
        checker,
        tmp_path,
        checker.TestRun(returncode, detail, detail),
    )

    assert results[0].status == expected_status
    assert needle in results[0].detail
    assert checker._failure_exit_code(results) == expected_exit
