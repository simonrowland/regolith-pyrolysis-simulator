"""Repo hygiene guards: paths that must never be git-tracked.

``docs-private/`` is gitignored — machine-local review notes and worker
mutation scripts. On 2026-09-21 workers bypassed the ignore rule with
``git add -f`` and 61 private files were pushed (untracked in 28546a466).

Worker-facing convention: mutation scripts and private reviews live in
``docs-private/`` untracked. Never use ``git add -f`` there. This test makes
that mistake fail locally instead of reaching the remote.
"""

import os
import shutil
import subprocess
from pathlib import Path, PurePosixPath

import pytest

REPO = Path(__file__).resolve().parent.parent

# 1.9 KB reviewed parser fixture loaded by test_mineru_table_draft.py.
_ALLOWLISTED_OCR_FIXTURE_PREFIXES = (
    "tests/tools/fixtures/berry-2018-morb-iron-redox/ocr-mineru/p001-p010/",
)


def _tracked_paths(repo: Path = REPO) -> list[str]:
    if shutil.which("git") is None:
        pytest.skip("git binary not available")
    inside = subprocess.run(
        ["git", "-C", str(repo), "rev-parse", "--is-inside-work-tree"],
        capture_output=True,
        text=True,
    )
    if inside.returncode != 0 or inside.stdout.strip() != "true":
        pytest.skip("not a git checkout")

    proc = subprocess.run(
        ["git", "-C", str(repo), "ls-files", "-z"],
        check=True,
        capture_output=True,
    )
    return [os.fsdecode(path) for path in proc.stdout.split(b"\0") if path]


def _offending_paths(paths: list[str]) -> list[str]:
    offending = []
    for path in paths:
        parts = PurePosixPath(path).parts
        name = PurePosixPath(path).name.lower()
        has_page_text_name = name.startswith("page-") and name.endswith(".txt")
        page_number = name[5:-4] if has_page_text_name else ""
        is_page_text = bool(page_number) and all(
            digit in "0123456789" for digit in page_number
        )
        is_ocr_output = (
            any(part.lower() == "ocr-mineru" for part in parts)
            or name == "middle.json"
            or name.endswith("_middle.json")
            or ("content_list" in name and name.endswith(".json"))
            or name.endswith(".layout.txt")
            or is_page_text
        )
        is_allowlisted_ocr_fixture = any(
            path.startswith(prefix) for prefix in _ALLOWLISTED_OCR_FIXTURE_PREFIXES
        )
        if (
            len(parts) > 1 and parts[0] in {"raw", "text", "tables", "ocr", "corpus"}
            or PurePosixPath(path).suffix.lower() == ".pdf"
            or "pdftotext" in path.lower()
            or (is_ocr_output and not is_allowlisted_ocr_fixture)
        ):
            offending.append(path)
    return offending


def _assert_no_public_corpus_paths(paths: list[str]) -> None:
    corpus_paths = sorted(_offending_paths(paths))
    assert not corpus_paths, (
        "These tracked paths belong in the private corpus, not this repo:\n"
        + "\n".join(corpus_paths)
    )


def test_docs_private_is_never_git_tracked():
    tracked = [
        path
        for path in _tracked_paths()
        if path == "docs-private"
        or path.startswith("docs-private/")
        or path == ".agent-scratch"
        or path.startswith(".agent-scratch/")
    ]
    assert not tracked, (
        "docs-private/ is gitignored and must stay untracked; "
        "untrack with `git rm -r --cached docs-private` "
        "(never `git add -f` there):\n"
        + "\n".join(tracked)
        + "\nThe corpus is the place for source artefacts, and the extract YAML "
        "is the place for transcribed values."
    )


def test_public_corpus_artifacts_are_not_tracked():
    _assert_no_public_corpus_paths(_tracked_paths())


def test_corpus_path_predicate_rejects_synthetic_path():
    corpus_paths = [
        "raw/x.pdf",
        "text/x.txt",
        "tables/x.tsv",
        "ocr/x.md",
        "corpus/x.yaml",
        "docs/x.pdf",
        "scans/chunk_middle.json",
        "scans/chunk_content_list_v2.json",
        "scans/source.layout.txt",
        "scans/page-001.txt",
        "scans/ocr-mineru/image.png",
        "scans/pdftotext/source.txt",
    ]
    assert set(_offending_paths(corpus_paths)) == set(corpus_paths)
    assert _offending_paths(
        [
            "tests/tools/fixtures/berry-2018-morb-iron-redox/ocr-mineru/"
            "p001-p010/content_list.json"
        ]
    ) == []


def test_nul_delimited_git_paths_preserve_quoted_corpus_names(tmp_path):
    subprocess.run(["git", "init", "--quiet", str(tmp_path)], check=True)
    corpus_paths = [
        "tables/échantillon/t1.csv",
        "tables/x/tab\tname.csv",
        "docs/references/échantillon.pdf",
    ]
    for relative_path in corpus_paths:
        path = tmp_path / relative_path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("", encoding="utf-8")
    subprocess.run(["git", "-C", str(tmp_path), "add", "--all"], check=True)

    tracked = _tracked_paths(tmp_path)
    assert all(path in tracked for path in corpus_paths)
    assert set(_offending_paths(tracked)) == set(corpus_paths)
