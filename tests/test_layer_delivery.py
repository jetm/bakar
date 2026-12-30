"""Tests for bakar.steps.layer_delivery against real temporary git repositories."""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING, Any

import pytest

from bakar.bsp_detect import LayerRepo
from bakar.release_workspace import ReleaseRoutingError
from bakar.steps import layer_delivery
from bakar.steps.layer_delivery import (
    DeliveryError,
    SnapshotPreview,
    delivered_name,
    files_not_as_committed,
    held_back_kas_files,
    is_kas_config,
    layer_delivery_name,
    push_argv,
    snapshot_commit,
    snapshot_preview,
    snapshot_untracked_paths,
    undelivered_repos,
)
from bakar.worktree import LinkedWorktree

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path


def _git(path: Path, *args: str) -> str:
    return subprocess.run(
        ["git", "-C", str(path), *args],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()


def _identity(path: Path) -> None:
    _git(path, "config", "user.email", "t@example.com")
    _git(path, "config", "user.name", "t")
    _git(path, "config", "commit.gpgsign", "false")


def _make_repo(path: Path, commits: int = 2) -> str:
    path.mkdir(parents=True)
    _git(path, "init", "-q", "-b", "main")
    _identity(path)
    (path / ".gitignore").write_text("ignored.txt\n")
    _git(path, "add", ".gitignore")
    for i in range(commits):
        (path / "f.txt").write_text(f"{i}\n")
        _git(path, "add", "f.txt")
        _git(path, "commit", "-q", "-m", f"c{i}")
    return _git(path, "rev-parse", "HEAD")


def _dirty(repo: Path) -> None:
    (repo / "f.txt").write_text("edited\n")
    (repo / "new.txt").write_text("untracked\n")
    (repo / "ignored.txt").write_text("ignored\n")


def test_clean_returns_head(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    head = _make_repo(repo)
    assert snapshot_commit(repo, cap_mb=1) == (head, False)


def test_dirty_snapshot_holds_changes_and_leaves_repo_untouched(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    head = _make_repo(repo)
    _dirty(repo)
    index_before = (repo / ".git" / "index").read_bytes()
    status_before = _git(repo, "status", "--porcelain", "--untracked-files=all")

    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert sha != head
    assert _git(repo, "rev-parse", f"{sha}^") == head
    assert _git(repo, "show", f"{sha}:f.txt") == "edited"
    assert _git(repo, "show", f"{sha}:new.txt") == "untracked"
    assert "ignored.txt" not in _git(repo, "ls-tree", "--name-only", sha).split()
    assert _git(repo, "log", "-1", "--format=%s", sha) == f"bakar dispatch snapshot of main@{head[:12]}"
    assert _git(repo, "rev-parse", "main") == head
    assert (repo / ".git" / "index").read_bytes() == index_before
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status_before
    assert _git(repo, "stash", "list") == ""


def test_same_dirty_tree_gives_same_snapshot(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _dirty(repo)
    first, _ = snapshot_commit(repo, cap_mb=1)
    second, _ = snapshot_commit(repo, cap_mb=1)
    assert first == second


def test_untracked_over_cap_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    with pytest.raises(DeliveryError, match=r"2\.0 MiB.*1 MiB"):
        snapshot_commit(repo, cap_mb=1)


def _commit_count(repo: Path) -> int:
    out = _git(repo, "cat-file", "--batch-all-objects", "--batch-check=%(objecttype)")
    return out.split().count("commit")


@pytest.mark.parametrize(
    "path",
    [
        "server.pem",
        "tls.key",
        "client.p12",
        "client.pfx",
        "vault.kdbx",
        "notes.gpg",
        "id_rsa",
        "id_ed25519",
        "keys/id_ecdsa_sk",
        "id_dsa",
        "keys/id_dsa_old",
        ".env",
        "sub/.env.local",
        "SERVER.PEM",
        ".netrc",
        ".git-credentials",
        ".pgpass",
        "aws/credentials",
        "release.jks",
        "upload.keystore",
        "secrets.age",
        "putty.ppk",
        "AuthKey_ABC123.p8",
        "ID_RSA.PUB.BAK",
    ],
)
def test_untracked_key_material_is_refused_before_any_commit(tmp_path: Path, path: str) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    # A user's global excludes file (often listing .env) would hide the file
    # from the snapshot altogether and so from the refusal under test.
    _git(repo, "config", "core.excludesFile", os.devnull)
    (repo / "f.txt").write_text("edited\n")
    (repo / "ok.txt").write_text("fine\n")
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("secret\n")
    commits_before = _commit_count(repo)
    with pytest.raises(DeliveryError, match="key material") as exc:
        snapshot_commit(repo, cap_mb=1)
    assert path in str(exc.value)
    assert "ok.txt" not in str(exc.value)
    assert "move" in str(exc.value)
    assert "ignore" in str(exc.value)
    assert _commit_count(repo) == commits_before


@pytest.mark.parametrize(
    "path",
    [
        "notes.txt",
        "keyboard.c",
        "env.sh",
        "pem.md",
        "id.txt",
        "my.env.example.txt",
        "id_rsa.pub",
        "keys/id_ed25519.pub",
        "id_ecdsa_sk.pub",
        "ID_DSA.PUB",
        ".env.example",
        "sub/.env.sample",
        ".ENV.TEMPLATE",
        "credentials.md",
        "aws_credentials_setup.txt",
    ],
)
def test_ordinary_untracked_files_are_snapshotted(tmp_path: Path, path: str) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    # A user's global excludes file could hide .env.example and pass this test
    # without the exemption being exercised.
    _git(repo, "config", "core.excludesFile", os.devnull)
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("plain\n")
    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)
    assert is_snapshot
    assert _git(repo, "show", f"{sha}:{path}") == "plain"


def _commit_file(repo: Path, name: str, content: bytes) -> Path:
    path = repo / name
    path.write_bytes(content)
    _git(repo, "add", name)
    _git(repo, "commit", "-q", "-m", name)
    return path


@pytest.mark.parametrize("flag", [None, "--skip-worktree", "--assume-unchanged"])
@pytest.mark.parametrize("deliver", [snapshot_preview, snapshot_commit])
def test_edited_tracked_key_is_refused(tmp_path: Path, flag: str | None, deliver: Callable[..., object]) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    key = _commit_file(repo, "ca.pem", b"public ca\n")
    if flag is not None:
        _git(repo, "update-index", flag, "ca.pem")
    key.write_text("private key\n")
    (repo / "f.txt").write_text("edited\n")
    index_before = _index_bytes(repo)
    objects_before = _object_counts(repo)

    with pytest.raises(DeliveryError, match=r"look like key material: ca\.pem;.*ever committed.*history.*rotated"):
        deliver(repo, cap_mb=1)

    assert _index_bytes(repo) == index_before
    assert _object_counts(repo) == objects_before


def test_edited_tracked_key_staged_then_restored_on_disk_is_not_subject(tmp_path: Path) -> None:
    """The snapshot reads the disk, so a staged edit the disk no longer has is not delivered."""
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    key = _commit_file(repo, "ca.pem", b"public ca\n")
    key.write_text("private key\n")
    _git(repo, "add", "ca.pem")
    key.write_text("public ca\n")

    sha, _ = snapshot_commit(repo, cap_mb=1)

    assert _git(repo, "show", f"{sha}:ca.pem") == "public ca"


@pytest.mark.parametrize("refresh", ["true", "false"])
def test_unchanged_tracked_key_is_not_subject(tmp_path: Path, refresh: str) -> None:
    """A rewritten but identical file is unchanged, whatever ``diff.autoRefreshIndex`` says."""
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "config", "diff.autoRefreshIndex", refresh)
    key = _commit_file(repo, "ca.pem", b"public ca\n")
    key.write_text("public ca\n")
    os.utime(key, (1, 1))
    (repo / "f.txt").write_text("edited\n")

    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert _git(repo, "show", f"{sha}:ca.pem") == "public ca"


def test_deleted_tracked_key_is_not_subject(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _commit_file(repo, "ca.pem", b"public ca\n").unlink()

    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert "ca.pem" not in _tree_files(repo, sha)


def test_cap_ignores_unchanged_file_removed_from_the_index(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    big = _commit_file(repo, "big.bin", b"\0" * (2 * 1024 * 1024))
    _git(repo, "rm", "-q", "--cached", "big.bin")

    assert snapshot_preview(repo, cap_mb=1).dirty

    big.write_bytes(b"\1" * (2 * 1024 * 1024))
    with pytest.raises(DeliveryError, match="cap"):
        snapshot_preview(repo, cap_mb=1)


def test_cap_ignores_an_edited_tracked_file(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _commit_file(repo, "big.bin", b"\0").write_bytes(b"\1" * (2 * 1024 * 1024))

    assert snapshot_preview(repo, cap_mb=1).dirty


def test_unchanged_key_removed_from_the_index_is_refused(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _commit_file(repo, "ca.pem", b"public ca\n")
    _git(repo, "rm", "-q", "--cached", "ca.pem")

    with pytest.raises(DeliveryError, match=r"key material: ca\.pem"):
        snapshot_preview(repo, cap_mb=1)


def test_ignored_key_material_is_not_subject(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / ".git" / "info" / "exclude").write_text("*.pem\n")
    (repo / "local.pem").write_text("secret\n")
    (repo / "f.txt").write_text("edited\n")
    sha, _ = snapshot_commit(repo, cap_mb=1)
    assert "local.pem" not in _git(repo, "ls-tree", "--name-only", sha).split()


def test_snapshot_untracked_paths_lists_sorted_non_ignored(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    assert snapshot_untracked_paths(repo) == []
    _dirty(repo)
    (repo / "sub").mkdir()
    (repo / "sub" / "a b.txt").write_text("x\n")
    (repo / "a.txt").write_text("x\n")
    status_before = _git(repo, "status", "--porcelain", "--untracked-files=all")
    assert snapshot_untracked_paths(repo) == ["a.txt", "new.txt", "sub/a b.txt"]
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status_before


def test_delivered_name_prefers_worktree_dir(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    wt = tmp_path / "wt" / "my feature"
    assert delivered_name(repo, LinkedWorktree(checkout=wt, main_checkout=repo)) == "my-feature"


def test_delivered_name_falls_back_to_branch(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "checkout", "-q", "-b", "user/fix")
    assert delivered_name(repo, None) == "user-fix"


def test_delivered_name_refuses_detached_head(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "checkout", "-q", "--detach")
    with pytest.raises(DeliveryError, match="detached HEAD"):
        delivered_name(repo, None)


def test_delivered_name_unusable_raises(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    with pytest.raises(ReleaseRoutingError):
        delivered_name(repo, LinkedWorktree(checkout=tmp_path / "...", main_checkout=repo))


def test_push_argv_shape_without_force(tmp_path: Path) -> None:
    commit = "a" * 40
    argv = push_argv(tmp_path, "pc2", "/ws/meta-avocado", commit, "wt1")
    assert argv == [
        "git",
        "-C",
        str(tmp_path),
        "push",
        "--receive-pack=git -c receive.autogc=false receive-pack",
        "ssh://pc2/ws/meta-avocado",
        f"{commit}:refs/bakar/wt1/{commit[:12]}",
    ]
    assert "--force" not in argv
    assert "-f" not in argv
    assert not any(a.startswith("+") for a in argv)
    assert not any(a.startswith("--force") for a in argv)


@pytest.mark.parametrize("name", ["", "a b", "../x", "x;rm", "+x"])
def test_push_argv_refuses_invalid_name(tmp_path: Path, name: str) -> None:
    with pytest.raises(DeliveryError):
        push_argv(tmp_path, "pc2", "/ws/meta-avocado", "a" * 40, name)


@pytest.mark.parametrize("commit", ["+" + "a" * 40, "HEAD", "a" * 12])
def test_push_argv_refuses_non_commit(tmp_path: Path, commit: str) -> None:
    with pytest.raises(DeliveryError):
        push_argv(tmp_path, "pc2", "/ws/meta-avocado", commit, "wt1")


def test_shallow_snapshot_pushes_into_shallow_clone_and_checks_out(tmp_path: Path) -> None:
    origin = tmp_path / "origin"
    _make_repo(origin, commits=4)
    local = tmp_path / "local"
    remote = tmp_path / "remote"
    for clone in (local, remote):
        subprocess.run(
            ["git", "clone", "-q", "--depth", "1", f"file://{origin}", str(clone)],
            check=True,
            capture_output=True,
        )
        _identity(clone)
    assert _git(local, "rev-parse", "--is-shallow-repository") == "true"
    assert _git(remote, "rev-parse", "--is-shallow-repository") == "true"
    _dirty(local)
    sha, is_snapshot = snapshot_commit(local, cap_mb=1)
    assert is_snapshot

    argv = push_argv(local, "host", str(remote), sha, "wt1")
    url_index = argv.index(f"ssh://host{remote}")
    argv[url_index] = str(remote)
    subprocess.run(argv, check=True, capture_output=True)

    ref = f"refs/bakar/wt1/{sha[:12]}"
    assert _git(remote, "rev-parse", ref) == sha
    wt = tmp_path / "remote-wt"
    _git(remote, "worktree", "add", "--detach", str(wt), sha)
    assert _git(wt, "rev-parse", "HEAD") == sha
    assert (wt / "new.txt").read_text() == "untracked\n"


def _object_counts(repo: Path) -> str:
    return _git(repo, "count-objects", "-v")


def test_snapshot_preview_writes_no_objects(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    head = _make_repo(repo)
    _dirty(repo)
    (repo / "staged.txt").write_text("staged\n")
    _git(repo, "add", "staged.txt")
    before = _object_counts(repo)
    preview = snapshot_preview(repo, cap_mb=1)
    assert _object_counts(repo) == before
    assert preview == SnapshotPreview(head=head, dirty=True, untracked=["new.txt"])


def test_snapshot_preview_refuses_key_material(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "config", "core.excludesFile", os.devnull)
    (repo / "id_rsa").write_text("secret\n")
    with pytest.raises(DeliveryError, match="key material"):
        snapshot_preview(repo, cap_mb=1)


def test_snapshot_preview_refuses_over_cap(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    with pytest.raises(DeliveryError, match=r"2\.0 MiB.*1 MiB"):
        snapshot_preview(repo, cap_mb=1)


def test_snapshot_commit_unchanged_for_clean_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    head = _make_repo(repo)
    assert snapshot_preview(repo, cap_mb=1) == SnapshotPreview(head=head, dirty=False, untracked=[])
    assert snapshot_commit(repo, cap_mb=1) == (head, False)


def _layer(repo: Path, **overrides: Any) -> LayerRepo:
    fields: dict[str, Any] = {
        "checkout": repo,
        "name": repo.name,
        "dependency": {},
        "is_linked_worktree": False,
        "checkout_name": repo.name,
        "branch": "main",
    }
    fields.update(overrides)
    return LayerRepo(**fields)


def test_layer_delivery_name_main_checkout_uses_branch(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    _make_repo(repo)
    assert layer_delivery_name(_layer(repo, branch="user/fix")) == "user-fix"


def test_layer_delivery_name_linked_worktree_uses_checkout_name(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    _make_repo(repo)
    layer = _layer(repo, is_linked_worktree=True, checkout_name="my feature", branch="whatever")
    assert layer_delivery_name(layer) == "my-feature"


def test_layer_delivery_name_refuses_detached_main_checkout(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    _make_repo(repo)
    with pytest.raises(DeliveryError, match="detached HEAD"):
        layer_delivery_name(_layer(repo, branch=None))


def test_layer_snapshot_works_on_non_meta_avocado_repo(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    head = _make_repo(repo)
    _dirty(repo)
    index_before = _git(repo, "diff", "--cached", "--name-only")
    branch_before = _git(repo, "rev-parse", "--abbrev-ref", "HEAD")
    commit, snapshot = snapshot_commit(repo, cap_mb=1)
    assert snapshot is True
    assert commit != head
    assert _git(repo, "rev-parse", f"{commit}^") == head
    assert _git(repo, "show", f"{commit}:new.txt") == "untracked"
    assert _git(repo, "diff", "--cached", "--name-only") == index_before
    assert _git(repo, "rev-parse", "--abbrev-ref", "HEAD") == branch_before
    assert _git(repo, "stash", "list") == ""


def test_layer_snapshot_refuses_key_file_in_non_meta_avocado_repo(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    _make_repo(repo)
    (repo / "server.pem").write_text("secret\n")
    with pytest.raises(DeliveryError, match="key material"):
        snapshot_commit(repo, cap_mb=1)


def test_push_argv_targets_bare_repo_without_force(tmp_path: Path) -> None:
    repo = tmp_path / "meta-other"
    _make_repo(repo)
    commit = "b" * 40
    layer = _layer(repo, branch="feat")
    argv = push_argv(layer.checkout, "pc2", "/ws/layers/meta-other.git", commit, layer_delivery_name(layer))
    assert argv[:3] == ["git", "-C", str(repo)]
    assert "ssh://pc2/ws/layers/meta-other.git" in argv
    assert argv[-1] == f"{commit}:refs/bakar/feat/{commit[:12]}"
    assert not any(a in ("-f", "--force") or a.startswith(("--force", "+")) for a in argv)


_KAS = "header:\n  version: 14\nmachine: qemux86-64\n"


def _index_bytes(repo: Path) -> bytes:
    return (repo / ".git" / "index").read_bytes()


def _tree_files(repo: Path, commit: str) -> set[str]:
    return set(_git(repo, "ls-tree", "-r", "--name-only", commit).splitlines())


def test_is_kas_config_requires_header_version(tmp_path: Path) -> None:
    good = tmp_path / "good.yml"
    good.write_text(_KAS)
    data = tmp_path / "data.yml"
    data.write_text("items:\n  - a\n")
    no_version = tmp_path / "nv.yml"
    no_version.write_text("header:\n  other: 1\n")
    header_scalar = tmp_path / "hs.yml"
    header_scalar.write_text("header: 3\n")
    broken = tmp_path / "broken.yml"
    broken.write_text("header: [unclosed\n")
    big = tmp_path / "big.yml"
    big.write_text(_KAS + "# " + "x" * (1024 * 1024))
    assert is_kas_config(good)
    assert not is_kas_config(data)
    assert not is_kas_config(no_version)
    assert not is_kas_config(header_scalar)
    assert not is_kas_config(broken)
    assert not is_kas_config(big)
    bom = tmp_path / "bom.yml"
    bom.write_bytes(b"\xef\xbb\xbf" + _KAS.encode())
    assert is_kas_config(bom)
    assert not is_kas_config(tmp_path / "missing.yml")


def test_is_kas_config_survives_odd_files(tmp_path: Path) -> None:
    bad_date = tmp_path / "date.yml"
    bad_date.write_text("when: 2024-13-45\n")
    wrong_suffix = tmp_path / "good.txt"
    wrong_suffix.write_text(_KAS)
    fifo = tmp_path / "pipe.yml"
    os.mkfifo(fifo)
    assert not is_kas_config(bad_date)
    assert not is_kas_config(wrong_suffix)
    assert not is_kas_config(fifo)


def _fail_parse(*_a: object, **_k: object) -> None:
    raise AssertionError("yaml.safe_load must not be called")


def test_is_kas_config_skips_the_parse_without_a_header_line(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bakar.steps.layer_delivery.yaml.safe_load", _fail_parse)
    big = tmp_path / "big.yml"
    big.write_text("items:\n" + "  - value\n" * (900 * 1024 // 10))
    commented = tmp_path / "commented.yml"
    commented.write_text("# header:\n#   version: 14\nitems: 1\n")
    indented = tmp_path / "indented.yml"
    indented.write_text("outer:\n  header:\n    version: 14\n")
    assert not is_kas_config(big)
    assert not is_kas_config(commented)
    assert not is_kas_config(indented)


def test_is_kas_config_accepts_block_style_with_leading_comments(tmp_path: Path) -> None:
    kas = tmp_path / "kas.yml"
    kas.write_text("# a comment\n# another\n\nheader:\n  version: 14\nmachine: qemux86-64\n")
    no_version = tmp_path / "nv.yml"
    no_version.write_text("# c\nheader:\n  other: 1\n")
    assert is_kas_config(kas)
    assert not is_kas_config(no_version)


def test_is_kas_config_rejects_latin1_and_fifo(tmp_path: Path) -> None:
    latin = tmp_path / "latin.yml"
    latin.write_bytes(b"header:\n  version: 14\nname: caf\xe9\n")
    fifo = tmp_path / "x.yml"
    os.mkfifo(fifo)
    assert not is_kas_config(latin)
    assert not is_kas_config(fifo)


def test_a_non_utf8_file_name_does_not_break_the_snapshot(tmp_path: Path) -> None:
    # `git status -z` prints a path unquoted, so a Latin-1 name reaches the listing as raw bytes.
    repo = tmp_path / "repo"
    _make_repo(repo)
    name = os.fsdecode(b"caf\xe9.txt")
    (repo / name).write_text("x\n")

    preview = snapshot_preview(repo, cap_mb=10)
    sha, is_snap = snapshot_commit(repo, cap_mb=10)

    assert preview.dirty
    assert name in preview.untracked
    assert is_snap
    assert sha != _git(repo, "rev-parse", "HEAD")
    assert not snapshot_preview(repo, cap_mb=10, held_back=[name]).dirty


def test_held_back_kas_files_lists_unincluded_kas_only(tmp_path: Path) -> None:
    (tmp_path / "a.yml").write_text(_KAS)
    (tmp_path / "b.yml").write_text(_KAS)
    (tmp_path / "data.yml").write_text("x: 1\n")
    (tmp_path / "r.bb").write_text("recipe\n")
    untracked = ["a.yml", "b.yml", "data.yml", "r.bb"]
    held = held_back_kas_files(tmp_path, untracked, {(tmp_path / "a.yml").resolve()})
    assert held == ["b.yml"]


def test_held_back_kas_files_resolves_symlinked_checkout(tmp_path: Path) -> None:
    real = tmp_path / "real"
    real.mkdir()
    (real / "a.yml").write_text(_KAS)
    (real / "b.yml").write_text(_KAS)
    link = tmp_path / "link"
    link.symlink_to(real)
    held = held_back_kas_files(link, ["a.yml", "b.yml"], {(real / "a.yml").resolve()})
    assert held == ["b.yml"]


def _kas_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    _make_repo(repo)
    (repo / "stray.yml").write_text(_KAS)
    (repo / "data.yml").write_text("x: 1\n")
    (repo / "recipe.bb").write_text("r\n")
    return repo


def test_snapshot_holds_back_kas_and_carries_the_rest(tmp_path: Path) -> None:
    repo = _kas_repo(tmp_path)
    sha, is_snap = snapshot_commit(repo, cap_mb=10, held_back=["stray.yml"])
    assert is_snap
    files = _tree_files(repo, sha)
    assert "stray.yml" not in files
    assert {"recipe.bb", "data.yml"} <= files


def test_snapshot_carries_tracked_changes_with_held_back(tmp_path: Path) -> None:
    repo = _kas_repo(tmp_path)
    (repo / "f.txt").write_text("edited\n")
    sha, is_snap = snapshot_commit(repo, cap_mb=10, held_back=["stray.yml"])
    assert is_snap
    assert _git(repo, "show", f"{sha}:f.txt") == "edited"


def test_held_back_only_checkout_delivers_head(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    head = _make_repo(repo)
    (repo / "stray.yml").write_text(_KAS)
    assert snapshot_commit(repo, cap_mb=10, held_back=["stray.yml"]) == (head, False)
    preview = snapshot_preview(repo, cap_mb=10, held_back=["stray.yml"])
    assert not preview.dirty
    assert preview.untracked == []


def test_snapshot_with_held_back_leaves_status_and_index_unchanged(tmp_path: Path) -> None:
    repo = _kas_repo(tmp_path)
    status = _git(repo, "status", "--porcelain", "--untracked-files=all")
    index = _index_bytes(repo)
    snapshot_commit(repo, cap_mb=10, held_back=["stray.yml"])
    assert _git(repo, "status", "--porcelain", "--untracked-files=all") == status
    assert _index_bytes(repo) == index
    assert (repo / "stray.yml").exists()


def test_key_material_check_ignores_held_back_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_repo(repo)
    (repo / "server.pem").write_text("k\n")
    (repo / "recipe.bb").write_text("r\n")
    snapshot_commit(repo, cap_mb=10, held_back=["server.pem"])
    with pytest.raises(DeliveryError, match=r"server\.pem"):
        snapshot_commit(repo, cap_mb=10, held_back=[])


def test_cap_check_counts_only_carried_files(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_repo(repo)
    (repo / "big.yml").write_bytes(b"x" * (2 * 1024 * 1024))
    (repo / "small.txt").write_text("s\n")
    sha, is_snap = snapshot_commit(repo, cap_mb=1, held_back=["big.yml"])
    assert is_snap
    assert "big.yml" not in _tree_files(repo, sha)
    with pytest.raises(DeliveryError, match="cap"):
        snapshot_commit(repo, cap_mb=1)


def _stage_key(repo: Path, how: str) -> str:
    """Leave a key file in the user's index in one of the ways that hides it from ``ls-files --others``."""
    if how == "staged":
        (repo / "id_rsa").write_text("secret\n")
        _git(repo, "add", "id_rsa")
        return "id_rsa"
    if how == "intent-to-add":
        (repo / "server.pem").write_text("secret\n")
        _git(repo, "add", "-N", "server.pem")
        return "server.pem"
    _git(repo, "mv", "f.txt", "server.key")
    return "server.key"


@pytest.mark.parametrize("how", ["staged", "intent-to-add", "renamed"])
@pytest.mark.parametrize("deliver", [snapshot_preview, snapshot_commit])
def test_staged_key_material_is_refused(tmp_path: Path, how: str, deliver: Callable[..., object]) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "config", "core.excludesFile", os.devnull)
    name = _stage_key(repo, how)
    index_before = _index_bytes(repo)
    commits_before = _commit_count(repo)

    with pytest.raises(DeliveryError, match="key material") as exc:
        deliver(repo, cap_mb=1)

    assert f"uncommitted files in {repo} look like key material: {name};" in str(exc.value)
    assert _commit_count(repo) == commits_before
    assert _index_bytes(repo) == index_before


def test_ignored_staged_key_material_is_not_delivered(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / ".git" / "info" / "exclude").write_text("*.pem\n")
    (repo / "local.pem").write_text("secret\n")
    _git(repo, "add", "-f", "local.pem")

    assert snapshot_preview(repo, cap_mb=1).dirty
    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert "local.pem" not in _tree_files(repo, sha)


@pytest.mark.parametrize("deliver", [snapshot_preview, snapshot_commit])
def test_staged_file_over_cap_is_refused(tmp_path: Path, deliver: Callable[..., object]) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    _git(repo, "add", "big.bin")

    with pytest.raises(DeliveryError, match=r"uncommitted new files in .* total 2\.0 MiB, above the 1 MiB"):
        deliver(repo, cap_mb=1)


def test_paths_absent_from_head_match_what_the_snapshot_adds(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "config", "core.excludesFile", os.devnull)
    (repo / ".git" / "info" / "exclude").write_text("*.log\n")
    (repo / "staged.txt").write_text("s\n")
    (repo / "intent.txt").write_text("i\n")
    (repo / "untracked.txt").write_text("u\n")
    (repo / "forced.log").write_text("ignored\n")
    _git(repo, "add", "staged.txt")
    _git(repo, "add", "-N", "intent.txt")
    _git(repo, "add", "-f", "forced.log")
    _git(repo, "mv", "f.txt", "renamed.txt")

    absent = layer_delivery._paths_absent_from_head(repo)
    sha, _ = snapshot_commit(repo, cap_mb=1)

    added = _git(repo, "diff-tree", "-r", "--name-only", "--diff-filter=A", "HEAD", sha).splitlines()
    assert absent == sorted(added)
    assert absent == ["intent.txt", "renamed.txt", "staged.txt", "untracked.txt"]


def test_staged_kas_file_the_stack_does_not_name_still_rides(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _make_repo(repo)
    (repo / "staged.yml").write_text(_KAS)
    (repo / "stray.yml").write_text(_KAS)
    _git(repo, "add", "staged.yml")

    held = held_back_kas_files(repo, snapshot_untracked_paths(repo), set())
    sha, _ = snapshot_commit(repo, cap_mb=1, held_back=held)

    assert held == ["stray.yml"]
    assert "staged.yml" in _tree_files(repo, sha)
    assert "stray.yml" not in _tree_files(repo, sha)


def test_staged_key_material_removed_from_the_index_is_still_refused(tmp_path: Path) -> None:
    """``git rm --cached`` leaves the file in HEAD, and the snapshot takes its new content."""
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / ".env").write_text("PLACEHOLDER=1\n")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-qm", "placeholder")
    _git(repo, "rm", "-q", "--cached", ".env")
    (repo / ".env").write_text("TOKEN=s3cret\n")

    with pytest.raises(DeliveryError, match=r"\.env"):
        snapshot_preview(repo, cap_mb=10)


def test_staged_key_material_removed_from_the_index_and_ignored_is_refused(tmp_path: Path) -> None:
    """Ignoring the file after ``git rm --cached`` does not keep it out of the snapshot."""
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    (repo / ".env").write_text("PLACEHOLDER=1\n")
    _git(repo, "add", ".env")
    _git(repo, "commit", "-qm", "placeholder")
    _git(repo, "rm", "-q", "--cached", ".env")
    (repo / ".git" / "info" / "exclude").write_text(".env\n")
    (repo / ".env").write_text("TOKEN=s3cret\n")

    with pytest.raises(DeliveryError, match=r"\.env") as exc:
        snapshot_preview(repo, cap_mb=10)

    assert "for a file HEAD holds, ignoring does not help: restore it, commit its removal or move it out; " in str(
        exc.value
    )


@pytest.mark.parametrize("ignored", [False, True])
def test_removed_from_index_listed_once_in_the_preview(tmp_path: Path, ignored: bool) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "rm", "-q", "--cached", "f.txt")
    if ignored:
        (repo / ".git" / "info" / "exclude").write_text("f.txt\n")

    assert snapshot_preview(repo, cap_mb=1).untracked == ["f.txt"]
    assert snapshot_preview(repo, cap_mb=1, held_back=["f.txt"]).untracked == []


def test_removed_from_index_listed_beside_the_untracked_paths(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _git(repo, "rm", "-q", "--cached", "f.txt")
    (repo / ".git" / "info" / "exclude").write_text("f.txt\n")
    (repo / "new.txt").write_text("n\n")

    untracked = snapshot_untracked_paths(repo)

    assert untracked == ["new.txt"]
    assert layer_delivery.snapshot_plan_paths(repo, untracked) == ["f.txt", "new.txt"]
    assert layer_delivery.snapshot_plan_paths(repo, untracked, ["new.txt"]) == ["f.txt"]


def _add_submodule(repo: Path, source: Path, name: str) -> None:
    _git(repo, "-c", "protocol.file.allow=always", "submodule", "add", "-q", str(source), name)


@pytest.mark.parametrize("state", ["committed", "staged", "removed-from-index"])
def test_submodule_warning_names_a_populated_submodule(tmp_path: Path, state: str) -> None:
    source = tmp_path / "vendored"
    _make_repo(source)
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _add_submodule(repo, source, "lib/vendored")
    if state != "staged":
        _git(repo, "commit", "-q", "-am", "vendor")
    if state == "removed-from-index":
        _git(repo, "rm", "-q", "--cached", "lib/vendored")
    assert undelivered_repos(repo) == ["lib/vendored"]


def test_submodule_warning_names_an_untracked_nested_repository(tmp_path: Path) -> None:
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _make_repo(repo / "nested")
    assert undelivered_repos(repo) == ["nested"]
    snapshot_commit(repo, cap_mb=1)


def test_submodule_warning_skips_empty_and_ignored_directories(tmp_path: Path) -> None:
    source = tmp_path / "vendored"
    _make_repo(source)
    repo = tmp_path / "meta-avocado"
    _make_repo(repo)
    _add_submodule(repo, source, "vendored")
    _git(repo, "commit", "-q", "-am", "vendor")
    _git(repo, "submodule", "deinit", "-q", "-f", "vendored")
    _make_repo(repo / "ignored.txt")
    assert undelivered_repos(repo) == []


def test_key_that_a_clean_filter_hides_is_not_as_committed(tmp_path: Path) -> None:
    """git-crypt: HEAD holds what the clean filter wrote, the disk holds the plaintext."""
    repo = tmp_path / "layer"
    _make_repo(repo)
    _git(repo, "config", "filter.hide.clean", "sed s/private/sealed/")
    _git(repo, "config", "filter.hide.smudge", "sed s/sealed/private/")
    (repo / ".gitattributes").write_text("*.key filter=hide\n")
    _git(repo, "add", ".gitattributes")
    key = _commit_file(repo, "device.key", b"private\n")
    assert _git(repo, "show", "HEAD:device.key") == "sealed"

    assert files_not_as_committed([key]) == ([key], [])


def test_line_ending_conversion_does_not_make_a_committed_key_uncommitted(tmp_path: Path) -> None:
    repo = tmp_path / "layer"
    _make_repo(repo)
    (repo / ".gitattributes").write_text("*.pem text eol=crlf\n")
    _git(repo, "add", ".gitattributes")
    key = _commit_file(repo, "test.pem", b"public\r\n")

    assert files_not_as_committed([key]) == ([], [])


def test_an_uncommitted_gitattributes_removal_does_not_hide_a_decrypted_key(tmp_path: Path) -> None:
    repo = tmp_path / "layer"
    _make_repo(repo)
    _git(repo, "config", "filter.hide.clean", "sed s/private/sealed/")
    (repo / ".gitattributes").write_text("*.key filter=hide\n")
    _git(repo, "add", ".gitattributes")
    key = _commit_file(repo, "device.key", b"private\n")
    _git(repo, "rm", "-q", ".gitattributes")

    assert files_not_as_committed([key]) == ([key], [])


def _sealed_key_repo(repo: Path) -> str:
    """Make a repo whose HEAD holds device.key base64-encoded by a filter while the disk holds it decoded."""
    _make_repo(repo)
    _git(repo, "config", "filter.seal.clean", "base64")
    _git(repo, "config", "filter.seal.smudge", "base64 -d")
    _git(repo, "config", "filter.seal.required", "true")
    (repo / ".gitattributes").write_text("*.key filter=seal\n")
    _git(repo, "add", ".gitattributes")
    _commit_file(repo, "device.key", b"private\n")
    sealed = _git(repo, "show", "HEAD:device.key")
    assert sealed == "cHJpdmF0ZQo="
    return sealed


def _remove_attributes(repo: Path, how: str) -> None:
    if how == "git-rm":
        _git(repo, "rm", "-q", ".gitattributes")
    else:
        (repo / ".gitattributes").unlink()


@pytest.mark.parametrize("how", ["git-rm", "rm"])
@pytest.mark.parametrize("deliver", [snapshot_preview, snapshot_commit])
def test_key_attributes_removed_is_refused(tmp_path: Path, how: str, deliver: Callable[..., object]) -> None:
    """Without the filter rule the snapshot would store the decrypted key, although git diff calls it unchanged."""
    # The colon would split a path given through GIT_ALTERNATE_OBJECT_DIRECTORIES.
    repo = tmp_path / "layer:a"
    _sealed_key_repo(repo)
    _remove_attributes(repo, how)
    index_before = _index_bytes(repo)
    objects_before = _object_counts(repo)

    with pytest.raises(DeliveryError, match=r"look like key material: device\.key;.*\.gitattributes"):
        deliver(repo, cap_mb=1)

    assert _index_bytes(repo) == index_before
    assert _object_counts(repo) == objects_before


def test_key_attributes_removed_after_the_preview_is_refused_by_the_commit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "layer"
    _sealed_key_repo(repo)
    (repo / "f.txt").write_text("edited\n")
    preview = snapshot_preview(repo, cap_mb=1)
    _remove_attributes(repo, "rm")
    monkeypatch.setattr(layer_delivery, "snapshot_preview", lambda *_a, **_k: preview)
    commits = _commit_count(repo)

    with pytest.raises(DeliveryError, match=r"look like key material: device\.key;"):
        snapshot_commit(repo, cap_mb=1)

    assert _commit_count(repo) == commits


@pytest.mark.parametrize("linked", [False, True])
def test_key_attributes_removed_not_triggered_when_intact(tmp_path: Path, linked: bool) -> None:
    repo = tmp_path / "layer"
    sealed = _sealed_key_repo(repo)
    if linked:
        _git(repo, "worktree", "add", "-q", "-b", "topic", str(tmp_path / "topic"))
        repo = tmp_path / "topic"
    (repo / "f.txt").write_text("edited\n")
    assert (repo / "device.key").read_bytes() == b"private\n"
    objects_before = _object_counts(repo)

    assert snapshot_preview(repo, cap_mb=1).dirty
    assert _object_counts(repo) == objects_before
    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert _git(repo, "show", f"{sha}:device.key") == sealed
    assert _git(repo, "show", f"{sha}:f.txt") == "edited"


def test_moved_submodule_with_a_key_name_is_not_key_material(tmp_path: Path) -> None:
    """A snapshot carries only a submodule's commit id, whatever the submodule is called."""
    repo = tmp_path / "layer"
    _make_repo(repo)
    _make_repo(tmp_path / "source")
    _add_submodule(repo, tmp_path / "source", "credentials")
    _git(repo, "commit", "-q", "-m", "submodule")
    _identity(repo / "credentials")
    moved = _commit_file(repo / "credentials", "g.txt", b"g\n").parent

    sha, is_snapshot = snapshot_commit(repo, cap_mb=1)

    assert is_snapshot
    assert _git(repo, "rev-parse", f"{sha}:credentials") == _git(moved, "rev-parse", "HEAD")


def test_over_cap_is_refused_before_the_tree_is_built(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repo = tmp_path / "layer"
    _make_repo(repo)
    (repo / "big.bin").write_bytes(b"\0" * (2 * 1024 * 1024))
    real_git = layer_delivery._git
    ran: list[str] = []

    def recording_git(checkout: Path, *args: str, **kwargs: Any) -> subprocess.CompletedProcess:
        ran.extend(args)
        return real_git(checkout, *args, **kwargs)

    monkeypatch.setattr(layer_delivery, "_git", recording_git)

    with pytest.raises(DeliveryError, match=r"2\.0 MiB.*1 MiB"):
        snapshot_preview(repo, cap_mb=1)
    assert "add" not in ran

    # The recorder does see the tree being built once the cap allows it.
    snapshot_preview(repo, cap_mb=4)
    assert "add" in ran
